import sqlite3
import tempfile
import unittest
from pathlib import Path

from finance_store import FinanceDataStore
from ledger import Ledger, LedgerError
from ledger_bridge import LedgerBridge
from policy_pack import _fraction_value
from tax_rules import seed_builtin_rules, propose_rule, activate_rule
from tests.test_tax_rules import SETTINGS
import sync_pack


class FinalAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.led = Ledger(self.root / "audit.db", device="A")
        self.addCleanup(self.led.close)

    def store(self):
        store = FinanceDataStore(self.root / "app", "enterprise", "小企业会计", "小企业会计准则")
        self.addCleanup(store.close)
        return store

    def test_posted_flags_do_not_bypass_balance_or_period_checks(self):
        event = self.led.append_event("ADJUSTMENT", "2026-03-01", {}, status="POSTED")
        self.led.add_voucher("V", "2026-03-01", "manual", status="POSTED")
        self.led.add_posting("V", 1, "1002", "D", 10, event)
        with self.assertRaises(LedgerError):
            self.led.post_event(event, "V")
        self.led.add_posting("V", 2, "1122", "C", 10, event)
        with self.led.db:
            self.led.db.execute("INSERT INTO periods(period,status) VALUES('2026-03','CLOSED')")
        with self.assertRaisesRegex(LedgerError, "归档"):
            self.led.post_event(event, "V")

    def test_partial_policy_schema_can_resume(self):
        path = self.root / "partial.db"
        db = sqlite3.connect(path)
        try:
            db.executescript((Path(__file__).parents[1] / "schema/m01_v2.sql").read_text(encoding="utf-8"))
            db.execute("ALTER TABLE policy_packs ADD COLUMN basis_json TEXT NOT NULL DEFAULT '[]'")
            db.commit()
        finally:
            db.close()
        with Ledger(path) as restored:
            cols = {r[1] for r in restored.db.execute("PRAGMA table_info(policy_packs)")}
            self.assertTrue({"basis_json", "rules_json", "source"} <= cols)

    def test_auto_number_after_explicit_gap_and_prefix_limit(self):
        from events import EventEngine
        engine = EventEngine(self.led)
        for value in ("V-2026-03-9999", "V-2026-03-10000", "V-2026-03-20000x"):
            self.led.add_voucher(value, "2026-03-02", "manual")
        self.assertEqual(engine._next_voucher_no("2026-03"), "V-2026-03-10001")

    def test_rereading_pending_v1_preserves_unobserved_write(self):
        store = self.store()
        bridge = LedgerBridge(store)
        bridge.close()
        store.add_draft({"id": "unseen", "memo": "离线提交"})
        self.assertTrue(store.has_pending_v2_sync())
        bridge = LedgerBridge(store)
        self.addCleanup(bridge.close)
        self.assertEqual(store.list_drafts()[0]["id"], "unseen")
        self.assertFalse(store.has_pending_v2_sync())

    def test_same_amount_same_day_is_not_a_business_key(self):
        store = self.store()
        store.upsert_invoice(dict(invoice_no="X", invoice_date="2026-07-12",
                                  invoice_type="销项", amount=100, tax_amount=0, total_amount=100))
        store.add_voucher_lines([{"subject": "1002 银行存款", "debit": 100},
                                 {"subject": "5001 主营业务收入", "credit": 100}],
                                voucher_date="2026-07-12")
        self.assertEqual(store.tax_summary("2026-07")["vat"]["sales"], 200)

    def test_unpost_repost_and_retry(self):
        store = self.store()
        entry = dict(voucher_date="2026-07-12",
                     invoice=dict(invoice_date="2026-07-12", posting_request_id="R1",
                                  invoice_type="进项", amount=100, tax_amount=0, total_amount=100),
                     lines=[{"subject": "5602 管理费用", "debit": 100},
                            {"subject": "1002 银行存款", "credit": 100}])
        first = store.post_invoice_vouchers([entry])[0]
        store.unpost_voucher(first["voucher_no"])
        second = store.post_invoice_vouchers([entry])[0]
        self.assertNotEqual(first["voucher_no"], second["voucher_no"])
        self.assertTrue(store.post_invoice_vouchers([entry])[0]["idempotent_replay"])
        self.assertEqual(len(store.list_vouchers()), 2)
        self.assertEqual(len(store.list_invoices()), 1)

    def test_percent_and_per_mille(self):
        for raw, expected in [("0.5%", .005), ("1%", .01), ("0.3‰", .0003),
                              ("1/100", .01), ("50%", .5), ("1/0", None)]:
            with self.subTest(raw=raw):
                self.assertEqual(_fraction_value(raw), expected)

    def test_stale_pending_candidate_cannot_restore_an_old_threshold(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2025-01-01")
        old = propose_rule(self.led, "vat", {"rate": .02}, "2027-01-01")
        newer = propose_rule(self.led, "vat", {"monthly_exemption_threshold": 60000}, "2026-01-01")
        activate_rule(self.led, "vat-levy", newer)
        with self.assertRaises(ValueError):
            activate_rule(self.led, "vat-levy", old)

    def test_bad_merge_releases_connection_and_does_not_acknowledge_missing_prefix(self):
        with self.assertRaises(ValueError):
            sync_pack.merge_events(self.led, [{"seq": "bad"}])
        self.assertFalse(self.led.db.in_transaction)
        ack = sync_pack.apply_sync(self.led, {"device_id": "B", "since_seq": 80, "ack_seq": 80})
        self.assertEqual(ack["ack_seq"], 0)

    def test_low_seq_missing_previous_digest_is_not_accepted(self):
        with Ledger(self.root / "other.db", device="B") as source:
            source.append_event("ADJUSTMENT", "2026-03-01", {"memo": "a"})
            source.append_event("ADJUSTMENT", "2026-03-01", {"memo": "b"})
            rows = sync_pack.event_rows(source)
        with Ledger(self.root / "second.db", device="B") as other:
            other.append_event("ADJUSTMENT", "2026-03-01", {"memo": "c"})
            sync_pack.merge_events(self.led, sync_pack.event_rows(other), replay=False)
        out = sync_pack.merge_events(self.led, rows[1:], replay=False)
        self.assertEqual(out["added"], 0)
        self.assertEqual(self.led.invariants(), [])
