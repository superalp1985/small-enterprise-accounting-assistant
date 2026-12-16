#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1 → v2 迁移测试：金额精确、来源映射、未过账排除、不变量、幂等。"""
import json
import tempfile
import unittest
from pathlib import Path

from finance_store import FinanceDataStore
from ledger import Ledger
from migrate_v1_v2 import UNPOSTED, event_type_for, main, migrate, money_minor


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.v1_dir = root / "v1"
        self.led_path = root / "v2.db"
        self.store = FinanceDataStore(self.v1_dir, "enterprise", "小企业会计", "小企业会计准则")
        # 期初余额
        self.store.upsert_opening_balance({"period": "2026-01", "subject": "1002 银行存款",
                                           "subject_code": "1002", "debit_balance": 2000.0,
                                           "credit_balance": 0.0})
        self.store.upsert_opening_balance({"period": "2026-01", "subject": "3001 实收资本",
                                           "subject_code": "3001", "debit_balance": 0.0,
                                           "credit_balance": 2000.0})
        # 手工凭证（借贷各 100.00）
        self.store.add_voucher_lines(
            [{"subject": "1002 银行存款", "subject_code": "1002", "debit": 100.0, "credit": 0.0,
              "description": "收款", "source": "manual"},
             {"subject": "5001 主营业务收入", "subject_code": "5001", "debit": 0.0, "credit": 100.0,
              "description": "收款", "source": "manual"}],
            voucher_no="202601-0001", voucher_date="2026-01-05")
        # 工资计提
        self.store.add_voucher_lines(
            [{"subject": "5602 管理费用", "subject_code": "5602", "debit": 50.0, "credit": 0.0,
              "description": "工资", "source": "payroll"},
             {"subject": "2211 应付职工薪酬", "subject_code": "2211", "debit": 0.0, "credit": 50.0,
              "description": "工资", "source": "payroll"}],
            voucher_no="202601-0002", voucher_date="2026-01-25")
        # 期末结转 + 一张反过账凭证
        self.store.add_voucher_lines(
            [{"subject": "5001 主营业务收入", "subject_code": "5001", "debit": 100.0, "credit": 0.0,
              "description": "结转", "source": "period_close"},
             {"subject": "3103 本年利润", "subject_code": "3103", "debit": 0.0, "credit": 100.0,
              "description": "结转", "source": "period_close"}],
            voucher_no="202601-0003", voucher_date="2026-01-31")
        self.store.add_voucher_lines(
            [{"subject": "1001 库存现金", "subject_code": "1001", "debit": 7.0, "credit": 0.0,
              "description": "反过账", "source": "manual"},
             {"subject": "5601 销售费用", "subject_code": "5601", "debit": 0.0, "credit": 7.0,
              "description": "反过账", "source": "manual"}],
            voucher_no="202601-0004", voucher_date="2026-01-15")
        self.store.unpost_voucher("202601-0004")
        self.store.upsert_invoice({"invoice_no": "INV-0001", "doc_type": "INVOICE",
                                   "issuer": "甲方", "receiver": "乙方",
                                   "invoice_date": "2026-01-06", "amount": 100.0})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_money_minor(self):
        self.assertEqual(money_minor(100.0), 10000)
        self.assertEqual(money_minor("1,030.00"), 103000)
        self.assertEqual(money_minor(0), 0)
        self.assertEqual(money_minor(""), 0)
        with self.assertRaises(Exception):
            money_minor(1.005)

    def test_event_type_mapping(self):
        self.assertEqual(event_type_for("manual", []), "ADJUSTMENT")
        self.assertEqual(event_type_for("payroll", []), "PAYROLL_ACCRUAL")
        self.assertEqual(event_type_for("period_close", []), "PERIOD_CLOSE")
        self.assertEqual(event_type_for("depreciation", []), "FA_DEPRECIATION")
        self.assertEqual(event_type_for("tax_accrual", []), "VAT_ACCRUAL")
        self.assertEqual(event_type_for("invoice", []), "SALE_INVOICED")
        self.assertEqual(event_type_for("unknown_src", []), "ADJUSTMENT")
        self.assertEqual(event_type_for("", [{"subject_code": "5001"}]), "SALE_INVOICED")
        self.assertEqual(event_type_for("", [{"subject_code": "1002"}]), "ADJUSTMENT")

    def test_migrate_counts_and_amounts(self):
        stats = migrate(self.v1_dir, self.led_path, device="dev-mig")
        self.assertEqual(stats["violations"], [])
        self.assertEqual(stats["schema_version"], "2.0.0")
        # 3 张过账凭证 + 1 张反过账 = 4 事件；另加 1 个期初事件
        self.assertEqual(stats["events"], 5)
        self.assertEqual(stats["vouchers"], 5)
        self.assertEqual(stats["opening_events"], 1)
        self.assertEqual(stats["documents"], 1)
        self.assertEqual(stats["skipped_unposted"], 1)
        # 4 张凭证 × 2 行 + 期初 2 行 = 10
        self.assertEqual(stats["postings"], 10)
        with Ledger(self.led_path) as led:
            rows = led.db.execute(
                "SELECT v.voucher_no, p.account_code, p.side, p.amount_minor, v.status "
                "FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no ORDER BY v.voucher_no, p.line_no"
            ).fetchall()
        got = {(r["voucher_no"], r["account_code"], r["side"]): r["amount_minor"] for r in rows}
        self.assertEqual(got[("202601-0001", "1002", "D")], 10000)
        self.assertEqual(got[("202601-0001", "5001", "C")], 10000)
        self.assertEqual(got[("202601-0002", "5602", "D")], 5000)
        self.assertEqual(got[("202601-0004", "1001", "D")], 700)
        # 期初：1002 借 200000 分、3001 贷 200000 分
        self.assertEqual(got[("OPENING-2026-01", "1002", "D")], 200000)
        self.assertEqual(got[("OPENING-2026-01", "3001", "C")], 200000)
        # 反过账凭证 → DRAFT
        statuses = {r["voucher_no"]: r["status"] for r in rows}
        self.assertEqual(statuses["202601-0004"], "DRAFT")
        self.assertEqual(statuses["202601-0001"], "POSTED")

    def test_unposted_excluded_from_balances(self):
        migrate(self.v1_dir, self.led_path, device="dev-mig")
        with Ledger(self.led_path) as led:
            codes = {r["account_code"] for r in led.db.execute("SELECT DISTINCT account_code FROM balances")}
            self.assertNotIn("5601", codes)      # 反过账的销售费用不应出现
            self.assertIn("1002", codes)
            self.assertEqual(led.invariants(), [])
            bal = led.db.execute(
                "SELECT * FROM balances WHERE account_code='1002' AND period='2026-01'").fetchone()
            self.assertEqual(bal["opening_minor"], 0)
            self.assertEqual(bal["debit_minor"], 200000 + 10000)   # 期初 2000 元 + 收款 100 元
            self.assertEqual(bal["closing_minor"], 210000)

    def test_source_types_recorded(self):
        stats = migrate(self.v1_dir, self.led_path, device="dev-mig")
        self.assertEqual(stats["source_types"], {"manual": 2, "payroll": 1, "period_close": 1})

    def test_remigration_same_totals(self):
        a = migrate(self.v1_dir, self.led_path, device="dev-mig")
        b = migrate(self.v1_dir, Path(self.tmp.name) / "v2b.db", device="dev-mig")
        self.assertEqual(a["postings"], b["postings"])
        self.assertEqual(a["amount_minor_total"], b["amount_minor_total"])

    def test_remigration_into_same_ledger_is_idempotent(self):
        first = migrate(self.v1_dir, self.led_path, device="dev-mig")
        second = migrate(self.v1_dir, self.led_path, device="dev-mig")
        with Ledger(self.led_path) as led:
            counts = {
                table: led.db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in ("events", "vouchers", "postings", "documents")
            }
            violations = led.invariants()
        self.assertEqual(first["postings"], second["postings"])
        self.assertEqual(counts["postings"], first["postings"])
        self.assertEqual(counts["events"], first["events"])
        self.assertEqual(violations, [])

    def test_migration_log_written(self):
        migrate(self.v1_dir, self.led_path, device="dev-mig")
        with Ledger(self.led_path) as led:
            row = led.db.execute("SELECT from_version, to_version FROM migration_log").fetchone()
        self.assertEqual((row["from_version"], row["to_version"]), ("1.7.7", "2.0.0"))

    def test_event_types_registered(self):
        migrate(self.v1_dir, self.led_path, device="dev-mig")
        with Ledger(self.led_path) as led:
            n = led.db.execute("SELECT COUNT(*) c FROM event_type_defs").fetchone()["c"]
        self.assertGreaterEqual(n, 94)

    def test_documents_have_invoice_keys(self):
        migrate(self.v1_dir, self.led_path, device="dev-mig")
        with Ledger(self.led_path) as led:
            keys = [r["doc_key"] for r in led.db.execute(
                "SELECT doc_key FROM documents WHERE doc_type='INVOICE'")]
            side = {r["doc_type"]: r["n"] for r in led.db.execute(
                "SELECT doc_type, COUNT(*) n FROM documents "
                "WHERE doc_type<>'INVOICE' GROUP BY doc_type")}
        self.assertEqual(keys, ["INV-0001"])
        # 侧表（期初/税期/设置…）也要进 documents，否则投影丢数据
        self.assertEqual(side.get("OPENING_BALANCE_ROW"), 2)
        self.assertIn("SETTINGS", side)
        self.assertGreaterEqual(side.get("SETTINGS", 0), 5)


