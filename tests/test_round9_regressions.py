#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import sync_pack
from events import EventEngine, TemplateError
from finance_store import FinanceDataStore
from ledger import Ledger, LedgerError, _canonical, _event_hash
from ledger_bridge import LedgerBridge


def _wire_event(
    ledger: Ledger,
    *,
    event_type: str,
    occurred_at: str,
    payload: dict,
    status: str = "POSTED",
) -> dict:
    event_id = ledger.append_event(
        event_type, occurred_at, payload,
        status=status,
    )
    row = ledger.event(event_id)
    if status == "POSTED":
        sync_pack.replay_event(ledger, row)
        row = ledger.event(event_id)
    return dict(row)


def _invoice_payload(
    amount_minor: int,
    *,
    invoice_no: str = "N001",
    invoice_code: str = "A",
    voucher_no: str,
    voucher_date: str,
    account: str = "5602",
) -> dict:
    return {
        "alloc_total_minor": amount_minor * 2,
        "v1_voucher_no": voucher_no,
        "v1_source": "invoice",
        "runtime_v1_sync": True,
        "memo": f"发票 {invoice_no}",
        "lines": [
            {
                "line_no": 1, "account_code": account, "side": "D",
                "amount_minor": amount_minor,
                "invoice_code": invoice_code, "invoice_no": invoice_no,
            },
            {
                "line_no": 2, "account_code": "1002", "side": "C",
                "amount_minor": amount_minor,
                "invoice_code": invoice_code, "invoice_no": invoice_no,
            },
        ],
    }


