#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import hashlib
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from openpyxl import load_workbook

from finance_exporter import export_finance_workbook
from finance_store import FinanceDataStore
from legal_notice import LEGAL_NOTICE_SUMMARY, POLICY_PRESET_REVIEW_DATE, POLICY_SOURCES
from logger import AuditLogger
from management_dialogs import company_profile_errors, normalize_credit_code


class FinanceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = FinanceDataStore(
            self.root / "small_enterprise",
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_export_directory_defaults_are_portable(self):
        settings = self.store.get_settings()
        self.assertEqual(settings["export"]["default_dir"], "exports")
        self.assertEqual(
            self.store.resolve_export_dir(settings["export"]["default_dir"]),
            self.store.data_dir / "exports",
        )

        legacy = self.store.data_dir / "exports"
        settings["export"]["default_dir"] = str(legacy)
        self.store.save_settings(settings)
        self.assertEqual(
            self.store.get_settings()["export"]["default_dir"],
            "exports",
        )

    def test_multiple_drafts_are_upserted_together(self):
        saved = self.store.add_drafts([
            {"type": "batch", "description": "票据一"},
            {"type": "batch", "description": "票据二"},
        ])
        self.assertEqual(len(saved), 2)
        self.assertNotEqual(saved[0]["id"], saved[1]["id"])

        updated = self.store.add_drafts([
            {**saved[0], "description": "票据一已修改"},
            {"type": "manual", "description": "手工草稿"},
        ])
        self.assertEqual(len(updated), 2)
        drafts = self.store.list_drafts()
        self.assertEqual(len(drafts), 3)
        by_id = {row["id"]: row for row in drafts}
        self.assertEqual(by_id[saved[0]["id"]]["description"], "票据一已修改")

        self.store.delete_drafts([saved[0]["id"], saved[1]["id"]])
        remaining = self.store.list_drafts()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["type"], "manual")

    def test_company_profile_validation_and_fixed_product_scope(self):
        self.assertEqual(
            company_profile_errors({"company": {"name": "", "credit_code": ""}}),
            ["请填写企业名称", "请填写统一社会信用代码/税号"],
        )
        self.assertEqual(
            normalize_credit_code(" 91110101ma00000001 "),
            "91110101MA00000001",
        )

        settings = self.store.get_settings()
        settings["company"].update({
            "name": "  测试科技有限公司  ",
            "credit_code": " 91110101ma00000001 ",
            "taxpayer_type": "一般纳税人",
            "currency": "美元",
        })
        settings["tax"].update({
            "small_low_profit": False,
            "invoice_required": False,
            "input_vat_deductible": True,
        })
        settings["accounting"].update({
            "standard": "企业会计准则",
            "fiscal_year_start": "04-01",
            "auto_backup": False,
        })
        self.store.save_settings(settings)

        loaded = self.store.get_settings()
        self.assertEqual(company_profile_errors(loaded), [])
        self.assertEqual(loaded["company"]["name"], "测试科技有限公司")
        self.assertEqual(loaded["company"]["credit_code"], "91110101MA00000001")
        self.assertEqual(loaded["company"]["taxpayer_type"], "小规模纳税人")
        self.assertEqual(loaded["company"]["currency"], "人民币")
        self.assertTrue(loaded["tax"]["small_low_profit"])
        self.assertTrue(loaded["tax"]["invoice_required"])
        self.assertFalse(loaded["tax"]["input_vat_deductible"])
        self.assertEqual(loaded["accounting"]["standard"], "小企业会计准则")
        self.assertEqual(loaded["accounting"]["fiscal_year_start"], "01-01")
        self.assertTrue(loaded["accounting"]["auto_backup"])

    def _seed_balanced_ledger(self):
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 100, "摘要": "服务收款", "source": "manual"},
            {"科目": "5001 主营业务收入", "贷方": 100, "摘要": "服务收款", "source": "manual"},
        ], voucher_date="2026-07-01")
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 40, "摘要": "办公支出", "source": "manual"},
            {"科目": "1002 银行存款", "贷方": 40, "摘要": "办公支出", "source": "manual"},
        ], voucher_date="2026-07-02")

    def test_balanced_voucher_and_atomic_json_persistence(self):
        added = self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 88.8, "摘要": "软件订阅"},
            {"科目": "1002 银行存款", "贷方": 88.8, "摘要": "软件订阅"},
        ], voucher_date="2026-07-03")
        self.assertEqual(len(added), 2)
        self.assertEqual(added[0]["voucher_no"], added[1]["voucher_no"])
        self.assertEqual(sum(row["debit"] for row in added), 88.8)
        self.assertEqual(sum(row["credit"] for row in added), 88.8)
        self.assertFalse((self.store.data_dir / ".ledger.json.tmp").exists())

        with self.assertRaises(ValueError):
            self.store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 10},
                {"科目": "1002 银行存款", "贷方": 9},
            ], voucher_date="2026-07-03")

    def test_batch_invoice_and_voucher_posting_is_atomic(self):
        entries = [
            {
                "voucher_date": "2026-07-05",
                "lines": [
                    {"科目": "5602 管理费用", "借方": 58.2, "摘要": "茶叶"},
                    {"科目": "1002 银行存款", "贷方": 58.2, "摘要": "茶叶"},
                ],
                "invoice": {
                    "invoice_no": "26952000003230149426",
                    "invoice_date": "2026-07-05",
                    "amount": 51.5, "tax_amount": 6.7, "total_amount": 58.2,
                },
            },
            {
                "voucher_date": "2026-07-05",
                "lines": [
                    {"科目": "5602 管理费用", "借方": 101, "摘要": "服务费"},
                    {"科目": "1002 银行存款", "贷方": 101, "摘要": "服务费"},
                ],
                "invoice": {
                    "invoice_code": "011001", "invoice_no": "00012345",
                    "invoice_date": "2026-07-05",
                    "amount": 100, "tax_amount": 1, "total_amount": 101,
                },
            },
        ]
        posted = self.store.post_invoice_vouchers(entries)
        self.assertEqual(len(posted), 2)
        self.assertEqual(len(self.store.list_vouchers()), 4)
        self.assertEqual(len(self.store.list_invoices()), 2)
        self.assertNotEqual(posted[0]["voucher_no"], posted[1]["voucher_no"])

        ledger_before = self.store.list_vouchers(include_unposted=True)
        invoices_before = self.store.list_invoices()
        invalid = [entries[0], {**entries[1], "lines": [
            {"科目": "5602 管理费用", "借方": 10},
            {"科目": "1002 银行存款", "贷方": 9},
        ]}]
        with self.assertRaises(ValueError):
            self.store.post_invoice_vouchers(invalid)
        self.assertEqual(self.store.list_vouchers(include_unposted=True), ledger_before)
        self.assertEqual(self.store.list_invoices(), invoices_before)

    def test_zero_tax_exempt_invoice_keeps_zero_tax_and_total(self):
        invoice = self.store.upsert_invoice({
            "invoice_no": "EXEMPT-001", "invoice_date": "2026-07-05",
            "invoice_type": "进项", "document_type": "正常发票",
            "invoice_form": "数电普通发票", "price_tax_mode": "含税",
            "tax_treatment": "免税项目",
            "amount": 4500.0, "tax_amount": 0.0, "total_amount": 4500.0,
        })
        self.assertEqual(invoice["amount"], 4500.0)
        self.assertEqual(invoice["tax_amount"], 0.0)
        self.assertEqual(invoice["total_amount"], 4500.0)

    def test_same_invoice_cannot_be_posted_twice(self):
        entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 58.2, "摘要": "茶叶"},
                {"科目": "1002 银行存款", "贷方": 58.2, "摘要": "茶叶"},
            ],
            "invoice": {
                "invoice_no": "ONLY-ONCE-001", "invoice_date": "2026-07-05",
                "invoice_type": "进项", "amount": 51.5,
                "tax_amount": 6.7, "total_amount": 58.2,
            },
        }
        self.store.post_invoice_vouchers([entry])
        before = len(self.store.list_vouchers())
        with self.assertRaisesRegex(ValueError, "已经入账"):
            self.store.post_invoice_vouchers([entry])
        self.assertEqual(len(self.store.list_vouchers()), before)

    def test_storage_rejects_invoice_voucher_direction_and_amount_mismatch(self):
        red_entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "1002 银行存款", "借方": 101, "摘要": "正向错误分录"},
                {"科目": "5001 主营业务收入", "贷方": 100, "摘要": "正向错误分录"},
                {"科目": "2221 应交税费", "贷方": 1, "摘要": "正向错误分录"},
            ],
            "invoice": {
                "invoice_code": "A", "invoice_no": "RED-DIR-001",
                "invoice_date": "2026-07-05", "invoice_type": "销项",
                "document_type": "红字发票", "original_invoice_no": "BLUE-001",
                "amount": 100, "tax_amount": 1, "total_amount": 101,
            },
        }
        before_ledger = len(self.store.list_vouchers())
        with self.assertRaisesRegex(ValueError, "红字销项发票必须冲减收入"):
            self.store.post_invoice_vouchers([red_entry])
        self.assertEqual(len(self.store.list_vouchers()), before_ledger)
        self.assertEqual(self.store.list_invoices(), [])

        mismatch_entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "1002 银行存款", "借方": 90, "摘要": "金额不平"},
                {"科目": "5001 主营业务收入", "贷方": 90, "摘要": "金额不平"},
            ],
            "invoice": {
                "invoice_code": "B", "invoice_no": "AMOUNT-MISMATCH",
                "invoice_date": "2026-07-05", "invoice_type": "销项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }
        with self.assertRaisesRegex(ValueError, "借贷合计与发票价税合计不一致"):
            self.store.post_invoice_vouchers([mismatch_entry])

    def test_new_invoice_cannot_overwrite_posted_invoice_by_explicit_id(self):
        first = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100, "摘要": "第一张票"},
                {"科目": "1002 银行存款", "贷方": 100, "摘要": "第一张票"},
            ],
            "invoice": {
                "invoice_code": "A", "invoice_no": "OLD-001",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }
        existing = self.store.post_invoice_vouchers([first])[0]["invoice"]
        attack = {
            "voucher_date": "2026-07-06",
            "lines": [
                {"科目": "5602 管理费用", "借方": 200, "摘要": "冒用ID"},
                {"科目": "1002 银行存款", "贷方": 200, "摘要": "冒用ID"},
            ],
            "invoice": {
                "id": existing["id"], "invoice_code": "B", "invoice_no": "NEW-002",
                "invoice_date": "2026-07-06", "invoice_type": "进项",
                "amount": 200, "tax_amount": 0, "total_amount": 200,
            },
        }
        with self.assertRaisesRegex(ValueError, "发票ID已存在但票据身份不一致"):
            self.store.post_invoice_vouchers([attack])
        invoices = self.store.list_invoices()
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices[0]["invoice_no"], "OLD-001")

    def test_direction_conflict_and_forward_sale_debit_block_filing(self):
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "测试科技有限公司", "credit_code": "COMPANY001",
            "taxpayer_type": "小规模纳税人",
        })
        self.store.save_settings(settings)
        self.store._write_json(self.store.invoices_path, [{
            "id": "bad-sale", "invoice_no": "S-BAD", "invoice_date": "2026-07-05",
            "invoice_type": "进项", "document_type": "正常发票",
            "seller": "测试科技有限公司", "seller_tax_id": "COMPANY001",
            "buyer": "客户", "buyer_tax_id": "CUSTOMER001",
            "amount": 100, "tax_amount": 0, "total_amount": 100,
        }])
        self.store.add_voucher_lines([
            {"科目": "5001 主营业务收入", "借方": 100,
             "摘要": "反向销售", "invoice_no": "S-BAD"},
            {"科目": "1002 银行存款", "贷方": 100,
             "摘要": "反向销售", "invoice_no": "S-BAD"},
        ], voucher_date="2026-07-06")
        codes = {issue["code"] for issue in self.store.validate("2026-07")}
        self.assertIn("INVOICE_DIRECTION_CONFLICT", codes)
        self.assertIn("FORWARD_SALE_REVENUE_DEBIT", codes)
        with self.assertRaisesRegex(ValueError, "关账前检查未通过"):
            self.store.set_period_status("2026-07", "已归档")

    def test_profile_isolation_and_duplicate_invoice_validation(self):
        other = FinanceDataStore(self.root / "governmental", "governmental", "行政事业单位会计")
        self._seed_balanced_ledger()
        self.assertEqual(len(self.store.list_vouchers()), 4)
        self.assertEqual(other.list_vouchers(), [])

        duplicate = {
            "id": "a", "invoice_code": "011001", "invoice_no": "00012345",
            "invoice_date": "2026-07-02", "amount": 10, "tax_amount": 1,
        }
        self.store._write_json(self.store.invoices_path, [duplicate, {**duplicate, "id": "b"}])
        codes = {issue["code"] for issue in self.store.validate("2026-07")}
        self.assertIn("DUPLICATE_INVOICE", codes)

    def test_invoice_number_identity_does_not_false_block_same_batch_code(self):
        base = {
            "invoice_date": "2026-07-02", "amount": 10, "tax_amount": 1,
            "invoice_type": "进项", "document_type": "正常发票",
        }
        rows = [
            {**base, "id": "a", "invoice_code": "SAME-BATCH", "invoice_no": ""},
            {**base, "id": "b", "invoice_code": "SAME-BATCH", "invoice_no": ""},
        ]
        self.store._write_json(self.store.invoices_path, rows)
        codes = {issue["code"] for issue in self.store.validate("2026-07")}
        self.assertNotIn("DUPLICATE_INVOICE", codes)

        rows = [
            {**base, "id": "c", "invoice_code": "011001", "invoice_no": "00012345"},
            {**base, "id": "d", "invoice_code": "", "invoice_no": "00012345"},
        ]
        self.store._write_json(self.store.invoices_path, rows)
        codes = {issue["code"] for issue in self.store.validate("2026-07")}
        self.assertIn("DUPLICATE_INVOICE", codes)

    def test_two_code_only_invoices_are_kept_as_distinct_records(self):
        rows = [
            (
                100.0,
                {"invoice_code": "011001", "invoice_no": "", "invoice_date": "2026-07-05",
                 "amount": 100, "tax_amount": 0, "total_amount": 100},
            ),
            (
                200.0,
                {"invoice_code": "011001", "invoice_no": "", "invoice_date": "2026-07-06",
                 "amount": 200, "tax_amount": 0, "total_amount": 200},
            ),
        ]
        entries = []
        for total, invoice in rows:
            entries.append({
                "voucher_date": invoice["invoice_date"],
                "lines": [
                    {"科目": "5602 管理费用", "借方": total, "摘要": "无号码票据"},
                    {"科目": "1002 银行存款", "贷方": total, "摘要": "无号码票据"},
                ],
                "invoice": invoice,
            })
        self.store.post_invoice_vouchers(entries)
        invoices = self.store.list_invoices()
        self.assertEqual(len(invoices), 2)
        self.assertEqual(len({row["id"] for row in invoices}), 2)
        self.assertEqual({row["total_amount"] for row in invoices}, {100.0, 200.0})

    def test_registered_invoice_can_be_posted_exactly_once(self):
        registered = self.store.upsert_invoice({
            "invoice_no": "PRE-001", "invoice_date": "2026-07-05",
            "invoice_type": "进项", "amount": 100, "tax_amount": 0, "total_amount": 100,
        })
        entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100, "摘要": "首次入账"},
                {"科目": "1002 银行存款", "贷方": 100, "摘要": "首次入账"},
            ],
            "invoice": {
                "invoice_no": "PRE-001", "invoice_date": "2026-07-05",
                "invoice_type": "进项", "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }
        posted = self.store.post_invoice_vouchers([entry])[0]
        self.assertEqual(posted["invoice"]["id"], registered["id"])
        self.assertEqual(len(self.store.list_invoices()), 1)
        with self.assertRaisesRegex(ValueError, "已经入账"):
            self.store.post_invoice_vouchers([entry])

    def test_normal_invoice_rejects_negative_or_mixed_sign_amounts(self):
        with self.assertRaisesRegex(ValueError, "正常发票金额不能为负数"):
            self.store.upsert_invoice({
                "invoice_no": "NEG-001", "invoice_date": "2026-07-05",
                "invoice_type": "销项", "document_type": "正常发票",
                "amount": -100, "tax_amount": -1, "total_amount": -101,
            })
        with self.assertRaisesRegex(ValueError, "正负号必须一致"):
            self.store.upsert_invoice({
                "invoice_no": "MIX-001", "invoice_date": "2026-07-05",
                "invoice_type": "销项", "document_type": "红字发票",
                "amount": 100, "tax_amount": -1, "total_amount": 101,
            })

    def test_cross_month_duplicate_and_same_number_different_codes(self):
        base = {
            "amount": 100, "tax_amount": 0, "total_amount": 100,
            "invoice_type": "销项", "document_type": "正常发票",
        }
        self.store._write_json(self.store.invoices_path, [
            {**base, "id": "a", "invoice_code": "CODE-A", "invoice_no": "00012345",
             "invoice_date": "2026-06-30"},
            {**base, "id": "b", "invoice_code": "CODE-A", "invoice_no": "00012345",
             "invoice_date": "2026-07-01"},
        ])
        self.assertIn("DUPLICATE_INVOICE", {row["code"] for row in self.store.validate("2026-06")})
        self.assertIn("DUPLICATE_INVOICE", {row["code"] for row in self.store.validate("2026-07")})

        self.store._write_json(self.store.invoices_path, [
            {**base, "id": "blue", "invoice_code": "CODE-A", "invoice_no": "00012345",
             "invoice_date": "2026-07-01", "document_type": "红字发票"},
            {**base, "id": "normal", "invoice_code": "CODE-B", "invoice_no": "00012345",
             "invoice_date": "2026-07-02", "document_type": "正常发票"},
        ])
        self.store.add_voucher_lines([
            {"科目": "5001 主营业务收入", "借方": 100, "摘要": "错误借方",
             "invoice_no": "00012345", "invoice_code": "CODE-B"},
            {"科目": "1002 银行存款", "贷方": 100, "摘要": "错误借方",
             "invoice_no": "00012345", "invoice_code": "CODE-B"},
        ], voucher_date="2026-07-03")
        codes = {row["code"] for row in self.store.validate("2026-07")}
        self.assertIn("FORWARD_SALE_REVENUE_DEBIT", codes)

        self.store._write_json(self.store.invoices_path, [
            {**base, "id": "may", "invoice_code": "CODE-A", "invoice_no": "000999",
             "invoice_date": "2026-05-01", "document_type": "正常发票"},
            {**base, "id": "june", "invoice_code": "CODE-A", "invoice_no": "000999",
             "invoice_date": "2026-06-01", "document_type": "正常发票"},
            {**base, "id": "july", "invoice_code": "CODE-B", "invoice_no": "000999",
             "invoice_date": "2026-07-01", "document_type": "正常发票"},
        ])
        self.assertIn(
            "DUPLICATE_INVOICE",
            {row["code"] for row in self.store.validate("2026-05")},
        )
        self.assertNotIn(
            "DUPLICATE_INVOICE",
            {row["code"] for row in self.store.validate("2026-07")},
        )

    def test_configurable_tax_calculation(self):
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "测试科技有限公司", "credit_code": "91110101MA00000001",
            "taxpayer_type": "小规模纳税人",
        })
        settings["tax"].update({
            "vat_rate": 0.01, "surcharge_rate": 0.06,
            "cit_rate": 0.05, "input_vat_deductible": False,
        })
        self.store.save_settings(settings)
        self._seed_balanced_ledger()
        self.store.add_voucher_lines([
            {"科目": "2221 应交税费", "借方": 30, "摘要": "缴纳税费"},
            {"科目": "1002 银行存款", "贷方": 30, "摘要": "缴纳税费"},
        ], voucher_date="2026-07-03")
        summary = self.store.tax_summary("2026-07")
        self.assertEqual(summary["revenue"], 100)
        self.assertEqual(summary["expenses"], 40)
        self.assertEqual(summary["profit"], 60)
        self.assertEqual(summary["vat_payable"], 0)
        self.assertEqual(summary["surcharge"], 0)
        self.assertEqual(summary["cit_payable"], 3)
        self.assertTrue(summary["vat"]["threshold_eligible"])
        self.assertEqual(summary["period"]["key"], "2026-Q3")

    def test_red_unbilled_invoice_price_tax_and_quarterly_vat(self):
        normal = self.store.upsert_invoice({
            "invoice_no": "N001", "invoice_date": "2026-07-02",
            "invoice_type": "销项", "document_type": "正常发票",
            "invoice_form": "普通发票", "price_tax_mode": "含税",
            "total_amount": 202000,
        })
        unbilled = self.store.upsert_invoice({
            "invoice_date": "2026-08-10", "document_type": "未开票收入",
            "price_tax_mode": "含税", "total_amount": 50500,
        })
        red = self.store.upsert_invoice({
            "invoice_no": "R001", "original_invoice_no": "N001",
            "invoice_date": "2026-08-20", "invoice_type": "销项",
            "document_type": "红字发票", "price_tax_mode": "含税",
            "total_amount": 10100,
        })
        special = self.store.upsert_invoice({
            "invoice_no": "S001", "invoice_date": "2026-09-01",
            "invoice_type": "销项", "invoice_form": "增值税专用发票",
            "price_tax_mode": "含税", "total_amount": 10100,
        })
        self.assertEqual(normal["amount"], 200000)
        self.assertEqual(unbilled["invoice_type"], "销项")
        self.assertEqual(unbilled["invoice_form"], "无票")
        self.assertEqual(red["amount"], -10000)
        self.assertEqual(red["tax_amount"], -100)
        self.assertEqual(special["tax_amount"], 100)

        summary = self.store.tax_summary("2026-08")
        self.assertEqual(summary["period"]["months"], ["2026-07", "2026-08", "2026-09"])
        self.assertEqual(summary["vat"]["sales"], 250000)
        self.assertTrue(summary["vat"]["threshold_eligible"])
        self.assertEqual(summary["vat"]["non_exempt_sales"], 10000)
        self.assertEqual(summary["vat_payable"], 100)

    def test_tax_adjustment_iit_stamp_duty_and_tax_accrual(self):
        self._seed_balanced_ledger()
        self.store.upsert_tax_adjustment({
            "period": "2026-07", "direction": "调增", "amount": 40,
            "category": "无票支出", "basis": "人工复核",
        })
        self.store.upsert_tax_adjustment({
            "period": "2026-07", "direction": "已预缴所得税", "amount": 1,
            "category": "以前季度已预缴",
        })
        cit = self.store.cit_prepayment_summary("2026-07")
        self.assertEqual(cit["taxable_income"], 100)
        self.assertEqual(cit["current_tax"], 5)
        self.assertEqual(cit["cit_payable"], 4)

        self.store.upsert_payroll({
            "period": "2026-01", "employee_name": "张三", "gross_salary": 10000,
            "social_personal": 500, "income_tax": 135,
        })
        iit = self.store.individual_income_tax_summary("2026-01")
        self.assertEqual(iit["rows"][0]["current_withholding"], 135)
        self.assertEqual(iit["rows"][0]["difference"], 0)

        self.store.upsert_stamp_duty_item({
            "period": "2026-07", "item": "买卖合同",
            "taxable_amount": 100000, "rate": 0.0003,
        })
        stamp = self.store.stamp_duty_summary("2026-08")
        self.assertEqual(stamp["period"]["key"], "2026-Q3")
        self.assertEqual(stamp["stamp_duty_payable"], 15)

        preview = self.store.tax_accrual_preview("2026-09")
        self.assertFalse(preview["posted"])
        # 所得税费用按累计应确认税额 5 计提；预缴 1 元只影响应付款，
        # 不能冲回已确认的所得税费用。
        self.assertEqual(sum(row.get("debit", 0) for row in preview["lines"]), 5)
        voucher_no = self.store.post_tax_accrual_voucher("2026-09")
        self.assertTrue(voucher_no)
        self.assertTrue(self.store.tax_accrual_preview("2026-09")["posted"])
        self.assertEqual(self.store.tax_summary("2026-07")["cit_payable"], 4)
        self.assertEqual(self.store.unpost_tax_accrual_voucher("2026-09"), voucher_no)

    def test_policy_presets_are_visible_editable_and_validated(self):
        settings = self.store.get_settings()
        tax = settings["tax"]
        self.assertEqual(tax["policy_reference_date"], POLICY_PRESET_REVIEW_DATE)
        self.assertEqual(tax["policy_effective_through"], "2027-12-31")
        self.assertEqual(tax["vat_monthly_exemption_threshold"], 100000)
        self.assertEqual(tax["vat_quarterly_exemption_threshold"], 300000)
        self.assertEqual(tax["cit_taxable_income_limit"], 3000000)
        self.assertEqual(tax["cit_employee_limit"], 300)
        self.assertEqual(tax["cit_asset_limit"], 50000000)
        self.assertEqual(tax["average_employees"], 1)
        self.assertEqual(tax["iit_monthly_deduction"], 5000)
        self.assertEqual(tax["stamp_duty_relief_rate"], 0.5)
        self.assertEqual(tax["default_price_tax_mode"], "含税")

        tax["vat_rate"] = 0.03
        tax["vat_monthly_exemption_threshold"] = 80000
        self.store.save_settings(settings)
        saved = self.store.get_settings()["tax"]
        self.assertEqual(saved["vat_rate"], 0.03)
        self.assertEqual(saved["vat_monthly_exemption_threshold"], 80000)

        saved_settings = self.store.get_settings()
        saved_settings["tax"]["cit_employee_limit"] = -1
        with self.assertRaisesRegex(ValueError, "从业人数上限"):
            self.store.save_settings(saved_settings)
        saved_settings = self.store.get_settings()
        saved_settings["tax"]["stamp_duty_relief_rate"] = 1.1
        with self.assertRaisesRegex(ValueError, "印花税减征系数"):
            self.store.save_settings(saved_settings)

    def test_policy_sources_are_release_managed(self):
        settings = self.store.get_settings()
        settings["policy_sources"] = [
            {"title": "过期来源", "url": "https://example.invalid"}
        ]
        self.store.save_settings(settings)

        loaded = self.store.get_settings()
        self.assertEqual(loaded["policy_sources"], POLICY_SOURCES)
        self.assertIsNot(loaded["policy_sources"], POLICY_SOURCES)
        self.assertIsNot(loaded["policy_sources"][0], POLICY_SOURCES[0])

    def test_backup_validation_and_restore(self):
        settings = self.store.get_settings()
        settings["company"]["name"] = "备份前公司"
        self.store.save_settings(settings)
        backup = self.store.create_backup("单元测试")
        self.assertEqual(self.store.validate_backup(backup)["profile_key"], "enterprise")

        settings["company"]["name"] = "已修改公司"
        self.store.save_settings(settings)
        self.store.restore_backup(backup)
        self.assertEqual(self.store.get_settings()["company"]["name"], "备份前公司")

    def test_sqlite_wal_integrity_startup_backup_rotation_and_json_repair(self):
        self._seed_balanced_ledger()
        integrity = self.store.integrity_check()
        self.assertTrue(integrity["ok"])
        self.assertEqual(integrity["journal_mode"], "wal")

        for _ in range(7):
            self.store.startup_safety_check(keep=5)
        automatic = [
            row for row in self.store.list_backups()
            if row.get("kind") == "auto_startup"
        ]
        self.assertEqual(len(automatic), 5)
        with zipfile.ZipFile(Path(automatic[0]["path"])) as archive:
            self.assertIn("accounting.db", archive.namelist())

        self.store.ledger_path.write_text("{损坏", encoding="utf-8")
        self.assertEqual(len(self.store.list_vouchers()), 4)
        with open(self.store.ledger_path, encoding="utf-8") as handle:
            self.assertEqual(len(json.load(handle)), 4)
        self.assertTrue(self.store.integrity_check()["ok"])

    def test_signed_operation_log_survives_repair_restart_and_backup_validation(self):
        audit_logger = AuditLogger(
            self.store.data_dir / "operation_log.json",
            default_operator="测试员",
        )
        self.assertTrue(
            audit_logger.log(
                "批量复核修改",
                "0001；修改字段：会计科目",
                before={"会计科目": "5602 管理费用"},
                after={"会计科目": "1405 库存商品"},
            )
        )
        self.store.ledger_path.write_text("{损坏", encoding="utf-8")
        repaired = self.store.repair_data()
        self.assertTrue(repaired["ok"])
        self.assertEqual(audit_logger.verify_integrity()["status"], "valid")

        backup = self.store.create_backup("审计日志备份")
        manifest = self.store.validate_backup(backup)
        self.assertIn("operation_log.json", manifest["files"])
        self.store.restore_backup(backup)
        self.assertEqual(audit_logger.verify_integrity()["status"], "valid")
        entries = json.loads(
            (self.store.data_dir / "operation_log.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertGreaterEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "批量复核修改")
        self.assertEqual(entries[-1]["action"], "备份恢复")

    def test_voucher_unpost_keeps_audit_copy_and_excludes_reports(self):
        self._seed_balanced_ledger()
        before = self.store.tax_summary("2026-07")
        self.assertEqual(before["profit"], 60)
        result = self.store.unpost_voucher("202607-0002")
        self.assertEqual(result["status"], "已反过账")
        self.assertEqual(self.store.tax_summary("2026-07")["profit"], 100)
        raw = [
            row for row in self.store.list_vouchers(include_unposted=True)
            if row["voucher_no"] == "202607-0002"
        ]
        self.assertEqual({row["status"] for row in raw}, {"已反过账"})
        self.assertIn(
            "UNPOSTED_VOUCHER",
            {issue["code"] for issue in self.store.validate("2026-07")},
        )
        self.store.replace_voucher_group("202607-0002", [
            {"科目": "5602 管理费用", "借方": 40, "摘要": "重新入账"},
            {"科目": "1002 银行存款", "贷方": 40, "摘要": "重新入账"},
        ], "2026-07-02")
        self.assertEqual(self.store.tax_summary("2026-07"), before)

    def test_opening_date_and_forced_archive_balance_gate(self):
        settings = self.store.get_settings()
        settings["accounting"]["opening_date"] = "2026-07-01"
        self.store.save_settings(settings)
        with self.assertRaises(ValueError):
            self.store.add_voucher_lines([
                {"科目": "1002 银行存款", "借方": 10},
                {"科目": "5001 主营业务收入", "贷方": 10},
            ], voucher_date="2026-06-30")

        self.store._write_json(self.store.ledger_path, [{
            "id": "bad-1", "voucher_no": "202607-0999", "line_no": 1,
            "date": "2026-07-31", "period": "2026-07", "description": "错误凭证",
            "subject": "1002 银行存款", "debit": 100, "credit": 0,
            "status": "已记账", "source": "manual",
        }])
        issues = self.store.voucher_balance_issues("2026-07")
        self.assertEqual(issues[0]["voucher_no"], "202607-0999")
        self.assertEqual(issues[0]["difference"], 100)
        with self.assertRaises(ValueError):
            self.store.set_period_status("2026-07", "已归档")

    def test_archived_period_blocks_financial_mutation(self):
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "测试科技有限公司",
            "credit_code": "91110101MA00000001",
            "taxpayer_type": "小规模纳税人",
        })
        self.store.save_settings(settings)
        self._seed_balanced_ledger()
        close_voucher = self.store.post_profit_close_voucher("2026-07")
        self.store.set_period_status("2026-07", "已归档", "申报资料已归档")
        with self.assertRaises(ValueError):
            self.store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 10},
                {"科目": "1002 银行存款", "贷方": 10},
            ], voucher_date="2026-07-10")
        with self.assertRaises(ValueError):
            self.store.delete_voucher_numbers(["202607-0001"])
        with self.assertRaises(ValueError):
            self.store.upsert_opening_balance({
                "period": "2026-07", "subject": "1002 银行存款",
                "debit_balance": 100,
            })
        with self.assertRaises(ValueError):
            self.store.import_bank_transactions([{
                "date": "2026-07-10", "direction": "支出", "amount": 10,
            }])
        with self.assertRaises(ValueError):
            self.store.upsert_payroll({
                "period": "2026-07", "employee_name": "张三", "gross_salary": 100,
            })
        with self.assertRaises(ValueError):
            self.store.upsert_fixed_asset({
                "asset_name": "测试电脑", "purchase_date": "2026-07-10",
                "original_cost": 3000, "residual_rate": 0.05, "useful_months": 36,
                "depreciation_start_period": "2026-08",
            })

        self.store.reopen_archived_period("2026-07", "重新打开")
        self.assertEqual(
            self.store.unpost_profit_close_voucher("2026-07"),
            close_voucher,
        )
        self.store.delete_voucher_numbers(["202607-0001"])
        self.assertEqual(len(self.store.list_vouchers()), 2)

    def test_opening_balance_totals_and_validation(self):
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "1002 银行存款", "debit_balance": 1000,
        })
        equity = self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "3001 实收资本", "credit_balance": 1000,
        })
        self.assertEqual(self.store.opening_balance_totals("2026-01"), {
            "debit": 1000.0, "credit": 1000.0, "difference": 0.0,
        })
        self.assertNotIn(
            "OPENING_UNBALANCED",
            {issue["code"] for issue in self.store.validate("2026-07")},
        )

        self.store.upsert_opening_balance({
            **equity, "subject": "3001 实收资本", "credit_balance": 900,
        })
        self.assertIn(
            "OPENING_UNBALANCED",
            {issue["code"] for issue in self.store.validate("2026-07")},
        )

    def test_account_balances_roll_forward_current_and_ytd(self):
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "1002 银行存款", "debit_balance": 1000,
        })
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "3001 实收资本", "credit_balance": 1000,
        })
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 500, "摘要": "六月销售收款"},
            {"科目": "5001 主营业务收入", "贷方": 500, "摘要": "六月销售收款"},
        ], voucher_date="2026-06-20")
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 100, "摘要": "七月办公费"},
            {"科目": "1002 银行存款", "贷方": 100, "摘要": "七月办公费"},
        ], voucher_date="2026-07-10")

        rows = self.store.account_balances("2026-07")
        bank = next(row for row in rows if row["subject_code"] == "1002")
        self.assertEqual(bank["year_opening_debit"], 1000)
        self.assertEqual(bank["opening_debit"], 1500)
        self.assertEqual(bank["period_debit"], 0)
        self.assertEqual(bank["period_credit"], 100)
        self.assertEqual(bank["ytd_debit"], 500)
        self.assertEqual(bank["ytd_credit"], 100)
        self.assertEqual(bank["ending_debit"], 1400)

        cash_flow = self.store.cash_flow_summary("2026-07")
        self.assertEqual(cash_flow["month_net_change"], -100)
        self.assertEqual(cash_flow["ytd_net_change"], 400)
        self.assertEqual(cash_flow["period_opening_cash"], 1500)
        self.assertEqual(cash_flow["ending_cash"], 1400)
        self.assertEqual(cash_flow["month_cash_difference"], 0)
        self.assertEqual(cash_flow["ytd_cash_difference"], 0)

    def test_cash_flow_manual_override_and_review_resolution(self):
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 40, "摘要": "综合付款"},
            {"科目": "1601 固定资产", "借方": 60, "摘要": "综合付款"},
            {"科目": "1002 银行存款", "贷方": 100, "摘要": "综合付款"},
        ], voucher_date="2026-07-08")
        self.store.import_bank_transactions([{
            "date": "2026-07-08", "direction": "支出", "amount": 100,
            "summary": "综合付款",
        }])
        self.store.auto_reconcile_bank_transactions("2026-07")
        transaction = self.store.list_bank_transactions("2026-07")[0]

        automatic = self.store.cash_flow_summary("2026-07")
        self.assertEqual(automatic["needs_review_count"], 1)
        self.assertIn(
            "CASH_FLOW_REVIEW",
            {issue["code"] for issue in self.store.validate("2026-07")},
        )

        self.store.set_bank_cash_flow_category(
            transaction["id"], "investing_asset_payment"
        )
        overridden = self.store.cash_flow_summary("2026-07")
        self.assertEqual(overridden["needs_review_count"], 0)
        self.assertEqual(
            overridden["month_entries"][0]["category"],
            "investing_asset_payment",
        )
        self.assertEqual(
            overridden["month_entries"][0]["classification_source"], "手工"
        )
        with self.assertRaises(ValueError):
            self.store.set_bank_cash_flow_category(
                transaction["id"], "operating_sales_receipt"
            )

    def test_cash_flow_excludes_internal_cash_transfer(self):
        self.store.add_voucher_lines([
            {"科目": "1001 库存现金", "借方": 200, "摘要": "银行提现"},
            {"科目": "1002 银行存款", "贷方": 200, "摘要": "银行提现"},
        ], voucher_date="2026-07-05")
        cash_flow = self.store.cash_flow_summary("2026-07")
        self.assertEqual(cash_flow["month_entries"], [])
        self.assertEqual(cash_flow["month_net_change"], 0)
        self.assertEqual(cash_flow["month_cash_difference"], 0)

    def test_month_end_checklist_reports_readiness(self):
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "测试科技有限公司",
            "credit_code": "91110101MA00000001",
            "taxpayer_type": "小规模纳税人",
        })
        self.store.save_settings(settings)
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "1002 银行存款", "debit_balance": 1000,
        })
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "3001 实收资本", "credit_balance": 1000,
        })
        self._seed_balanced_ledger()
        checklist = self.store.month_end_checklist("2026-07")
        self.assertFalse(checklist["ready"])
        self.assertEqual(checklist["blocking_count"], 1)
        close_item = next(
            row for row in checklist["items"] if row["item"] == "损益结转"
        )
        self.assertEqual(close_item["status"], "待处理")

        self.store.post_profit_close_voucher("2026-07")
        checklist = self.store.month_end_checklist("2026-07")
        self.assertTrue(checklist["ready"])
        self.assertEqual(checklist["blocking_count"], 0)
        self.assertEqual(
            {row["item"] for row in checklist["items"]},
            {
                "企业资料", "期初余额", "记账凭证", "银行对账", "工资社保",
                "固定资产折旧", "现金流量分类", "损益结转",
                "税务资格与期间", "税费计提", "试算平衡与报表勾稽",
                "票据方向与收入合理性",
            },
        )

    def test_profit_close_is_reversible_and_keeps_tax_summary(self):
        self._seed_balanced_ledger()
        summary_before = self.store.tax_summary("2026-07")
        preview = self.store.profit_close_preview("2026-07")
        self.assertFalse(preview["posted"])
        self.assertEqual(preview["income_total"], 100)
        self.assertEqual(preview["expense_total"], 40)
        self.assertEqual(preview["net_profit"], 60)
        self.assertEqual(len(preview["lines"]), 3)

        voucher_no = self.store.post_profit_close_voucher("2026-07")
        posted = self.store.profit_close_preview("2026-07")
        self.assertTrue(posted["posted"])
        self.assertEqual(posted["voucher_no"], voucher_no)
        self.assertEqual(posted["net_profit"], 60)
        self.assertEqual(self.store.tax_summary("2026-07"), summary_before)
        balances = {
            row["subject_code"]: row
            for row in self.store.account_balances("2026-07")
        }
        self.assertEqual(balances["5001"]["ending_credit"], 0)
        self.assertEqual(balances["5602"]["ending_debit"], 0)
        self.assertEqual(balances["3103"]["ending_credit"], 60)
        with self.assertRaises(ValueError):
            self.store.post_profit_close_voucher("2026-07")

        self.assertEqual(
            self.store.unpost_profit_close_voucher("2026-07"), voucher_no
        )
        restored = self.store.profit_close_preview("2026-07")
        self.assertFalse(restored["posted"])
        self.assertEqual(restored["net_profit"], 60)

    def test_bank_import_deduplication_and_reconciliation(self):
        self._seed_balanced_ledger()
        transaction = {
            "date": "2026-07-01", "direction": "收入", "amount": 100,
            "summary": "服务收款", "counterparty": "客户甲",
        }
        result = self.store.import_bank_transactions([transaction, transaction])
        self.assertEqual(result, {"imported": 1, "skipped": 1})
        matched = self.store.auto_reconcile_bank_transactions("2026-07")
        self.assertEqual(matched, {"matched": 1, "unmatched": 0})
        record = self.store.list_bank_transactions("2026-07")[0]
        self.assertEqual(record["voucher_no"], "202607-0001")

        self.store.import_bank_transactions([{
            "date": "2026-07-02", "direction": "支出", "amount": 30,
            "summary": "金额不一致",
        }])
        unmatched = next(
            row for row in self.store.list_bank_transactions("2026-07")
            if row["amount"] == 30
        )
        with self.assertRaises(ValueError):
            self.store.set_bank_match(unmatched["id"], "202607-0002")

    def test_payroll_voucher_is_balanced_and_not_duplicated(self):
        payroll = self.store.upsert_payroll({
            "period": "2026-07", "employee_name": "张三", "gross_salary": 10000,
            "social_personal": 800, "housing_personal": 400, "income_tax": 100,
            "social_company": 1600, "housing_company": 800, "pay_date": "2026-07-31",
        })
        self.assertEqual(payroll["net_salary"], 8700)
        voucher_no = self.store.post_payroll_voucher(payroll["id"])
        lines = [
            row for row in self.store.list_vouchers() if row["voucher_no"] == voucher_no
        ]
        self.assertEqual(sum(row["debit"] for row in lines), 12400)
        self.assertEqual(sum(row["credit"] for row in lines), 12400)
        with self.assertRaises(ValueError):
            self.store.post_payroll_voucher(payroll["id"])

    def test_depreciation_final_month_rounding_and_duplicate_prevention(self):
        asset = self.store.upsert_fixed_asset({
            "asset_name": "办公电脑", "category": "电子设备",
            "purchase_date": "2025-12-20", "original_cost": 1000,
            "residual_rate": 0.05, "useful_months": 36,
            "depreciation_start_period": "2026-01",
        })
        final_month = self.store.depreciation_schedule("2028-12")[0]
        self.assertEqual(final_month["monthly_depreciation"], 26.39)
        self.assertEqual(final_month["depreciation_amount"], 26.35)
        self.assertEqual(final_month["accumulated_depreciation"], 950)
        self.assertEqual(final_month["net_book_value"], 50)
        voucher_no = self.store.post_depreciation_voucher("2028-12")
        self.assertTrue(voucher_no)
        self.assertIn("2028-12", next(
            row for row in self.store.list_fixed_assets() if row["id"] == asset["id"]
        )["posted_periods"])
        with self.assertRaises(ValueError):
            self.store.post_depreciation_voucher("2028-12")

    def test_multi_sheet_export_structure_and_formulas(self):
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "测试科技有限公司", "credit_code": "91110101MA00000001",
        })
        self.store.save_settings(settings)
        self._seed_balanced_ledger()
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "1002 银行存款", "debit_balance": 1000,
        })
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "3001 实收资本", "credit_balance": 1000,
        })
        self.store.import_bank_transactions([{
            "date": "2026-07-01", "direction": "收入", "amount": 100,
            "summary": "服务收款",
        }])
        self.store.upsert_payroll({
            "period": "2026-07", "employee_name": "张三", "gross_salary": 1000,
            "social_personal": 80, "income_tax": 20, "social_company": 160,
        })
        self.store.upsert_fixed_asset({
            "asset_name": "办公电脑", "purchase_date": "2026-06-20",
            "original_cost": 3600, "residual_rate": 0, "useful_months": 36,
            "depreciation_start_period": "2026-07",
        })
        target = self.root / "财税申报辅助.xlsx"
        export_finance_workbook(self.store, target, "2026-07")
        self.assertTrue(target.exists())

        workbook = load_workbook(target, data_only=False)
        self.assertEqual(workbook.sheetnames, [
            "月度总览", "使用说明", "科目目录", "期初余额", "记账凭证", "总分类账", "明细分类账",
            "现金银行日记账", "发票台账", "银行对账", "工资社保",
            "固定资产", "折旧明细", "科目余额表", "报表取数底稿",
            "会小企01资产负债表", "会小企02利润表", "会小企03现金流量表", "利润表辅助",
            "资产负债辅助", "税务期间", "纳税调整", "增值税测算", "个税测算",
            "印花税准备", "所得税预缴", "所得税测算", "年度汇算准备", "申报校验", "政策依据",
        ])
        self.assertTrue(str(workbook["科目余额表"]["C6"].value).startswith("=MAX((SUMIFS"))
        self.assertEqual(workbook["月度总览"]["A7"].value, "='利润表辅助'!B6")
        self.assertEqual(
            workbook["月度总览"]["C7"].value,
            "='利润表辅助'!B7+'利润表辅助'!B8",
        )
        self.assertTrue(
            str(workbook["月度总览"]["G7"].value).startswith("=A11+C11+E11+'印花税准备'!")
        )
        self.assertIn("暂不建议申报", workbook["月度总览"]["A4"].value)
        self.assertEqual(workbook["月度总览"]["A3"].value, LEGAL_NOTICE_SUMMARY)
        self.assertEqual(workbook["政策依据"]["A2"].value, LEGAL_NOTICE_SUMMARY)
        instruction_values = {
            cell.value for row in workbook["使用说明"].iter_rows() for cell in row
            if cell.value
        }
        self.assertIn(LEGAL_NOTICE_SUMMARY, instruction_values)
        self.assertTrue(str(workbook["科目余额表"]["E6"].value).startswith("=SUMIFS"))
        self.assertEqual(workbook["科目余额表"]["G6"].value, "=MAX(C6+E6-D6-F6,0)")
        self.assertEqual(workbook["工资社保"]["G6"].value, "=C6-D6-E6-F6")
        self.assertEqual(workbook["固定资产"]["H6"].value, "=ROUND(D6*(1-E6)/F6,2)")
        self.assertEqual(
            workbook["利润表辅助"]["B9"].value,
            "='会小企02利润表'!D34",
        )
        self.assertEqual(workbook["资产负债辅助"]["B11"].value, "=B6-B7-B10")
        self.assertEqual(workbook["所得税测算"]["B11"].value, "='所得税预缴'!B14")
        self.assertEqual(workbook["科目目录"].max_row, 71)
        self.assertEqual(workbook["税务期间"]["A6"].value, "增值税期间")
        self.assertEqual(workbook["所得税预缴"]["B14"].value, "=MAX(B12-B13,0)")
        self.assertEqual(workbook["年度汇算准备"]["B14"].value, "=B12-B13")
        self.assertTrue(
            str(workbook["会小企01资产负债表"]["C5"].value).startswith(
                "='报表取数底稿'!"
            )
        )
        self.assertTrue(
            str(workbook["会小企02利润表"]["C36"].value).startswith(
                "='报表取数底稿'!"
            )
        )
        self.assertTrue(
            str(workbook["会小企03现金流量表"]["C26"].value).startswith(
                "='报表取数底稿'!"
            )
        )
        self.assertEqual(workbook["银行对账"]["K5"].value, "现金流项目")
        self.assertEqual(workbook["银行对账"]["L5"].value, "分类来源")
        self.assertTrue(
            str(workbook["总分类账"]["C6"].value).startswith(
                "='科目余额表'!"
            )
        )
        self.assertTrue(
            str(workbook["明细分类账"]["M6"].value).startswith("=SUMIFS")
        )
        self.assertEqual(workbook["明细分类账"]["J6"].value, "=ABS(M6)")
        self.assertTrue(workbook["明细分类账"].column_dimensions["M"].hidden)
        self.assertEqual(workbook["现金银行日记账"]["J5"].value, "现金流项目")
        self.assertEqual(workbook["现金银行日记账"]["I6"].value, "=ABS(M6)")

        profit_labels = {
            cell.value for cell in workbook["会小企02利润表"]["A"] if cell.value
        }
        self.assertIn("营业税", profit_labels)
        self.assertIn(
            "教育费附加、矿产资源补偿费、排污费",
            profit_labels,
        )
        self.assertNotIn("研发费用", profit_labels)
        self.assertNotIn("企业利润表", workbook.sheetnames)

    def test_governmental_export_does_not_include_enterprise_statements(self):
        governmental = FinanceDataStore(
            self.root / "governmental", "governmental", "行政事业单位会计"
        )
        target = self.root / "事业单位财税辅助.xlsx"
        export_finance_workbook(governmental, target, "2026-07")
        workbook = load_workbook(target, data_only=False)
        self.assertNotIn("报表取数底稿", workbook.sheetnames)
        self.assertNotIn("会小企01资产负债表", workbook.sheetnames)
        self.assertNotIn("企业资产负债表", workbook.sheetnames)
        self.assertEqual(workbook["银行对账"].max_column, 11)

    def test_export_rolls_prior_activity_into_report_period_opening(self):
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "1002 银行存款", "debit_balance": 1000,
        })
        self.store.upsert_opening_balance({
            "period": "2026-01", "subject": "3001 实收资本", "credit_balance": 1000,
        })
        self.store.add_voucher_lines([
            {"科目": "1002 银行存款", "借方": 500, "摘要": "六月收款"},
            {"科目": "5001 主营业务收入", "贷方": 500, "摘要": "六月收款"},
        ], voucher_date="2026-06-20")
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 100, "摘要": "七月费用"},
            {"科目": "1002 银行存款", "贷方": 100, "摘要": "七月费用"},
        ], voucher_date="2026-07-10")

        target = self.root / "七月滚动余额.xlsx"
        export_finance_workbook(self.store, target, "2026-07")
        workbook = load_workbook(target, data_only=False)
        journal_periods = {
            workbook["记账凭证"].cell(row, 2).value for row in range(6, 10)
        }
        self.assertEqual(journal_periods, {"2026-06", "2026-07"})
        bank_row = next(
            row for row in range(6, 10)
            if workbook["科目余额表"].cell(row, 1).value == "1002"
        )
        opening_formula = workbook["科目余额表"].cell(bank_row, 3).value
        current_formula = workbook["科目余额表"].cell(bank_row, 5).value
        self.assertIn('"<2026-07"', opening_formula)
        self.assertIn('"2026-07"', current_formula)

    def test_invoice_voucher_checks_net_revenue_tax_and_purchase_direction(self):
        good_sale = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "1002 银行存款", "借方": 101},
                {"科目": "5001 主营业务收入", "贷方": 100},
                {"科目": "2221 应交税费-应交增值税", "贷方": 1},
            ],
            "invoice": {
                "invoice_code": "A", "invoice_no": "SALE-GOOD",
                "invoice_date": "2026-07-05", "invoice_type": "销项",
                "document_type": "正常发票",
                "amount": 100, "tax_amount": 1, "total_amount": 101,
            },
        }
        self.store.post_invoice_vouchers([good_sale])

        swapped_tax = {
            **good_sale,
            "lines": [
                {"科目": "1002 银行存款", "借方": 101},
                {"科目": "5001 主营业务收入", "贷方": 1},
                {"科目": "2221 应交税费-应交增值税", "贷方": 100},
            ],
            "invoice": {**good_sale["invoice"], "invoice_no": "SALE-SWAP"},
        }
        with self.assertRaisesRegex(ValueError, "收入净额"):
            self.store.post_invoice_vouchers([swapped_tax])

        missing_tax = {
            **good_sale,
            "lines": [
                {"科目": "1002 银行存款", "借方": 101},
                {"科目": "5001 主营业务收入", "贷方": 101},
            ],
            "invoice": {**good_sale["invoice"], "invoice_no": "SALE-NOTAX"},
        }
        with self.assertRaisesRegex(ValueError, "收入净额"):
            self.store.post_invoice_vouchers([missing_tax])

        red_purchase_wrong = {
            **good_sale,
            "lines": [
                {"科目": "5602 管理费用", "借方": 101},
                {"科目": "1002 银行存款", "贷方": 101},
            ],
            "invoice": {
                "invoice_code": "A", "invoice_no": "PUR-RED",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "document_type": "红字发票", "original_invoice_no": "PUR-BLUE",
                "amount": 100, "tax_amount": 1, "total_amount": 101,
            },
        }
        with self.assertRaisesRegex(ValueError, "成本费用净额"):
            self.store.post_invoice_vouchers([red_purchase_wrong])

        red_sale_good = {
            **good_sale,
            "lines": [
                {"科目": "1002 银行存款", "贷方": 101},
                {"科目": "5001 主营业务收入", "借方": 100},
                {"科目": "2221 应交税费-应交增值税", "借方": 1},
            ],
            "invoice": {
                **good_sale["invoice"], "invoice_no": "SALE-RED",
                "document_type": "红字发票", "original_invoice_no": "SALE-BLUE",
            },
        }
        self.assertEqual(
            self.store.post_invoice_vouchers([red_sale_good])[0]["invoice"]["total_amount"],
            -101,
        )

    def test_same_batch_id_conflict_and_direct_upsert_posted_are_rejected(self):
        def entry(invoice_no, amount):
            return {
                "voucher_date": "2026-07-05",
                "lines": [
                    {"科目": "5602 管理费用", "借方": amount},
                    {"科目": "1002 银行存款", "贷方": amount},
                ],
                "invoice": {
                    "id": "SHARED-ID", "invoice_code": "C",
                    "invoice_no": invoice_no, "invoice_date": "2026-07-05",
                    "invoice_type": "进项", "amount": amount,
                    "tax_amount": 0, "total_amount": amount,
                },
            }
        with self.assertRaisesRegex(ValueError, "票据身份不一致|禁止合并"):
            self.store.post_invoice_vouchers([
                entry("BATCH-A", 100), entry("BATCH-B", 200),
            ])
        self.assertEqual(self.store.list_invoices(), [])
        self.assertEqual(self.store.list_vouchers(), [])

        posted = self.store.post_invoice_vouchers([{
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100},
                {"科目": "1002 银行存款", "贷方": 100},
            ],
            "invoice": {
                "invoice_code": "C", "invoice_no": "POSTED-1",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }])[0]["invoice"]
        with self.assertRaisesRegex(ValueError, "已经入账，不能通过登记接口"):
            self.store.upsert_invoice({
                "id": posted["id"], "invoice_code": "C",
                "invoice_no": "REPLACED", "invoice_date": "2026-07-06",
                "invoice_type": "进项", "amount": 100,
                "tax_amount": 0, "total_amount": 100,
            })
        self.assertEqual(self.store.list_invoices()[0]["invoice_no"], "POSTED-1")

    def test_period_override_duplicate_voucher_no_and_standard_revenue_codes(self):
        with self.assertRaisesRegex(ValueError, "凭证行日期必须与凭证日期一致"):
            self.store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 100,
                 "date": "2026-07-15", "period": "2026-07"},
                {"科目": "1002 银行存款", "贷方": 100},
            ], voucher_date="2026-08-01")
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 100},
            {"科目": "1002 银行存款", "贷方": 100},
        ], voucher_no="DUP-1", voucher_date="2026-07-10")
        with self.assertRaisesRegex(ValueError, "已存在，不能重复使用"):
            self.store.add_voucher_lines([
                {"科目": "5602 管理费用", "借方": 30},
                {"科目": "1002 银行存款", "贷方": 30},
            ], voucher_no="DUP-1", voucher_date="2026-07-11")

        enterprise = FinanceDataStore(
            self.root / "enterprise_standard", "enterprise", "企业会计",
            "企业会计准则",
        )
        try:
            entry = {
                "voucher_date": "2026-07-05",
                "lines": [
                    {"科目": "1002 银行存款", "借方": 100},
                    {"科目": "6001 主营业务收入", "贷方": 100},
                ],
                "invoice": {
                    "invoice_code": "E", "invoice_no": "ENT-1",
                    "invoice_date": "2026-07-05", "invoice_type": "销项",
                    "amount": 100, "tax_amount": 0, "total_amount": 100,
                },
            }
            self.assertEqual(enterprise.post_invoice_vouchers([entry])[0]["invoice"]["invoice_no"], "ENT-1")
            wrong = {
                **entry,
                "lines": [
                    {"科目": "1002 银行存款", "借方": 100},
                    {"科目": "5001 生产成本", "贷方": 100},
                ],
                "invoice": {**entry["invoice"], "invoice_no": "ENT-BAD"},
            }
            with self.assertRaisesRegex(ValueError, "正常销项发票必须确认收入"):
                enterprise.post_invoice_vouchers([wrong])
        finally:
            enterprise.close()

    def test_no_number_request_is_idempotent_and_change_is_rejected(self):
        entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100, "摘要": "无号码费用"},
                {"科目": "1002 银行存款", "贷方": 100, "摘要": "无号码费用"},
            ],
            "invoice": {
                "invoice_code": "ONLY-CODE", "invoice_no": "",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
                "posting_request_id": "REQ-STABLE-1",
            },
        }
        first = self.store.post_invoice_vouchers([entry])[0]
        second = self.store.post_invoice_vouchers([entry])[0]
        self.assertTrue(second.get("idempotent_replay"))
        self.assertEqual(first["voucher_no"], second["voucher_no"])
        self.assertEqual(len(self.store.list_vouchers()), 2)
        self.assertEqual(len(self.store.list_invoices()), 1)
        changed = {
            **entry,
            "lines": [
                {"科目": "5602 管理费用", "借方": 101, "摘要": "无号码费用"},
                {"科目": "1002 银行存款", "贷方": 101, "摘要": "无号码费用"},
            ],
            "invoice": {**entry["invoice"], "amount": 101, "total_amount": 101},
        }
        with self.assertRaisesRegex(ValueError, "内容不一致"):
            self.store.post_invoice_vouchers([changed])

    def test_stale_close_and_unposted_repost_and_listener_failure(self):
        self._seed_balanced_ledger()
        close_no = self.store.post_profit_close_voucher("2026-07")
        self.store.add_voucher_lines([
            {"科目": "1122 应收账款", "借方": 20},
            {"科目": "5001 主营业务收入", "贷方": 20},
        ], voucher_date="2026-07-20")
        preview = self.store.profit_close_preview("2026-07")
        self.assertTrue(preview["posted"])
        self.assertFalse(preview["complete"])
        self.assertTrue(preview["stale"])
        checklist = self.store.month_end_checklist("2026-07")
        close_item = next(x for x in checklist["items"] if x["item"] == "损益结转")
        self.assertTrue(close_item["blocking"])
        self.assertEqual(self.store.unpost_profit_close_voucher("2026-07"), close_no)

        entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100, "摘要": "反过账重入"},
                {"科目": "1002 银行存款", "贷方": 100, "摘要": "反过账重入"},
            ],
            "invoice": {
                "invoice_code": "R", "invoice_no": "REPOST-1",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }
        first = self.store.post_invoice_vouchers([entry])[0]
        self.store.unpost_voucher(first["voucher_no"])
        self.store.post_invoice_vouchers([entry])
        codes = {row["code"] for row in self.store.validate("2026-07")}
        self.assertNotIn("UNPOSTED_VOUCHER", codes)

        def broken_listener(_names):
            raise RuntimeError("projection unavailable")
        self.store.set_document_listener(broken_listener)
        third = self.store.post_invoice_vouchers([{
            **entry,
            "invoice": {
                **entry["invoice"], "invoice_no": "LISTENER-1",
                "amount": 30, "total_amount": 30,
            },
            "lines": [
                {"科目": "5602 管理费用", "借方": 30, "摘要": "监听异常"},
                {"科目": "1002 银行存款", "贷方": 30, "摘要": "监听异常"},
            ],
        }])
        self.assertEqual(third[0]["invoice"]["invoice_no"], "LISTENER-1")
        self.assertIn("projection unavailable", self.store.last_sync_error)

    def test_unposted_number_is_not_reused_and_manual_metadata_stays_strict(self):
        first = self.store.post_invoice_vouchers([{
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 10, "摘要": "编号测试"},
                {"科目": "1002 银行存款", "贷方": 10, "摘要": "编号测试"},
            ],
            "invoice": {
                "invoice_code": "N", "invoice_no": "NUMBER-1",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 10, "tax_amount": 0, "total_amount": 10,
            },
        }])[0]
        self.store.unpost_voucher(first["voucher_no"])
        following = self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 20},
            {"科目": "1002 银行存款", "贷方": 20},
        ], voucher_date="2026-07-05")
        self.assertNotEqual(following[0]["voucher_no"], first["voucher_no"])
        with self.assertRaisesRegex(ValueError, "编码与科目名称不一致"):
            self.store.add_voucher_lines([
                {"科目": "5602 管理费用", "subject_code": "1002", "借方": 20},
                {"科目": "1002 银行存款", "贷方": 20},
            ], voucher_date="2026-07-06")

    def test_small_enterprise_forces_input_not_deductible_and_excludes_land_vat(self):
        incoming = self.store.upsert_invoice({
            "invoice_code": "V", "invoice_no": "NO-DEDUCT",
            "invoice_date": "2026-07-05", "invoice_type": "进项",
            "amount": 100, "tax_amount": 1, "total_amount": 101,
            "deductible": True,
        })
        self.assertFalse(incoming["deductible"])
        with self.assertRaisesRegex(ValueError, "成本费用净额"):
            self.store.post_invoice_vouchers([{
                "voucher_date": "2026-07-05",
                "lines": [
                    {"科目": "5602 管理费用", "借方": 100,
                     "invoice_code": "V", "invoice_no": "NO-DEDUCT"},
                    {"科目": "2221 应交税费-应交增值税", "借方": 1,
                     "invoice_code": "V", "invoice_no": "NO-DEDUCT"},
                    {"科目": "1002 银行存款", "贷方": 101,
                     "invoice_code": "V", "invoice_no": "NO-DEDUCT"},
                ],
                "invoice": {
                    "invoice_code": "V", "invoice_no": "NO-DEDUCT",
                    "invoice_date": "2026-07-05", "invoice_type": "进项",
                    "amount": 100, "tax_amount": 1, "total_amount": 101,
                    "deductible": True,
                },
            }])
        with self.assertRaisesRegex(ValueError, "增值税净额"):
            self.store.post_invoice_vouchers([{
                "voucher_date": "2026-07-06",
                "lines": [
                    {"科目": "1002 银行存款", "借方": 101},
                    {"科目": "5001 主营业务收入", "贷方": 100},
                    {"科目": "2221 应交税费-土地增值税", "贷方": 1},
                ],
                "invoice": {
                    "invoice_code": "L", "invoice_no": "LAND-VAT",
                    "invoice_date": "2026-07-06", "invoice_type": "销项",
                    "amount": 100, "tax_amount": 1, "total_amount": 101,
                },
            }])

    def test_full_voucher_replace_saves_normalized_period_and_rejects_ambiguous_multi_invoice(self):
        self.store.replace_vouchers([
            {
                "id": "r1", "voucher_no": "202607-9001", "line_no": 1,
                "date": "2026-07-10", "description": "规范期间",
                "subject": "5602 管理费用", "debit": 30, "credit": 0,
                "status": "已记账", "source": "manual",
            },
            {
                "id": "r2", "voucher_no": "202607-9001", "line_no": 2,
                "date": "2026-07-10", "description": "规范期间",
                "subject": "1002 银行存款", "debit": 0, "credit": 30,
                "status": "已记账", "source": "manual",
            },
        ])
        saved = [
            row for row in self.store.list_vouchers()
            if row.get("voucher_no") == "202607-9001"
        ]
        self.assertEqual({row["period"] for row in saved}, {"2026-07"})

        for number, code in (("MULTI-1", "MC1"), ("MULTI-2", "MC2")):
            self.store.post_invoice_vouchers([{
                "voucher_date": "2026-07-11",
                "voucher_no": f"202607-{number[-1]}",
                "lines": [
                    {"科目": "5602 管理费用", "借方": 10},
                    {"科目": "1002 银行存款", "贷方": 10},
                ],
                "invoice": {
                    "invoice_code": code, "invoice_no": number,
                    "invoice_date": "2026-07-11", "invoice_type": "进项",
                    "amount": 10, "tax_amount": 0, "total_amount": 10,
                },
            }])
        for code, number in (("MR1", "REGISTERED-1"), ("MR2", "REGISTERED-2")):
            self.store.upsert_invoice({
                "invoice_code": code, "invoice_no": number,
                "invoice_date": "2026-07-12", "invoice_type": "进项",
                "amount": 5, "tax_amount": 0, "total_amount": 5,
            })
        existing = self.store.list_vouchers()
        combined_rows = existing + [
            {
                "id": "multi-a", "voucher_no": "202607-9999", "line_no": 1,
                "date": "2026-07-12", "description": "多票合并",
                "subject": "5602 管理费用", "debit": 5, "credit": 0,
                "status": "已记账", "source": "manual",
                "invoice_code": "MR1", "invoice_no": "REGISTERED-1",
            },
            {
                "id": "multi-b", "voucher_no": "202607-9999", "line_no": 2,
                "date": "2026-07-12", "description": "多票合并",
                "subject": "5602 管理费用", "debit": 5, "credit": 0,
                "status": "已记账", "source": "manual",
                "invoice_code": "MR2", "invoice_no": "REGISTERED-2",
            },
            {
                "id": "multi-c", "voucher_no": "202607-9999", "line_no": 3,
                "date": "2026-07-12", "description": "多票合并",
                "subject": "1002 银行存款", "debit": 0, "credit": 10,
                "status": "已记账", "source": "manual",
            },
        ]
        with self.assertRaisesRegex(ValueError, "多张发票"):
            self.store.replace_vouchers(combined_rows)

    def test_backup_restore_uses_sqlite_and_multi_instance_keeps_both_posts(self):
        self.store.add_voucher_lines([
            {"科目": "5602 管理费用", "借方": 10},
            {"科目": "1002 银行存款", "贷方": 10},
        ], voucher_date="2026-07-01")
        backup = self.store.create_backup("stale-mirror")
        with zipfile.ZipFile(backup) as archive:
            contents = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(contents["manifest.json"].decode("utf-8"))
        stale_settings = json.loads(contents["settings.json"].decode("utf-8"))
        stale_settings.setdefault("company", {})["name"] = "STALE-MIRROR-ONLY"
        contents["settings.json"] = json.dumps(
            stale_settings, ensure_ascii=False
        ).encode("utf-8")
        manifest["files"]["settings.json"] = hashlib.sha256(
            contents["settings.json"]
        ).hexdigest()
        contents["manifest.json"] = json.dumps(
            manifest, ensure_ascii=False, indent=2
        ).encode("utf-8")
        stale_zip = self.root / "stale-mirror.zip"
        with zipfile.ZipFile(stale_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in contents.items():
                archive.writestr(name, data)
        self.store.restore_backup(stale_zip)
        self.assertNotEqual(
            self.store.get_settings()["company"].get("name"),
            "STALE-MIRROR-ONLY",
        )

        other = FinanceDataStore(
            self.store.data_dir, "enterprise", "小企业会计", "小企业会计准则",
        )
        try:
            barrier = threading.Barrier(2)
            errors = []
            def post(store, no):
                try:
                    barrier.wait(timeout=5)
                    store.post_invoice_vouchers([{
                        "voucher_date": "2026-07-08",
                        "lines": [
                            {"科目": "5602 管理费用", "借方": 50},
                            {"科目": "1002 银行存款", "贷方": 50},
                        ],
                        "invoice": {
                            "invoice_code": "M", "invoice_no": no,
                            "invoice_date": "2026-07-08", "invoice_type": "进项",
                            "amount": 50, "tax_amount": 0, "total_amount": 50,
                        },
                    }])
                except Exception as exc:
                    errors.append(exc)
            threads = [
                threading.Thread(target=post, args=(self.store, "MULTI-A")),
                threading.Thread(target=post, args=(other, "MULTI-B")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(errors, [])
            numbers = {row.get("invoice_no") for row in self.store.list_invoices()}
            self.assertTrue({"MULTI-A", "MULTI-B"} <= numbers)
        finally:
            other.close()

    def test_multi_instance_side_document_appends_do_not_overwrite_each_other(self):
        other = FinanceDataStore(
            self.store.data_dir, "enterprise", "小企业会计", "小企业会计准则",
        )
        try:
            barrier = threading.Barrier(2)
            errors = []

            def add(store, marker):
                try:
                    barrier.wait(timeout=5)
                    store.add_draft({
                        "id": marker, "type": "batch",
                        "description": f"并发草稿-{marker}",
                    })
                except Exception as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=add, args=(self.store, "DRAFT-A")),
                threading.Thread(target=add, args=(other, "DRAFT-B")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(errors, [])
            ids = {row.get("id") for row in self.store.list_drafts()}
            self.assertTrue({"DRAFT-A", "DRAFT-B"} <= ids)
        finally:
            other.close()

    def test_posted_invoice_delete_and_partial_voucher_mutations_are_rejected(self):
        entry = {
            "voucher_date": "2026-07-05",
            "lines": [
                {"科目": "5602 管理费用", "借方": 100},
                {"科目": "1002 银行存款", "贷方": 100},
            ],
            "invoice": {
                "invoice_code": "D", "invoice_no": "POSTED-DELETE",
                "invoice_date": "2026-07-05", "invoice_type": "进项",
                "amount": 100, "tax_amount": 0, "total_amount": 100,
            },
        }
        posted = self.store.post_invoice_vouchers([entry])[0]
        with self.assertRaisesRegex(ValueError, "不能直接删除"):
            self.store.delete_invoice(posted["invoice"]["id"])
        self.assertEqual(len(self.store.list_invoices()), 1)

        rows = self.store.list_vouchers(include_unposted=True)
        with self.assertRaisesRegex(ValueError, "辅助信息"):
            self.store.update_voucher(rows[0]["id"], {"debit": 200})
        with self.assertRaisesRegex(ValueError, "半张凭证"):
            self.store.delete_vouchers([rows[0]["id"]])
        with self.assertRaisesRegex(ValueError, "不能直接删除"):
            self.store.delete_voucher_numbers([rows[0]["voucher_no"]])

        # Replace with a same-total but reversed revenue/tax split.
        sale = {
            "voucher_date": "2026-07-06",
            "lines": [
                {"科目": "1002 银行存款", "借方": 101},
                {"科目": "5001 主营业务收入", "贷方": 100},
                {"科目": "2221 应交税费-应交增值税", "贷方": 1},
            ],
            "invoice": {
                "invoice_code": "D", "invoice_no": "SALE-REPLACE",
                "invoice_date": "2026-07-06", "invoice_type": "销项",
                "amount": 100, "tax_amount": 1, "total_amount": 101,
            },
        }
        sale_posted = self.store.post_invoice_vouchers([sale])[0]
        with self.assertRaisesRegex(ValueError, "收入净额"):
            self.store.replace_voucher_group(sale_posted["voucher_no"], [
                {"科目": "1002 银行存款", "借方": 101,
                 "invoice_code": "D", "invoice_no": "SALE-REPLACE"},
                {"科目": "5001 主营业务收入", "贷方": 1,
                 "invoice_code": "D", "invoice_no": "SALE-REPLACE"},
                {"科目": "2221 应交税费-应交增值税", "贷方": 100,
                 "invoice_code": "D", "invoice_no": "SALE-REPLACE"},
            ], voucher_date="2026-07-06")

    def test_settings_reject_non_finite_tax_values(self):
        for key, bad in (
            ("average_assets", float("nan")),
            ("stamp_duty_relief_rate", float("inf")),
            ("vat_rate", float("nan")),
        ):
            settings = self.store.get_settings()
            settings["tax"][key] = bad
            with self.assertRaises(ValueError, msg=key):
                self.store.save_settings(settings)

    def test_depreciation_final_period_absorbs_one_cent_rounding(self):
        self.store.upsert_fixed_asset({
            "asset_name": "测试设备", "purchase_date": "2025-12-20",
            "original_cost": 100, "residual_rate": 0, "useful_months": 3,
            "depreciation_start_period": "2026-01",
        })
        first = self.store.depreciation_schedule("2026-01")[0]
        second = self.store.depreciation_schedule("2026-02")[0]
        final = self.store.depreciation_schedule("2026-03")[0]
        self.assertEqual(first["depreciation_amount"], 33.33)
        self.assertEqual(second["depreciation_amount"], 33.33)
        self.assertEqual(final["depreciation_amount"], 33.34)
        self.assertEqual(final["accumulated_depreciation"], 100.0)
        self.assertEqual(final["net_book_value"], 0.0)

    def test_invoice_registration_requires_valid_date(self):
        for bad in ("", "2026-02-30", "not-a-date"):
            with self.assertRaisesRegex(ValueError, "开票日期"):
                self.store.upsert_invoice({
                    "invoice_no": "NO-DATE-" + str(len(bad)),
                    "invoice_date": bad,
                    "invoice_type": "进项",
                    "total_amount": 10,
                })

    def test_cit_prepayment_period_uses_cit_frequency_not_vat(self):
        settings = self.store.get_settings()
        settings["tax"]["vat_filing_frequency"] = "按月"
        settings["tax"]["cit_filing_frequency"] = "按季"
        self.store.save_settings(settings)
        summary = self.store.tax_summary("2026-07")
        cit = self.store.cit_prepayment_summary("2026-07")
        self.assertEqual(summary["period"]["frequency"], "按月")
        self.assertEqual(summary["cit"]["period"]["frequency"], "按季")
        self.assertEqual(cit["period"]["frequency"], "按季")
        self.assertEqual(cit["period"]["end_month"], "2026-09")

    def test_platform_net_settlement_classifies_cash_receipt_without_review(self):
        self.store.add_voucher_lines([
            {"科目": "1012 其他货币资金", "借方": 5400, "摘要": "平台净额结算"},
            {"科目": "5601 销售费用", "借方": 300, "摘要": "平台净额结算"},
            {"科目": "5601 销售费用", "借方": 100, "摘要": "平台净额结算"},
            {"科目": "2203 预收账款", "借方": 200, "摘要": "平台净额结算"},
            {"科目": "5001 主营业务收入", "贷方": 5940, "摘要": "平台净额结算"},
            {"科目": "2221 应交税费", "贷方": 60, "摘要": "平台净额结算"},
        ], voucher_date="2026-07-24")
        # Cash-flow entries collapse to cash lines and expose review status.
        self.assertEqual(self.store.cash_flow_summary("2026-07")["needs_review_count"], 0)
        summary = self.store.cash_flow_summary("2026-07")
        self.assertGreater(
            summary["month"]["operating_sales_receipt"], 0
        )


if __name__ == "__main__":
    unittest.main()
