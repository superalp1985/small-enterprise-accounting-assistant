#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import gc
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from finance_store import FinanceDataStore
from management_dialogs import SettingsDialog
from modules.preview_dialog import InvoicePreviewDialog
from modules.vocabulary_module import load_vocab


REPO = Path(__file__).resolve().parents[1]


class GuiFeedbackRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="feedback-gui-test-")
        self.store = FinanceDataStore(
            Path(self.temp.name) / "small_enterprise",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        settings = self.store.get_settings()
        settings["company"].update({
            "name": "星辰茶业有限公司", "credit_code": "91110101MA00000001",
            "taxpayer_type": "小规模纳税人", "industry": "电商与网络零售",
        })
        self.store.save_settings(settings)
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.store.close()
        self.temp.cleanup()

    def test_settings_fixed_fields_survive_gc(self):
        dialog = SettingsDialog(self.root, self.store, first_run=False)
        self.root.update_idletasks()
        gc.collect()
        self.root.update_idletasks()
        try:
            expected = {
                "company.taxpayer_type": "小规模纳税人（固定）",
                "company.currency": "人民币（固定）",
                "accounting.standard": "小企业会计准则（固定）",
                "accounting.fiscal_year_start": "01-01（固定）",
                "accounting.auto_backup": "是（固定）",
                "tax.small_low_profit": "是（固定）",
            }
            for key, value in expected.items():
                self.assertEqual(dialog.vars[key].get(), value)
                self.assertTrue(dialog.widgets[key].get())
        finally:
            dialog.window.destroy()

    def test_preview_dialog_shows_and_confirms_full_entry(self):
        vocab = load_vocab(
            REPO / "vocab_library_small_enterprise.json",
            REPO / "account_catalog_small_enterprise.json",
        )
        dialog = InvoicePreviewDialog(
            self.root,
            {
                "file_name": "sale.pdf", "invoice_no": "INV-001",
                "invoice_date": "2026-07-29", "amount": 101.0,
                "total_amount": 101.0, "tax_amount": 1.0,
                "seller": "客户", "buyer": "星辰茶业有限公司",
                "description": "茶叶销售", "matched_subject": "5001 主营业务收入",
                "counter_subject": "1012 其他货币资金",
                "invoice_type": "销项", "direction": "贷方",
                "confidence": 1.0,
                "confidence_label": "Excel字段解析置信度（不代表科目准确率）",
                "subject_options": [
                    "5001 主营业务收入", "1012 其他货币资金",
                    "5602 管理费用-办公费",
                ],
                "law": "",
            },
            vocab,
        )
        self.root.update_idletasks()
        preview = dialog.entry_preview_var.get()
        self.assertIn("销项 / 贷方", preview)
        self.assertIn("借：1012 其他货币资金", preview)
        self.assertIn("贷：5001 主营业务收入", preview)
        self.assertIn("贷：2221 应交税费-应交增值税", preview)
        dialog._confirm()
        self.assertEqual(dialog.confirmed_data["subject"], "5001 主营业务收入")
        self.assertEqual(dialog.confirmed_data["counter_subject"], "1012 其他货币资金")
        self.assertEqual(dialog.confirmed_data["invoice_type"], "销项")
        self.assertEqual(dialog.confirmed_data["direction"], "贷方")

    def test_red_invoice_preview_shows_reversed_entry(self):
        vocab = load_vocab(
            REPO / "vocab_library_small_enterprise.json",
            REPO / "account_catalog_small_enterprise.json",
        )
        dialog = InvoicePreviewDialog(
            self.root,
            {
                "file_name": "red-sale.pdf", "invoice_no": "RED-001",
                "invoice_date": "2026-07-29", "document_type": "红字发票",
                "amount": 101.0, "total_amount": 101.0, "tax_amount": 1.0,
                "seller": "星辰茶业有限公司", "buyer": "客户",
                "description": "红字冲回茶叶销售",
                "matched_subject": "5001 主营业务收入",
                "counter_subject": "1012 其他货币资金",
                "invoice_type": "销项", "direction": "贷方",
                "confidence": 1.0,
                "subject_options": [
                    "5001 主营业务收入", "1012 其他货币资金",
                ],
                "law": "",
            },
            vocab,
        )
        self.root.update_idletasks()
        preview = dialog.entry_preview_var.get()
        self.assertIn("红字自动反向", preview)
        self.assertIn("借：5001 主营业务收入", preview)
        self.assertIn("借：2221 应交税费-应交增值税", preview)
        self.assertIn("贷：1012 其他货币资金", preview)
        dialog.dlg.destroy()


if __name__ == "__main__":
    unittest.main()
