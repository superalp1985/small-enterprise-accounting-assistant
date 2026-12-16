#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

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

    def test_money_helpers_reject_invalid_amounts_and_callback_fires(self):
        from ledger_bridge import _account_code, _minor, _voucher_line

        with self.assertRaises(Exception):
            _minor(True)
        with self.assertRaises(Exception):
            _minor("1.001")
        self.assertEqual(_account_code({"subject": "1002 银行存款"}), "1002")
        with self.assertRaises(Exception):
            _voucher_line({"debit": "1", "credit": "1"})

        bridge = self._make_bridge()
        called = []
        bridge.on_projected = lambda: called.append(True)
        bridge.publish_ledger_change()
        self.assertEqual(called, [True])


if __name__ == "__main__":
    unittest.main()