class MigrationEdgeTests(unittest.TestCase):
    """补覆盖率：空账套、CLI、异常输入。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_money_minor_bool(self):
        with self.assertRaises(Exception):
            money_minor(True)

    def test_empty_v1_dir(self):
        stats = migrate(self.root / "empty", self.root / "v2.db", device="d")
        self.assertEqual(stats["events"], 0)
        self.assertEqual(stats["postings"], 0)
        self.assertEqual(stats["violations"], [])

    def test_cli_main(self):
        d = self.root / "cli"
        st = FinanceDataStore(d / "v1", "enterprise", "小企业会计", "小企业会计准则")
        st.add_voucher_lines([{"subject": "1002 银行存款", "subject_code": "1002", "debit": 1.0,
                               "credit": 0.0, "description": "x", "source": "manual"},
                              {"subject": "5001 主营业务收入", "subject_code": "5001", "debit": 0.0,
                               "credit": 1.0, "description": "x", "source": "manual"}],
                             voucher_no="V-1", voucher_date="2026-01-05")
        st.close()
        rc = main([str(d / "v1"), str(self.root / "out.db"), "--device", "cli"])
        self.assertEqual(rc, 0)

    def test_invoice_without_number(self):
        d = self.root / "nokey"
        st = FinanceDataStore(d / "v1", "enterprise", "小企业会计", "小企业会计准则")
        st.upsert_invoice({"doc_type": "INVOICE", "issuer": "甲方", "receiver": "乙方",
                           "invoice_date": "2026-01-05", "amount": 1.0})
        st.close()
        stats = migrate(d / "v1", self.root / "v2.db", device="d")
        self.assertEqual(stats["documents"], 1)
        with Ledger(self.root / "v2.db") as led:
            keys = [r["doc_key"] for r in led.db.execute("SELECT doc_key FROM documents")]
        self.assertTrue(all(k for k in keys))

    def test_event_type_for_missing_code(self):
        self.assertEqual(event_type_for("", [{}]), "ADJUSTMENT")

    def test_unposted_only_voucher(self):
        d = self.root / "unposted"
        st = FinanceDataStore(d / "v1", "enterprise", "小企业会计", "小企业会计准则")
        st.add_voucher_lines([{"subject": "1001 库存现金", "subject_code": "1001", "debit": 5.0,
                               "credit": 0.0, "description": "u", "source": "manual"},
                              {"subject": "5601 销售费用", "subject_code": "5601", "debit": 0.0,
                               "credit": 5.0, "description": "u", "source": "manual"}],
                             voucher_no="V-U", voucher_date="2026-01-05")
        st.unpost_voucher("V-U")
        st.close()
        stats = migrate(d / "v1", self.root / "v2.db", device="d")
        self.assertEqual(stats["skipped_unposted"], 1)
        with Ledger(self.root / "v2.db") as led:
            self.assertEqual(led.db.execute("SELECT COUNT(*) c FROM balances").fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()