class Round9SyncRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="round9-sync-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_r9_p0_01_correction_without_parent_stages_until_parent_arrives(self):
        source_store = FinanceDataStore(
            self.root / "source",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        source_bridge = LedgerBridge(source_store)
        try:
            source_store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 100},
                {"科目": "1002 银行存款", "贷方": 100},
            ], voucher_no="202609-0001", voucher_date="2026-09-10")
            source_store.replace_voucher_group(
                "202609-0001",
                [
                    {"科目": "5602 管理费用", "借方": 120},
                    {"科目": "1002 银行存款", "贷方": 120},
                ],
                voucher_date="2026-10-10",
            )
            rows = sync_pack.event_rows(source_bridge.ledger)
        finally:
            source_bridge.close()
            source_store.close()
        self.assertEqual(len(rows), 3)
        target = Ledger(self.root / "target.db", device="TARGET")
        try:
            correction_rows = [
                row for row in rows
                if json.loads(row["payload_json"]).get(
                    "runtime_v1_correction_id"
                )
            ]
            self.assertEqual(len(correction_rows), 2)
            orphan = sync_pack.merge_events(target, correction_rows)
            self.assertEqual(orphan["added"], 0)
            self.assertEqual(
                target.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                target.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                0,
            )
            parent = [
                row for row in rows
                if row not in correction_rows
            ]
            merged = sync_pack.merge_events(target, parent)
            self.assertEqual(merged["added"], 3)
            self.assertEqual(target.invariants(), [])
            self.assertEqual(
                target.db.execute(
                    "SELECT COUNT(*) FROM sync_inbox"
                ).fetchone()[0],
                0,
            )
        finally:
            target.close()

    def test_r9_p0_02_sequence_gap_and_failed_middle_event_never_poison_ledger(self):
        source = Ledger(self.root / "source-seq.db", device="DEV-SEQ")
        try:
            rows = [
                _wire_event(
                    source, event_type="ADJUSTMENT",
                    occurred_at=day,
                    payload={
                        "alloc_total_minor": 200,
                        "v1_voucher_no": f"V-{day[:7]}-0001",
                        "runtime_v1_sync": True,
                        "lines": [
                            {"line_no": 1, "account_code": "1002",
                             "side": "D", "amount_minor": 100},
                            {"line_no": 2, "account_code": "5001",
                             "side": "C", "amount_minor": 100},
                        ],
                    },
                )
                for day in ("2026-09-10", "2026-10-10", "2026-11-10")
            ]
        finally:
            source.close()
        target = Ledger(self.root / "target-seq.db", device="DEV-TARGET")
        try:
            first = sync_pack.merge_events(target, [rows[1], rows[2]])
            self.assertEqual(first["added"], 0)
            self.assertEqual(target.invariants(), [])
            with target.db:
                target.db.execute(
                    "INSERT INTO periods(period,status) VALUES('2026-10','CLOSED')"
                )
            prefix = sync_pack.merge_events(target, [rows[0]])
            self.assertEqual(prefix["added"], 1)
            failed = sync_pack.merge_events(target, [rows[1]])
            self.assertEqual(failed["added"], 0)
            later = sync_pack.merge_events(target, [rows[2]])
            self.assertEqual(later["added"], 0)
            self.assertEqual(target.invariants(), [])
            # The target remains reopenable after an unrelated failed middle event.
            reopened = Ledger(target.path, device="DEV-TARGET")
            reopened.close()
            with target.db:
                target.db.execute(
                    "UPDATE periods SET status='OPEN' WHERE period='2026-10'"
                )
            recovered = sync_pack.merge_events(target, [rows[1]])
            self.assertEqual(recovered["added"], 2)
            self.assertEqual(target.invariants(), [])
        finally:
            target.close()

    def test_r9_p0_03_sync_migration_log_cannot_mark_v1_as_migrated(self):
        v1_dir = self.root / "v1"
        store = FinanceDataStore(
            v1_dir, "enterprise", "小企业会计", "小企业会计准则"
        )
        try:
            store.add_voucher_lines([
                {"科目": "1002 银行存款", "借方": 100},
                {"科目": "5001 主营业务收入", "贷方": 100},
            ], voucher_no="202607-0001", voucher_date="2026-07-10")
        finally:
            store.close()
        donor = Ledger(self.root / "donor.db", device="DONOR")
        donor_bridge_store = FinanceDataStore(
            self.root / "donor-v1",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        donor_bridge = LedgerBridge(donor_bridge_store, self.root / "donor.db")
        try:
            donor_bridge_store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 50},
                {"科目": "1002 银行存款", "贷方": 50},
            ], voucher_no="202607-0001", voucher_date="2026-07-11")
            bundle = self.root / "bundle.zip"
            sync_pack.export_bundle(donor_bridge.ledger, bundle)
        finally:
            donor_bridge.close()
            donor_bridge_store.close()
            donor.close()
        v2_path = v1_dir / "v2_ledger.db"
        target = Ledger(v2_path, device="TARGET")
        try:
            sync_pack.import_bundle(target, bundle)
            result = target.db.execute(
                "SELECT result FROM migration_log"
            ).fetchone()
            self.assertEqual(
                json.loads(result["result"])["migration_kind"],
                "sync_bundle_import",
            )
        finally:
            target.close()
        store = FinanceDataStore(
            v1_dir, "enterprise", "小企业会计", "小企业会计准则"
        )
        try:
            with self.assertRaisesRegex(LedgerError, "未完成正式首迁"):
                LedgerBridge(store)
            # No silent overwrite happened.
            self.assertEqual(
                len(store.list_vouchers()), 2,
            )
        finally:
            store.close()

    def test_r9_p0_04_duplicate_invoice_across_devices_conflicts_once_and_resolves(self):
        left = Ledger(self.root / "left.db", device="DEV-A")
        right = Ledger(self.root / "right.db", device="DEV-B")
        try:
            left_row = _wire_event(
                left, event_type="PURCHASE_INVOICED",
                occurred_at="2026-07-10",
                payload=_invoice_payload(
                    10000, voucher_no="202607-0001",
                    voucher_date="2026-07-10",
                ),
            )
            right_row = _wire_event(
                right, event_type="PURCHASE_INVOICED",
                occurred_at="2026-07-10",
                payload=_invoice_payload(
                    10000, voucher_no="202607-0002",
                    voucher_date="2026-07-10",
                ),
            )
            merged = sync_pack.merge_events(left, [right_row])
            self.assertEqual(merged["added"], 0)
            self.assertEqual(merged["conflicts"], 1)
            open_conflicts = sync_pack.conflicts(left)
            self.assertEqual(
                open_conflicts[0]["kind"],
                sync_pack.CONFLICT_ECONOMIC_DUPLICATE,
            )
            self.assertEqual(
                left.db.execute(
                    "SELECT COUNT(*) FROM events WHERE type='PURCHASE_INVOICED'"
                ).fetchone()[0],
                1,
            )
            cid = open_conflicts[0]["conflict_id"]
            sync_pack.resolve_conflict(left, cid, "REMOTE", by="reviewer")
            self.assertEqual(sync_pack.conflicts(left), [])
            # One economic invoice remains: local was reversed before remote.
            net = {
                row["account_code"]: row["net"]
                for row in left.db.execute(
                    """SELECT p.account_code,
                              SUM(CASE WHEN p.side='D'
                                       THEN p.amount_minor
                                       ELSE -p.amount_minor END) net
                         FROM postings p JOIN vouchers v
                           ON v.voucher_no=p.voucher_no
                        WHERE UPPER(v.status)='POSTED'
                        GROUP BY p.account_code"""
                )
            }
            self.assertEqual(net["5602"], 10000)
            self.assertEqual(net["1002"], -10000)
            before = left.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0]
            again = sync_pack.merge_events(left, [right_row])
            self.assertEqual(again["added"], 0)
            self.assertEqual(sync_pack.conflicts(left), [])
            self.assertEqual(
                left.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                before,
            )
        finally:
            left.close()
            right.close()

    def test_resolved_payload_conflict_remote_reverses_real_local_event(self):
        left = Ledger(self.root / "payload-left.db", device="DEV-A")
        right = Ledger(self.root / "payload-right.db", device="DEV-B")
        try:
            local_row = _wire_event(
                left, event_type="ADJUSTMENT",
                occurred_at="2026-07-10",
                payload={
                    "alloc_total_minor": 200,
                    "v1_voucher_no": "PAY-1",
                    "runtime_v1_sync": True,
                    "lines": [
                        {"line_no": 1, "account_code": "5602",
                         "side": "D", "amount_minor": 100},
                        {"line_no": 2, "account_code": "1002",
                         "side": "C", "amount_minor": 100},
                    ],
                },
            )
            forge = copy.deepcopy(local_row)
            forged_payload = _invoice_payload(
                120, voucher_no="PAY-1", voucher_date="2026-07-10",
            )
            forged_payload.pop("lines", None)
            forged_payload.update({
                "lines": [
                    {"line_no": 1, "account_code": "5602",
                     "side": "D", "amount_minor": 120},
                    {"line_no": 2, "account_code": "1002",
                     "side": "C", "amount_minor": 120},
                ]
            })
            payload_text = _canonical(forged_payload)
            forge["payload_json"] = payload_text
            forge["payload_sha256"] = hashlib.sha256(
                payload_text.encode("utf-8")
            ).hexdigest()
            forge["hash"] = _event_hash(
                str(forge["device_id"]), int(forge["seq"]),
                str(forge["type"]), str(forge["occurred_at"]),
                str(forge["payload_sha256"]), str(forge["prev_hash"]),
                str(forge["recorded_at"]),
            )
            merged = sync_pack.merge_events(left, [forge])
            self.assertEqual(merged["conflicts"], 1)
            cid = sync_pack.conflicts(left)[0]["conflict_id"]
            sync_pack.resolve_conflict(left, cid, "REMOTE", by="reviewer")
            net = {
                row["account_code"]: row["net"]
                for row in left.db.execute(
                    """SELECT p.account_code,
                              SUM(CASE WHEN p.side='D'
                                       THEN p.amount_minor
                                       ELSE -p.amount_minor END) net
                         FROM postings p JOIN vouchers v
                           ON v.voucher_no=p.voucher_no
                        WHERE UPPER(v.status)='POSTED'
                        GROUP BY p.account_code"""
                )
            }
            self.assertEqual(net["5602"], 120)
            self.assertEqual(net["1002"], -120)
            self.assertEqual(sync_pack.merge_events(left, [forge])["added"], 0)
            self.assertEqual(sync_pack.conflicts(left), [])
        finally:
            left.close()
            right.close()

    def test_correction_replay_false_retry_repairs_its_derived_postings(self):
        source_store = FinanceDataStore(
            self.root / "replay-source",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        source_bridge = LedgerBridge(source_store)
        try:
            source_store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 100},
                {"科目": "1002 银行存款", "贷方": 100},
            ], voucher_no="202609-0001", voucher_date="2026-09-10")
            source_store.replace_voucher_group(
                "202609-0001",
                [
                    {"科目": "5602 管理费用", "借方": 120},
                    {"科目": "1002 银行存款", "贷方": 120},
                ],
                voucher_date="2026-10-10",
            )
            rows = sync_pack.event_rows(source_bridge.ledger)
        finally:
            source_bridge.close()
            source_store.close()
        target = Ledger(self.root / "replay-target.db", device="TARGET")
        try:
            first = sync_pack.merge_events(target, rows, replay=False)
            self.assertEqual(first["added"], 3)
            self.assertEqual(
                target.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                0,
            )
            second = sync_pack.merge_events(target, rows, replay=True)
            self.assertGreaterEqual(second["replayed"], 3)
            self.assertEqual(target.invariants(), [])
            net = {
                row["account_code"]: row["net"]
                for row in target.db.execute(
                    """SELECT p.account_code,
                              SUM(CASE WHEN p.side='D'
                                       THEN p.amount_minor
                                       ELSE -p.amount_minor END) net
                         FROM postings p JOIN vouchers v
                           ON v.voucher_no=p.voucher_no
                        WHERE UPPER(v.status)='POSTED'
                        GROUP BY p.account_code"""
                )
            }
            # Source amounts above are yuan; postings carry integer fen.
            self.assertEqual(net["5602"], 12000)
            self.assertEqual(net["1002"], -12000)
        finally:
            target.close()


