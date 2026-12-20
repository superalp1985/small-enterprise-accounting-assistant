#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ledger.py 的严格测试（docs/v2/01-数据模型.md 不变量 + 03/04 规格）。"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import (
    ConflictError, FloatAmountError, Ledger, LedgerError, device_id, ulid,
)

REPO = Path(__file__).resolve().parent.parent


class LedgerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.db"
        self.led = Ledger(self.path, device="dev-test")

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def mk_event(self, type_="ADJUSTMENT", payload=None, status="DRAFT", occurred="2026-03-01"):
        return self.led.append_event(type_, occurred, payload or {}, status=status)

    def mk_voucher(self, lines, vno="V-0001", date="2026-03-05", source="ADJUSTMENT",
                   event_id=None, status="POSTED"):
        eid = event_id or self.mk_event(source, status=status)
        self.led.add_voucher(vno, date, source, status=status)
        for i, (code, side, amount) in enumerate(lines, start=1):
            self.led.add_posting(vno, i, code, side, amount, eid)
        return eid


class SchemaTests(LedgerBase):
    def test_schema_version(self):
        v = self.led.db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(v, "2.0.0")

    def test_tables_exist(self):
        names = {r[0] for r in self.led.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("artifacts", "documents", "events", "event_links", "allocations",
                  "vouchers", "postings", "periods", "balances", "rules",
                  "policy_packs", "policy_candidates", "event_type_defs", "migration_log"):
            self.assertIn(t, names)

    def test_reopen_is_idempotent(self):
        self.led.close()
        led2 = Ledger(self.path, device="dev-test")
        self.assertEqual(led2.db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"], 0)
        led2.close()

    def test_ulid_format_and_order(self):
        import time as _t
        a = ulid()
        _t.sleep(0.003)          # 跨毫秒才能保证时间位递增（同毫秒内是随机的）
        b = ulid()
        self.assertEqual(len(a), 26)
        self.assertTrue(a.isalnum() and a.isupper())
        self.assertLess(a, b)
        self.assertEqual(len({ulid() for _ in range(200)}), 200)   # 不重复


class EventTests(LedgerBase):
    def test_append_and_chain(self):
        ids = [self.mk_event() for _ in range(3)]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(self.led.invariants(), [])
        rows = self.led.db.execute("SELECT seq, prev_hash, hash FROM events ORDER BY seq").fetchall()
        self.assertEqual([r["seq"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[0]["prev_hash"], "GENESIS")
        self.assertEqual(rows[1]["prev_hash"], rows[0]["hash"])

    def test_idempotent_same_payload(self):
        payload = {"amount_minor": 100}
        eid, created = self.led.append_event_idempotent("fixed-id", "ADJUSTMENT", "2026-03-01", payload)
        self.assertTrue(created)
        eid2, created2 = self.led.append_event_idempotent("fixed-id", "ADJUSTMENT", "2026-03-01", payload)
        self.assertFalse(created2)
        self.assertEqual(eid, eid2)

    def test_conflict_same_id_different_payload(self):
        self.led.append_event_idempotent("fixed-id", "ADJUSTMENT", "2026-03-01", {"a": 1})
        with self.assertRaises(ConflictError):
            self.led.append_event_idempotent("fixed-id", "ADJUSTMENT", "2026-03-01", {"a": 2})

    def test_seq_isolated_per_device(self):
        self.led.append_event("A", "2026-03-01", {}, device="d1")
        self.led.append_event("A", "2026-03-01", {}, device="d2")
        rows = self.led.db.execute(
            "SELECT device_id, seq FROM events ORDER BY device_id").fetchall()
        self.assertEqual([(r["device_id"], r["seq"]) for r in rows], [("d1", 1), ("d2", 1)])
        self.assertEqual(self.led.invariants(), [])

    def test_event_links(self):
        a, b = self.mk_event(), self.mk_event()
        self.led.link_events(a, b, "INVOICE_TO_RECEIPT", rule_id="r1", rule_version=2)
        row = self.led.db.execute("SELECT * FROM event_links").fetchone()
        self.assertEqual((row["from_event"], row["to_event"], row["link_type"]), (a, b, "INVOICE_TO_RECEIPT"))
        self.led.link_events(a, b, "INVOICE_TO_RECEIPT")   # 幂等
        self.assertEqual(self.led.db.execute("SELECT COUNT(*) c FROM event_links").fetchone()["c"], 1)

    def test_event_type_registry(self):
        events = json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))
        self.led.register_event_types(events)
        self.assertEqual(self.led.db.execute("SELECT COUNT(*) c FROM event_type_defs").fetchone()["c"], len(events))
        self.led.db.execute(
            """INSERT OR REPLACE INTO event_type_defs(code, builtin, name, template_json, version, active)
               VALUES('CUSTOM_X', 0, '自定义', '{"legs":[]}', 1, 1)""")
        self.led.db.commit()
        self.assertEqual(self.led.event_type("CUSTOM_X")["builtin"], 0)
        self.assertEqual(self.led.event_type("NOPE"), {})

    def test_device_id_persisted(self):
        p = Path(self.tmp.name) / ".dev"
        d1 = device_id(p)
        d2 = device_id(p)
        self.assertEqual(d1, d2)
        self.assertTrue(p.exists())

    def test_default_device_id_is_scoped_to_ledger_directory(self):
        path_a = Path(self.tmp.name) / "a" / "ledger.db"
        path_b = Path(self.tmp.name) / "b" / "ledger.db"
        led_a = Ledger(path_a)
        led_b = Ledger(path_b)
        try:
            self.assertNotEqual(led_a.device, led_b.device)
            self.assertTrue((path_a.parent / ".ledger-device-id").exists())
            self.assertTrue((path_b.parent / ".ledger-device-id").exists())
        finally:
            led_a.close()
            led_b.close()


class PostingTests(LedgerBase):
    def test_float_guard(self):
        eid = self.mk_event()
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT")
        with self.assertRaises(FloatAmountError):
            self.led.add_posting("V-1", 1, "1002", "D", 100.0, eid)

    def test_nonpositive_and_side(self):
        eid = self.mk_event()
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT")
        with self.assertRaises(LedgerError):
            self.led.add_posting("V-1", 1, "1002", "D", 0, eid)
        with self.assertRaises(LedgerError):
            self.led.add_posting("V-1", 1, "1002", "X", 100, eid)
        with self.assertRaises(LedgerError):
            self.led.add_posting("V-1", 1, "1002", "D", 100, "missing-event")

    def test_voucher_balance_invariant(self):
        eid = self.mk_event()
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT")
        self.led.add_posting("V-1", 1, "1002", "D", 100, eid)
        self.led.add_posting("V-1", 2, "5001", "C", 90, eid)
        bad = self.led.invariants(voucher_no="V-1")
        self.assertTrue(any("凭证不平" in b for b in bad))

    def test_tampered_payload_is_detected_even_when_allocation_still_balances(self):
        eid = self.led.append_event(
            "ADJUSTMENT", "2026-03-01",
            {"alloc_total_minor": 100, "memo": "原摘要"},
            status="DRAFT",
        )
        self.led.add_allocation(eid, "TEST", "target", 100)
        self.assertEqual(self.led.invariants(), [])

        # Simulate an external editor that can bypass the normal DB
        # immutability trigger. The ledger invariant must still catch it.
        self.led.db.execute("DROP TRIGGER events_content_immutable")
        self.led.db.execute(
            "UPDATE events SET payload_json=? WHERE event_id=?",
            ('{"alloc_total_minor":100,"memo":"被篡改"}', eid),
        )
        self.led.db.commit()

        bad = self.led.invariants()
        self.assertTrue(any("载荷" in item or "哈希" in item for item in bad), bad)

    def test_event_content_and_posted_status_are_database_immutable(self):
        eid = self.led.append_event(
            "ADJUSTMENT", "2026-03-01",
            {"alloc_total_minor": 100},
            status="POSTED",
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.led.db.execute(
                "UPDATE events SET payload_json='{}' WHERE event_id=?",
                (eid,),
            )
        self.led.db.rollback()
        with self.assertRaises(sqlite3.DatabaseError):
            self.led.db.execute(
                "UPDATE events SET status='DRAFT' WHERE event_id=?",
                (eid,),
            )
        self.led.db.rollback()
        with self.assertRaises(sqlite3.DatabaseError):
            self.led.db.execute("DELETE FROM events WHERE event_id=?", (eid,))

    def test_post_event_blocks_unbalanced(self):
        eid = self.mk_voucher([("1002", "D", 100), ("5001", "C", 90)])
        with self.assertRaises(LedgerError):
            self.led.post_event(eid, "V-0001")

    def test_post_event_ok(self):
        eid = self.mk_voucher([("1002", "D", 100), ("5001", "C", 100)])
        self.led.post_event(eid, "V-0001")
        self.assertEqual(self.led.event(eid)["status"], "POSTED")
        self.assertEqual(self.led.db.execute(
            "SELECT status FROM vouchers WHERE voucher_no='V-0001'").fetchone()["status"], "POSTED")

    def test_allocation_conservation(self):
        eid = self.mk_event(payload={"alloc_total_minor": 150})
        self.led.add_voucher("V-2", "2026-03-05", "PLATFORM_SETTLEMENT")
        a1 = self.led.add_allocation(eid, "PLATFORM_FEE", "fee", 50)
        a2 = self.led.add_allocation(eid, "ACCOUNT", "1012", 100)
        self.led.add_posting("V-2", 1, "1012", "D", 100, eid, alloc_id=a2)
        self.led.add_posting("V-2", 2, "5601", "D", 50, eid, alloc_id=a1)
        self.led.add_posting("V-2", 3, "5001", "C", 150, eid)
        self.assertEqual(self.led.invariants(event_id=eid), [])
        self.led.post_event(eid, "V-2")

    def test_allocation_mismatch(self):
        eid = self.mk_event(payload={"alloc_total_minor": 200})
        self.led.add_allocation(eid, "ACCOUNT", "1012", 100)
        self.assertTrue(any("分摊不守恒" in b for b in self.led.invariants(event_id=eid)))

    def test_allocation_float_guard(self):
        eid = self.mk_event()
        with self.assertRaises(FloatAmountError):
            self.led.add_allocation(eid, "ACCOUNT", "1012", 100.5)


    def test_post_event_rejects_missing_voucher_wrong_event_and_partial_group(self):
        eid = self.mk_event(status="DRAFT", occurred="2026-03-05")
        with self.assertRaises(LedgerError):
            self.led.post_event(eid, "NO-SUCH-VOUCHER")

        other = self.mk_event(status="DRAFT", occurred="2026-03-05")
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT", status="DRAFT")
        self.led.add_posting("V-1", 1, "1002", "D", 100, eid)
        self.led.add_posting("V-1", 2, "5001", "C", 100, eid)
        with self.assertRaisesRegex(LedgerError, "不属于事件"):
            self.led.post_event(other, "V-1")

        self.led.add_voucher("V-2", "2026-03-05", "ADJUSTMENT", status="DRAFT")
        self.led.add_posting("V-2", 1, "1002", "D", 100, eid)
        with self.assertRaisesRegex(LedgerError, "至少需要两条"):
            self.led.post_event(eid, "V-2")


class BalanceTests(LedgerBase):
    def _post(self, vno, date, lines, source="ADJUSTMENT"):
        eid = self.mk_event(source, status="POSTED", occurred=date)
        self.led.add_voucher(vno, date, source, status="POSTED")
        for i, (code, side, amount) in enumerate(lines, start=1):
            self.led.add_posting(vno, i, code, side, amount, eid)
        self.led.post_event(eid, vno)

    def test_rebuild_balances_math(self):
        self._post("V-1", "2026-03-05", [("1001", "D", 100), ("5001", "C", 100)])
        self._post("V-2", "2026-03-20", [("1001", "C", 40), ("5602", "D", 40)])
        stats = self.led.rebuild_balances()
        self.assertEqual(stats["rows"], 3)   # 1001/5001/5602 各一行（同一期间）
        mar = self.led.balance("1001", "2026-03")
        self.assertEqual((mar["opening_minor"], mar["debit_minor"], mar["credit_minor"], mar["closing_minor"]),
                         (0, 100, 40, 60))
        self.assertEqual(self.led.invariants(), [])

    def test_rebuild_idempotent(self):
        self._post("V-1", "2026-03-05", [("1001", "D", 100), ("5001", "C", 100)])
        self.led.rebuild_balances()
        first = [dict(r) for r in self.led.db.execute("SELECT * FROM balances ORDER BY account_code, period")]
        self.led.rebuild_balances()
        second = [dict(r) for r in self.led.db.execute("SELECT * FROM balances ORDER BY account_code, period")]
        self.assertEqual(first, second)

    def test_carry_forward_across_periods(self):
        self._post("V-1", "2026-03-05", [("1001", "D", 100), ("5001", "C", 100)])
        self._post("V-2", "2026-04-05", [("1001", "C", 30), ("5602", "D", 30)])
        self.led.rebuild_balances()
        apr = self.led.balance("1001", "2026-04")
        self.assertEqual((apr["opening_minor"], apr["closing_minor"]), (100, 70))

    def test_unposted_excluded(self):
        eid = self.mk_event("ADJUSTMENT", status="DRAFT", occurred="2026-03-05")
        self.led.add_voucher("V-9", "2026-03-05", "ADJUSTMENT", status="DRAFT")
        self.led.add_posting("V-9", 1, "1001", "D", 500, eid)
        self.led.add_posting("V-9", 2, "5001", "C", 500, eid)
        self.led.rebuild_balances()
        self.assertEqual(self.led.db.execute("SELECT COUNT(*) c FROM balances").fetchone()["c"], 0)

    def test_periods_created(self):
        self._post("V-1", "2026-03-05", [("1001", "D", 100), ("5001", "C", 100)])
        self.led.rebuild_balances()
        row = self.led.db.execute("SELECT status FROM periods WHERE period='2026-03'").fetchone()
        self.assertEqual(row["status"], "OPEN")


class TraceTests(LedgerBase):
    def test_trace_posting_with_allocation(self):
        eid = self.mk_event("PLATFORM_SETTLEMENT", payload={"alloc_total_minor": 150},
                            occurred="2026-03-05")
        self.led.add_voucher("V-1", "2026-03-05", "PLATFORM_SETTLEMENT", status="POSTED")
        a1 = self.led.add_allocation(eid, "PLATFORM_FEE", "fee", 50, rule_id="fee", rule_version=3)
        a2 = self.led.add_allocation(eid, "ACCOUNT", "1012", 100)
        p1 = self.led.add_posting("V-1", 1, "1012", "D", 100, eid, alloc_id=a2)
        p2 = self.led.add_posting("V-1", 2, "5601", "D", 50, eid, alloc_id=a1)
        self.led.add_posting("V-1", 3, "5001", "C", 150, eid)
        t = self.led.trace_posting(p1)
        self.assertEqual(t["unexplained_minor"], 0)
        steps = [c["step"] for c in t["chain"]]
        self.assertEqual(steps[:3], ["分录", "分摊", "事件"])

    def test_trace_posting_without_allocation(self):
        eid = self.mk_event(status="POSTED", occurred="2026-03-05")
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT", status="POSTED")
        pid = self.led.add_posting("V-1", 1, "1002", "D", 100, eid)
        self.led.add_posting("V-1", 2, "5001", "C", 100, eid)
        t = self.led.trace_posting(pid)
        self.assertEqual(t["unexplained_minor"], 100)   # 无分摊 → 未解释

    def test_trace_event_and_account(self):
        eid = self.mk_event(status="POSTED", occurred="2026-03-05")
        self.led.add_voucher("V-1", "2026-03-05", "ADJUSTMENT", status="POSTED")
        self.led.add_posting("V-1", 1, "1002", "D", 100, eid)
        self.led.add_posting("V-1", 2, "5001", "C", 100, eid)
        self.led.rebuild_balances()
        self.assertEqual(len(self.led.trace_event(eid)["chain"]), 3)
        ap = self.led.trace_account_period("1002", "2026-03")
        self.assertEqual(ap["unexplained_minor"], 100)
        self.assertTrue(any(c["step"] == "科目余额" for c in ap["chain"]))
        self.assertEqual(self.led.trace_artifact("nope")["chain"][0]["documents"], [])

    def test_trace_missing(self):
        self.assertEqual(self.led.trace_posting("nope")["chain"], [])
        self.assertEqual(self.led.trace_event("nope")["chain"], [])

    def test_trace_event_treats_explicit_zero_budget_as_zero(self):
        eid = self.mk_event(
            "ADJUSTMENT",
            payload={"alloc_total_minor": 0},
            occurred="2026-03-05",
        )
        self.led.add_allocation(eid, "ACCOUNT", "1002", 100)
        self.assertGreaterEqual(
            self.led.trace_event(eid)["unexplained_minor"], 100
        )


class MigrationLogTests(LedgerBase):
    def test_migration_log_write(self):
        self.led.db.execute(
            """INSERT INTO migration_log(id, from_version, to_version, run_at, result, backup_path)
               VALUES('m1','1.7.7','2.0.0','2026-12-15','{}','/tmp')""")
        self.led.db.commit()
        row = self.led.db.execute("SELECT from_version, to_version FROM migration_log").fetchone()
        self.assertEqual((row["from_version"], row["to_version"]), ("1.7.7", "2.0.0"))


if __name__ == "__main__":
    unittest.main()
