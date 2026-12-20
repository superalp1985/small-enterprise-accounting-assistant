#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from finance_store import FinanceDataStore
from ledger import Ledger


class RuntimeLedgerBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "small_enterprise"
        self.store = FinanceDataStore(
            self.root,
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        self.bridge = None

    def tearDown(self):
        if self.bridge is not None:
            self.bridge.close()
        self.store.close()
        self.temp.cleanup()

    def _make_bridge(self):
        from ledger_bridge import LedgerBridge

        self.bridge = LedgerBridge(self.store)
        return self.bridge

    def test_v2_posting_is_visible_to_legacy_store_and_survives_reopen(self):
        bridge = self._make_bridge()
        eid = bridge.ledger.append_event(
            "ADJUSTMENT",
            "2026-09-01",
            {
                "alloc_total_minor": 12345,
                "legs": [
                    {"sub": "1002", "side": "D", "minor": 12345},
                    {"sub": "5001", "side": "C", "minor": 12345},
                ],
                "memo": "运行时桥接验证",
            },
        )
        bridge.ledger.add_voucher("V-2026-0001", "2026-09-01", "ADJUSTMENT")
        alloc = bridge.ledger.add_allocation(eid, "ACCOUNT", "1002", 12345)
        bridge.ledger.add_posting(
            "V-2026-0001", 1, "1002", "D", 12345, eid,
            alloc_id=alloc, memo="运行时桥接验证",
        )
        bridge.ledger.add_posting(
            "V-2026-0001", 2, "5001", "C", 12345, eid,
            alloc_id=alloc, memo="运行时桥接验证",
        )
        bridge.ledger.post_event(eid, "V-2026-0001")

        bridge.refresh_store()
        vouchers = self.store.list_vouchers()

        self.assertEqual(len(vouchers), 2)
        self.assertEqual(round(sum(row["debit"] for row in vouchers), 2), 123.45)
        self.assertEqual(round(sum(row["credit"] for row in vouchers), 2), 123.45)
        self.assertTrue(all(row.get("ledger_event_id") == eid for row in vouchers))

        self.store.close()
        self.store = FinanceDataStore(
            self.root,
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        self.assertEqual(len(self.store.list_vouchers()), 2)

    def test_legacy_voucher_is_mirrored_to_v2_without_duplicate_on_refresh(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "1002 银行存款", "借方": 88.0, "摘要": "旧界面收款"},
                {"科目": "5001 主营业务收入", "贷方": 88.0, "摘要": "旧界面收款"},
            ],
            voucher_date="2026-09-02",
        )

        self.assertEqual(
            bridge.ledger.db.execute(
                "SELECT COUNT(*) FROM postings"
            ).fetchone()[0],
            2,
        )
        bridge.sync_from_store()
        bridge.refresh_store()
        bridge.sync_from_store()
        bridge.refresh_store()

        rows = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM postings"
        ).fetchone()["c"]
        self.assertEqual(rows, 2)
        vouchers = self.store.list_vouchers()
        self.assertEqual(len(vouchers), 2)
        self.assertTrue(all(row.get("ledger_event_id") for row in vouchers))

    def test_batch_sources_survive_projection_for_confirmed_counter(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "5001 主营业务收入", "贷方": 88.0,
                 "摘要": "平台订单", "source": "batch_platform"},
                {"科目": "1012 其他货币资金", "借方": 88.0,
                 "摘要": "平台订单", "source": "batch_platform"},
            ],
            voucher_date="2026-09-02",
        )
        bridge.sync_from_store()
        bridge.refresh_store()
        projected = self.store.list_vouchers()
        self.assertEqual({row["source"] for row in projected}, {"batch_platform"})
        event = bridge.ledger.db.execute(
            "SELECT type FROM events ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertIn(event["type"], {"SALE_INVOICED", "SALE_UNINVOICED"})

    def test_natural_language_expense_is_not_recorded_as_adjustment(self):
        from natural_entry import build_voucher_plan, post_voucher_plan

        bridge = self._make_bridge()
        plan = build_voucher_plan(
            "老板垫付299元购买办公软件会员",
            {
                "record": {"subject": "5602 管理费用-办公费"},
                "match_type": "exact",
                "rule_category": "办公费",
                "rule_basis": "办公软件",
                "recommendation_reason": "购买办公软件",
            },
        )
        post_voucher_plan(self.store, plan)
        bridge.sync_from_store()
        event = bridge.ledger.db.execute(
            "SELECT type FROM events ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(event["type"], "EXPENSE")
        self.assertNotEqual(event["type"], "ADJUSTMENT")
        self.assertEqual(bridge.ledger.invariants(), [])

    def test_opening_balance_survives_bridge_sync_and_balance_rebuild(self):
        self.store.upsert_opening_balance({
            "period": "2026-09", "subject": "1002 银行存款",
            "debit_balance": 100.0,
        })
        self.store.upsert_opening_balance({
            "period": "2026-09", "subject": "3001 实收资本",
            "credit_balance": 100.0,
        })
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "1002 银行存款", "借方": 20.0, "摘要": "期初后收款"},
                {"科目": "5001 主营业务收入", "贷方": 20.0, "摘要": "期初后收款"},
            ],
            voucher_date="2026-09-10",
        )
        bridge.sync_from_store()
        self.assertEqual(bridge.ledger.invariants(), [])
        balance = bridge.ledger.balance("1002", "2026-09")
        self.assertEqual(balance["debit_minor"], 12000)
        self.assertEqual(balance["closing_minor"], 12000)

    def test_legacy_edit_of_v2_voucher_adds_append_only_adjustment(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "1002 银行存款", "借方": 100.0, "摘要": "原始金额"},
                {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "原始金额"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        bridge.refresh_store()

        voucher_no = self.store.list_vouchers()[0]["voucher_no"]
        self.store.replace_voucher_group(
            voucher_no,
            [
                {"科目": "1002 银行存款", "借方": 120.0, "摘要": "调整后金额"},
                {"科目": "5001 主营业务收入", "贷方": 120.0, "摘要": "调整后金额"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        bridge.refresh_store()

        events = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events"
        ).fetchone()["c"]
        self.assertGreaterEqual(events, 2)
        self.assertEqual(bridge.ledger.invariants(), [])
        self.assertEqual(
            round(sum(row["debit"] - row["credit"] for row in self.store.list_vouchers()), 2),
            0.0,
        )
        projected = self.store.list_vouchers()
        self.assertEqual(len(projected), 2)
        self.assertEqual(
            round(sum(row["debit"] for row in projected), 2), 120.0
        )

    def test_repeated_sync_after_edit_does_not_duplicate_adjustments(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "1002 银行存款", "借方": 100.0, "摘要": "原始金额"},
                {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "原始金额"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        baseline_adjustments = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"]
        voucher_no = self.store.list_vouchers()[0]["voucher_no"]
        self.store.replace_voucher_group(
            voucher_no,
            [
                {"科目": "1002 银行存款", "借方": 120.0, "摘要": "调整后金额"},
                {"科目": "5001 主营业务收入", "贷方": 120.0, "摘要": "调整后金额"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        first_count = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"] - baseline_adjustments
        bridge.sync_from_store()
        bridge.sync_from_store()
        second_count = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"] - baseline_adjustments
        self.assertEqual(first_count, 1)
        self.assertEqual(second_count, 1)
        self.assertEqual(bridge.ledger.invariants(), [])

    def test_deleting_legacy_voucher_appends_one_zeroing_adjustment(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines(
            [
                {"科目": "1002 银行存款", "借方": 80.0, "摘要": "待撤销结转"},
                {"科目": "5001 主营业务收入", "贷方": 80.0, "摘要": "待撤销结转"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        baseline_adjustments = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"]
        voucher_no = self.store.list_vouchers()[0]["voucher_no"]
        self.store.delete_voucher_numbers([voucher_no])
        bridge.sync_from_store()
        first_count = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"] - baseline_adjustments
        bridge.sync_from_store()
        second_count = bridge.ledger.db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"] - baseline_adjustments
        self.assertEqual(first_count, 1)
        self.assertEqual(second_count, 1)
        self.assertEqual(self.store.list_vouchers(), [])
        self.assertEqual(bridge.ledger.invariants(), [])

    def test_backup_contains_v2_ledger_and_restore_round_trips_it(self):
        bridge = self._make_bridge()
        bridge.ledger.append_event("ADJUSTMENT", "2026-09-04", {"marker": "keep"})
        backup = self.store.create_backup("运行中备份")

        with zipfile.ZipFile(backup) as archive:
            self.assertIn("v2_ledger.db", archive.namelist())

        bridge.ledger.db.execute(
            "INSERT INTO documents(doc_id, doc_type, doc_key, facts_json) "
            "VALUES('after-backup','TEMP','1','{}')"
        )
        bridge.ledger.db.commit()
        self.store.restore_backup(backup)

        check = Ledger(self.root / "v2_ledger.db", device="restore-check")
        try:
            self.assertEqual(
                check.db.execute(
                    "SELECT COUNT(*) AS c FROM documents WHERE doc_id='after-backup'"
                ).fetchone()["c"],
                0,
            )
            self.assertEqual(
                check.db.execute(
                    "SELECT COUNT(*) AS c FROM events"
                ).fetchone()["c"],
                1,
            )
        finally:
            check.close()

    def test_tampered_v2_snapshot_in_backup_is_rejected(self):
        bridge = self._make_bridge()
        bridge.ledger.append_event(
            "ADJUSTMENT", "2026-09-04", {"marker": "backup-check"}
        )
        backup = self.store.create_backup("篡改前备份")
        tampered = self.root / "tampered-backup.zip"
        with zipfile.ZipFile(backup) as source, zipfile.ZipFile(
            tampered, "w", zipfile.ZIP_DEFLATED
        ) as target:
            manifest = json.loads(source.read("manifest.json").decode("utf-8"))
            broken = b"not-a-sqlite-database"
            manifest["files"]["v2_ledger.db"] = hashlib.sha256(broken).hexdigest()
            target.writestr("v2_ledger.db", broken)
            for name in source.namelist():
                if name not in {"manifest.json", "v2_ledger.db"}:
                    target.writestr(name, source.read(name))
            target.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
        with self.assertRaises(ValueError):
            self.store.validate_backup(tampered)

    def test_restore_second_stage_failure_rolls_back_both_databases(self):
        bridge = self._make_bridge()
        bridge.ledger.append_event(
            "ADJUSTMENT", "2026-09-04", {"marker": "before-backup"}
        )
        backup = self.store.create_backup("回退测试")
        bridge.ledger.append_event(
            "ADJUSTMENT", "2026-09-05", {"marker": "after-backup"}
        )
        before_settings = self.store.get_settings()
        before_events = bridge.ledger.db.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        original_initialize = self.store._initialize_database
        calls = {"count": 0}

        def fail_once():
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("模拟恢复第二阶段失败")
            return original_initialize()

        with patch.object(
            self.store, "_initialize_database", side_effect=fail_once
        ):
            with self.assertRaisesRegex(RuntimeError, "第二阶段"):
                self.store.restore_backup(backup)

        self.assertEqual(calls["count"], 2)
        self.assertTrue(self.store.integrity_check()["ok"])
        self.assertEqual(self.store.get_settings(), before_settings)
        self.assertEqual(
            bridge.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0],
            before_events,
        )

    def test_side_documents_and_invoice_metadata_are_mirrored(self):
        bridge = self._make_bridge()
        self.store._write_json(self.store.invoices_path, [{
            "id": "inv-1",
            "invoice_no": "INV-RUNTIME-1",
            "invoice_date": "2026-09-05",
            "issuer": "销售方",
            "receiver": "购买方",
        }])
        self.store._write_json(self.store.bank_transactions_path, [{
            "id": "bank-1",
            "date": "2026-09-05",
            "counterparty": "银行客户",
            "fingerprint": "must-not-be-copied",
        }])
        self.store._write_json(self.store.payroll_path, [{
            "id": "pay-1",
            "pay_date": "2026-09-10",
            "employee_name": "员工甲",
        }])
        self.store._write_json(self.store.tax_periods_path, {
            "2026-09": {"status": "已归档"}
        })

        counts = {
            row["doc_type"]: row["count"]
            for row in bridge.ledger.db.execute(
                "SELECT doc_type, COUNT(*) AS count FROM documents GROUP BY doc_type"
            )
        }
        self.assertEqual(counts["INVOICE"], 1)
        self.assertEqual(counts["BANK_TXN"], 1)
        self.assertEqual(counts["PAYROLL_ROW"], 1)
        self.assertEqual(counts["TAX_PERIOD"], 1)
        bank_facts = bridge.ledger.db.execute(
            "SELECT facts_json FROM documents "
            "WHERE doc_type='BANK_TXN' AND doc_key='bank-1'"
        ).fetchone()["facts_json"]
        self.assertNotIn("fingerprint", bank_facts)
        self.assertEqual(
            bridge.ledger.db.execute(
                "SELECT status FROM periods WHERE period='2026-09'"
            ).fetchone()[0],
            "CLOSED",
        )
        self.store._write_json(self.store.tax_periods_path, {
            "2026-09": {"status": "待复核"}
        })
        bridge.sync_from_store()
        self.assertEqual(
            bridge.ledger.db.execute(
                "SELECT status FROM periods WHERE period='2026-09'"
            ).fetchone()[0],
            "OPEN",
        )

    def test_money_helpers_reject_invalid_amounts_and_callback_fires(self):
        from ledger_bridge import _account_code, _minor, _voucher_line

        with self.assertRaises(Exception):
            _minor(True)
        with self.assertRaises(Exception):
            _minor("1.001")
        with self.assertRaises(Exception):
            _minor("12,34")
        self.assertEqual(_account_code({"subject": "1002 银行存款"}), "1002")
        with self.assertRaises(Exception):
            _voucher_line({"debit": "1", "credit": "1"})

        bridge = self._make_bridge()
        called = []
        bridge.on_projected = lambda: called.append(True)
        bridge.publish_ledger_change()
        self.assertEqual(called, [True])

    def test_bridge_keeps_unposted_group_draft_and_never_repaints_it_posted(self):
        from ledger_bridge import _voucher_line
        bridge = self._make_bridge()
        rows = [
            {"voucher_no": "DRAFT-1", "date": "2026-09-08",
             "source": "manual", "status": "已反过账",
             "subject": "5602 管理费用", "subject_code": "5602",
             "debit": 100, "credit": 0, "line_no": 1},
            {"voucher_no": "DRAFT-1", "date": "2026-09-08",
             "source": "manual", "status": "已反过账",
             "subject": "1002 银行存款", "subject_code": "1002",
             "debit": 0, "credit": 100, "line_no": 2},
        ]
        lines = [_voucher_line(row) for row in rows]
        bridge._append_voucher_group("DRAFT-1", rows, lines, False)
        voucher = bridge.ledger.db.execute(
            "SELECT status FROM vouchers WHERE voucher_no='DRAFT-1'"
        ).fetchone()
        event = bridge.ledger.db.execute(
            "SELECT status FROM events WHERE event_id=(SELECT event_id FROM postings "
            "WHERE voucher_no='DRAFT-1' LIMIT 1)"
        ).fetchone()
        self.assertEqual(voucher["status"], "DRAFT")
        self.assertEqual(event["status"], "DRAFT")
        self.assertEqual(bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM balances"
        ).fetchone()["c"], 0)

    def test_bridge_append_group_rolls_back_all_rows_on_error(self):
        from ledger_bridge import _voucher_line
        bridge = self._make_bridge()
        rows = [
            {"voucher_no": "ROLLBACK-1", "date": "2026-09-08",
             "source": "manual", "status": "已记账", "subject": "1002 银行存款",
             "subject_code": "1002", "debit": 100, "credit": 0, "line_no": 1},
            {"voucher_no": "ROLLBACK-1", "date": "2026-09-08",
             "source": "manual", "status": "已记账", "subject": "5001 主营业务收入",
             "subject_code": "5001", "debit": 0, "credit": 100, "line_no": 2},
        ]
        lines = [_voucher_line(row) for row in rows]
        original = bridge.ledger.add_posting
        calls = {"n": 0}
        def fail_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated posting crash")
            return original(*args, **kwargs)
        with patch.object(bridge.ledger, "add_posting", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "posting crash"):
                bridge._append_voucher_group("ROLLBACK-1", rows, lines, True)
        self.assertEqual(bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM postings WHERE voucher_no='ROLLBACK-1'"
        ).fetchone()["c"], 0)
        self.assertEqual(bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM vouchers WHERE voucher_no='ROLLBACK-1'"
        ).fetchone()["c"], 0)
        self.assertEqual(bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM events WHERE payload_json LIKE '%ROLLBACK-1%'"
        ).fetchone()["c"], 0)

    def test_pending_v2_sync_is_replayed_before_reopen_projection(self):
        bridge = self._make_bridge()
        self.store.set_document_listener(
            lambda _names: (_ for _ in ()).throw(RuntimeError("v2 temporarily down"))
        )
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 55.0},
            {"科目": "5001 主营业务收入", "贷方": 55.0},
        ], voucher_date="2026-09-09")
        self.assertTrue(self.store.has_pending_v2_sync())
        bridge.close()
        self.bridge = None
        self.store.close()
        self.store = FinanceDataStore(
            self.root, "enterprise", "小企业会计", "小企业会计准则",
        )
        from ledger_bridge import LedgerBridge
        self.bridge = LedgerBridge(self.store)
        self.assertFalse(self.store.has_pending_v2_sync())
        self.assertEqual(self.store.list_vouchers()[0]["debit"], 55.0)
        self.assertEqual(self.bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM postings"
        ).fetchone()["c"], 2)

    def test_cross_month_same_amount_rebuilds_old_and_new_period(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 100.0, "摘要": "原始业务"},
            {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "原始业务"},
        ], voucher_date="2026-09-03")
        voucher_no = self.store.list_vouchers()[0]["voucher_no"]
        bridge.refresh_store()
        self.store.replace_voucher_group(
            voucher_no,
            [
                {"科目": "1002 银行存款", "借方": 100.0, "摘要": "跨月更正"},
                {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "跨月更正"},
            ],
            voucher_date="2026-10-03",
        )
        bridge.sync_from_store()
        bridge.refresh_store()
        self.assertEqual(bridge.ledger.balance("1002", "2026-09")["closing_minor"], 0)
        self.assertEqual(bridge.ledger.balance("1002", "2026-10")["debit_minor"], 10000)
        projected = self.store.list_vouchers()
        self.assertEqual(len({row["voucher_no"] for row in projected}), 1)
        self.assertEqual(projected[0]["period"], "2026-10")
        self.assertEqual(projected[0]["description"], "跨月更正")
        adjustment_count = bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM events "
            "WHERE type='ADJUSTMENT' AND payload_json LIKE '%adjusted_voucher_no%'"
        ).fetchone()["c"]
        bridge.sync_from_store()
        bridge.sync_from_store()
        self.assertEqual(adjustment_count, bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM events "
            "WHERE type='ADJUSTMENT' AND payload_json LIKE '%adjusted_voucher_no%'"
        ).fetchone()["c"])

    def test_metadata_only_edit_is_preserved_without_duplicate_adjustments(self):
        bridge = self._make_bridge()
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 100.0, "摘要": "原始标签"},
            {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "原始标签"},
        ], voucher_date="2026-09-03")
        voucher_no = self.store.list_vouchers()[0]["voucher_no"]
        bridge.refresh_store()
        self.store.replace_voucher_group(
            voucher_no,
            [
                {"科目": "1002 银行存款", "借方": 100.0, "摘要": "新现金流标签",
                 "cash_flow_category": "operating_other_receipt"},
                {"科目": "5001 主营业务收入", "贷方": 100.0, "摘要": "新现金流标签",
                 "cash_flow_category": "operating_other_payment"},
            ],
            voucher_date="2026-09-03",
        )
        bridge.sync_from_store()
        bridge.refresh_store()
        projected = self.store.list_vouchers()
        self.assertEqual(len({row["voucher_no"] for row in projected}), 1)
        self.assertEqual(projected[0]["description"], "新现金流标签")
        self.assertEqual(
            projected[0]["cash_flow_category"], "operating_other_receipt"
        )
        first = bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"]
        bridge.sync_from_store()
        second = bridge.ledger.db.execute(
            "SELECT COUNT(*) c FROM events WHERE type='ADJUSTMENT'"
        ).fetchone()["c"]
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
