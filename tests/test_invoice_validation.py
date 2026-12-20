#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import unittest

from invoice_validation import (
    find_invoice_mismatches,
    validate_entry_pair,
    validate_posting_item,
)


class InvoiceValidationTests(unittest.TestCase):
    def test_normal_sale_must_be_credit_and_purchase_must_be_debit(self):
        self.assertEqual(
            validate_entry_pair("5001 主营业务收入", "1122 应收账款", "销项", "贷方"),
            [],
        )
        errors = validate_entry_pair("5001 主营业务收入", "1002 银行存款", "销项", "借方")
        self.assertTrue(any("销项票必须使用贷方" in item for item in errors))
        errors = validate_entry_pair("5602 管理费用", "1002 银行存款", "进项", "贷方")
        self.assertTrue(any("进项票必须使用借方" in item for item in errors))

    def test_purchase_cannot_be_mapped_to_revenue_subject(self):
        errors = validate_entry_pair("5001 主营业务收入", "1002 银行存款", "进项", "借方")
        self.assertTrue(any("进项票不能登记到收入类科目" in item for item in errors))

    def test_revenue_cannot_be_hidden_in_counter_subject(self):
        errors = validate_entry_pair(
            "1002 银行存款", "5001 主营业务收入", "销项", "贷方"
        )
        self.assertTrue(any("收入类科目应作为销项主科目" in item for item in errors))

    def test_normal_sale_requires_revenue_subject(self):
        errors = validate_entry_pair(
            "1002 银行存款", "1122 应收账款", "销项", "贷方"
        )
        self.assertTrue(any("必须为收入类科目" in item for item in errors))

    def test_company_seller_and_buyer_tax_ids_cannot_be_flipped(self):
        base = {
            "matched_subject": "5602 管理费用", "counter_subject": "1002 银行存款",
            "invoice_type": "进项", "direction": "借方",
        }
        seller_is_company = {
            **base, "seller_tax_id": "COMPANY001", "buyer_tax_id": "BUYER002",
        }
        errors = validate_posting_item(
            seller_is_company, company_tax_id="COMPANY001", company_name="本公司"
        )
        self.assertTrue(any("销售方税号为本企业" in item for item in errors))

        buyer_is_company = {
            **base, "seller_tax_id": "SELLER002", "buyer_tax_id": "COMPANY001",
            "invoice_type": "销项", "direction": "贷方",
            "matched_subject": "5001 主营业务收入", "counter_subject": "1002 银行存款",
        }
        errors = validate_posting_item(
            buyer_is_company, company_tax_id="COMPANY001", company_name="本公司"
        )
        self.assertTrue(any("购买方税号为本企业" in item for item in errors))

    def test_unrelated_both_parties_requires_explicit_direction_confirmation(self):
        item = {
            "seller_tax_id": "SELLER999", "buyer_tax_id": "BUYER999",
            "matched_subject": "5602 管理费用", "counter_subject": "1002 银行存款",
            "invoice_type": "进项", "direction": "借方",
        }
        errors = validate_posting_item(item, company_tax_id="COMPANY001")
        self.assertTrue(any("购销双方税号均非本企业" in message for message in errors))
        item["manual_direction_confirmed"] = True
        from invoice_validation import build_confirmation_snapshot
        item["manual_direction_confirmation"] = build_confirmation_snapshot(
            item, "COMPANY001", ""
        )
        self.assertEqual(validate_posting_item(item, company_tax_id="COMPANY001"), [])
        item["seller_tax_id"] = "SELLER-CHANGED"
        self.assertTrue(validate_posting_item(item, company_tax_id="COMPANY001"))

    def test_company_name_fallback_catches_platform_sale_flipped_to_purchase(self):
        item = {
            "seller": "星辰茶业有限公司", "seller_tax_id": "",
            "matched_subject": "5001 主营业务收入", "counter_subject": "1012 其他货币资金",
            "invoice_type": "进项", "direction": "借方",
        }
        errors = validate_posting_item(
            item, company_name="星辰茶业有限公司"
        )
        self.assertTrue(any("销售方为本企业" in message for message in errors))

    def test_company_name_fallback_still_runs_when_tax_id_is_configured(self):
        item = {
            "seller": "星辰茶业有限公司", "seller_tax_id": "",
            "buyer": "客户", "buyer_tax_id": "",
            "matched_subject": "5602 管理费用", "counter_subject": "1002 银行存款",
            "invoice_type": "进项", "direction": "借方",
        }
        errors = validate_posting_item(
            item,
            company_tax_id="COMPANY001",
            company_name="星辰茶业有限公司",
        )
        self.assertTrue(any("销售方为本企业" in message for message in errors))

    def test_persisted_direction_conflicts_are_detected(self):
        rows = [{
            "invoice_no": "S-1", "invoice_type": "进项",
            "seller_tax_id": "COMPANY001", "buyer_tax_id": "CUSTOMER001",
        }]
        conflicts, _ = find_invoice_mismatches(rows, company_tax_id="COMPANY001")
        self.assertEqual(len(conflicts), 1)
        self.assertIn("销售方税号", conflicts[0]["_conflict"])


if __name__ == "__main__":
    unittest.main()