class Round9LedgerRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="round9-ledger-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_reversal_uses_posted_effective_balance_and_rejects_over_reversal(self):
        ledger = Ledger(self.root / "ledger.db", device="DEV-REV")
        try:
            engine = EventEngine(ledger)
            draft_event = engine.post(
                "BANK_RECEIPT",
                {"date": "2026-07-01", "amount": "100.00",
                 "note": "草稿", "counterparty": "客户"},
                occurred_at="2026-07-01", status="DRAFT",
            )
            draft_voucher = engine.voucher_of(draft_event)
            with self.assertRaisesRegex(TemplateError, "尚未正式过账"):
                engine.post(
                    "REVERSAL",
                    {"original_voucher": draft_voucher, "ratio": "1/2"},
                    occurred_at="2026-07-02",
                )
            posted_event = engine.post(
                "BANK_RECEIPT",
                {"date": "2026-07-03", "amount": "100.00",
                 "note": "正式", "counterparty": "客户"},
                occurred_at="2026-07-03",
            )
            voucher_no = engine.voucher_of(posted_event)
            engine.post(
                "REVERSAL",
                {"original_voucher": voucher_no, "ratio": "1/2"},
                occurred_at="2026-07-04",
            )
            engine.post(
                "REVERSAL",
                {"original_voucher": voucher_no, "ratio": "1"},
                occurred_at="2026-07-05",
            )
            with self.assertRaisesRegex(TemplateError, "无可冲销"):
                engine.post(
                    "REVERSAL",
                    {"original_voucher": voucher_no, "ratio": "1"},
                    occurred_at="2026-07-06",
                )
            self.assertEqual(ledger.invariants(), [])
        finally:
            ledger.close()

    def test_protected_generated_voucher_cannot_be_rewritten_by_full_replace(self):
        store = FinanceDataStore(
            self.root / "store",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        try:
            payroll = store.upsert_payroll({
                "period": "2026-07", "employee_name": "员工",
                "gross_salary": 6000, "social_personal": 500,
                "housing_personal": 0, "income_tax": 15,
                "social_company": 1000, "housing_company": 0,
                "pay_date": "2026-07-31",
            })
            voucher_no = store.post_payroll_voucher(payroll["id"])
            rows = store.list_vouchers(include_unposted=True)
            tampered = copy.deepcopy(rows)
            for row in tampered:
                if row.get("voucher_no") == voucher_no:
                    for field in ("debit", "credit", "amount"):
                        row[field] *= 2
            self.assertEqual(sum(r["debit"] for r in tampered),
                             sum(r["credit"] for r in tampered))
            with self.assertRaisesRegex(ValueError, "受保护来源|全量替换不能改写"):
                store.replace_vouchers(tampered)
            self.assertEqual(
                store.list_vouchers()[0].get("status"), "已记账"
            )
        finally:
            store.close()

    def test_tax_union_does_not_double_count_or_mark_plain_revenue_as_special(self):
        store = FinanceDataStore(
            self.root / "tax",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        try:
            settings = store.get_settings()
            settings["company"].update({
                "name": "一人公司", "credit_code": "91110000000000001X",
                "taxpayer_type": "小规模纳税人",
            })
            store.save_settings(settings)
            store.upsert_invoice({
                "invoice_no": "INV-90", "invoice_date": "2026-07-10",
                "invoice_type": "销项", "invoice_form": "普通发票",
                "price_tax_mode": "含税", "total_amount": 90900,
            })
            store.add_voucher_lines([
                {"科目": "1002 银行存款", "借方": 20000},
                {"科目": "5001 主营业务收入", "贷方": 20000},
            ], voucher_date="2026-07-11")
            summary = store.tax_summary("2026-07")
            self.assertEqual(summary["vat"]["sales"], 110000)
            self.assertEqual(summary["vat"]["non_exempt_sales"], 0)
            self.assertEqual(summary["vat_payable"], 0)
        finally:
            store.close()

    def test_request_history_round_trips_through_migration_and_projection(self):
        from migrate_v1_v2 import migrate
        from v2_projection import build_store

        source = FinanceDataStore(
            self.root / "request-source",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        try:
            source.add_voucher_lines(
                [
                    {"科目": "5602 管理费用", "借方": 88},
                    {"科目": "1002 银行存款", "贷方": 88},
                ],
                voucher_date="2026-07-10",
                request_id="REQ-PROJECT-1",
                request_fingerprint="f" * 64,
            )
        finally:
            source.close()
        db = self.root / "request-v2.db"
        migrate(self.root / "request-source", db, device="MIG")
        ledger = Ledger(db, device="MIG")
        try:
            projected = build_store(ledger, self.root / "projected")
            try:
                registry = projected._read_json(
                    projected.data_dir / "posting_requests.json", {}
                )
                self.assertIn("REQ-PROJECT-1", registry)
                self.assertEqual(
                    registry["REQ-PROJECT-1"]["kind"], "voucher"
                )
                repeated = projected.add_voucher_lines(
                    [
                        {"科目": "5602 管理费用", "借方": 88},
                        {"科目": "1002 银行存款", "贷方": 88},
                    ],
                    voucher_date="2026-07-10",
                    request_id="REQ-PROJECT-1",
                    request_fingerprint="f" * 64,
                )
                self.assertEqual(len(repeated), 2)
                self.assertEqual(len(projected.list_vouchers()), 2)
            finally:
                projected.close()
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
