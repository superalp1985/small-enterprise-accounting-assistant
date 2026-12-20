#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from logger import AuditLogger
from modules.batch_import_module import (
    BatchImportModule,
    _invoice_identity,
    apply_bulk_review_updates,
    apply_confirmed_review_data,
    changed_review_fields,
    disable_combobox_wheel,
    review_snapshot,
)


def sample_item(**overrides):
    item = {
        "file_name": "invoice.pdf",
        "invoice_code": "011001",
        "invoice_no": "0001",
        "invoice_date": "2026-07-29",
        "seller": "供应商",
        "buyer": "本企业",
        "amount": 101.0,
        "tax_amount": 1.0,
        "net_amount": 100.0,
        "description": "采购办公用品",
        "matched_subject": "5602 管理费用-办公费",
        "counter_subject": "1002 银行存款",
        "invoice_type": "进项",
        "direction": "借方",
        "status": "待处理",
    }
    item.update(overrides)
    return item


class BatchReviewTests(unittest.TestCase):
    def test_description_edit_does_not_confirm_unrelated_direction(self):
        item = sample_item()
        apply_confirmed_review_data(item, {
            "invoice_type": "进项", "description": "只修改摘要",
        })
        self.assertFalse(item.get("manual_direction_confirmed", False))
        restored = sample_item(manual_direction_confirmed=True)
        snapshot = review_snapshot(restored)
        target = sample_item()
        from modules.batch_import_module import restore_review_snapshot
        restore_review_snapshot(target, snapshot)
        self.assertTrue(target["manual_direction_confirmed"])

    def test_noop_bulk_direction_update_is_not_manual_confirmation(self):
        item = sample_item(invoice_type="进项", direction="借方")
        apply_bulk_review_updates([item], {"invoice_type": "进项"})
        self.assertFalse(item.get("manual_direction_confirmed", False))

    def test_bulk_buyer_change_invalidates_prior_direction_confirmation(self):
        item = sample_item(manual_direction_confirmed=True)
        apply_bulk_review_updates([item], {"seller": "新的交易对方"})
        self.assertFalse(item["manual_direction_confirmed"])

    def test_sidebar_does_not_reconcile_unchanged_inconsistent_triple(self):
        class Var:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        module = object.__new__(BatchImportModule)
        module.confirm_desc_var = Var("采购办公用品")
        module.confirm_subject_var = Var("5602 管理费用-办公费")
        module.confirm_counter_subject_var = Var("1002 银行存款")
        module.confirm_invoice_type_var = Var("进项")
        module.confirm_dir_var = Var("借方")
        module.confirm_amount_var = Var("101")
        module.confirm_direction_ack_var = Var(False)
        item = sample_item(
            amount=101.0, total_amount=101.0, tax_amount=1.0, net_amount=90.0
        )
        candidate = dict(item)
        self.assertFalse(module._sync_editor_to_item(
            candidate, show_errors=False, require_loaded=False
        ))
        self.assertEqual(candidate["net_amount"], 90.0)
        self.assertFalse(candidate.get("amount_reconciled", False))

        module.confirm_amount_var.value = "201"
        candidate = dict(item)
        self.assertTrue(module._sync_editor_to_item(
            candidate, show_errors=False, require_loaded=False
        ))
        self.assertTrue(candidate["amount_reconciled"])
        self.assertEqual(candidate["net_amount"], 200.0)

    def test_sidebar_amount_edit_reconciles_net_and_builds_consistent_entry(self):
        class Var:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        module = object.__new__(BatchImportModule)
        module.confirm_desc_var = Var("采购办公用品")
        module.confirm_subject_var = Var("5602 管理费用-办公费")
        module.confirm_counter_subject_var = Var("1002 银行存款")
        module.confirm_invoice_type_var = Var("进项")
        module.confirm_dir_var = Var("借方")
        module.confirm_amount_var = Var("201")
        module.confirm_direction_ack_var = Var(False)
        item = sample_item(amount=101.0, tax_amount=1.0, net_amount=100.0)
        candidate = dict(item)
        self.assertTrue(module._sync_editor_to_item(
            candidate, show_errors=False, require_loaded=False
        ))
        self.assertEqual(candidate["amount"], 201.0)
        self.assertEqual(candidate["total_amount"], 201.0)
        self.assertEqual(candidate["net_amount"], 200.0)

        class Store:
            @staticmethod
            def get_settings():
                return {"tax": {"input_vat_deductible": False}}

        module.store = Store()
        entry = module._build_posting_entry(candidate)
        self.assertEqual(entry["invoice"]["amount"], 200.0)
        self.assertEqual(entry["invoice"]["total_amount"], 201.0)
        self.assertEqual(sum(row["借方"] for row in entry["lines"]),
                         sum(row["贷方"] for row in entry["lines"]))
        self.assertEqual(entry["lines"][0]["counterparty"], "供应商")

        module.confirm_invoice_type_var.value = "销项"
        module.confirm_dir_var.value = "贷方"
        module.confirm_subject_var.value = "5001 主营业务收入"
        module.confirm_direction_ack_var.value = False
        changed_direction = dict(candidate)
        changed_direction["manual_direction_confirmed"] = True
        self.assertTrue(module._sync_editor_to_item(
            changed_direction, show_errors=False, require_loaded=False
        ))
        self.assertFalse(changed_direction["manual_direction_confirmed"])
        module.confirm_direction_ack_var.value = True
        self.assertTrue(module._sync_editor_to_item(
            changed_direction, show_errors=False, require_loaded=False
        ))
        self.assertTrue(changed_direction["manual_direction_confirmed"])

    def test_unreconciled_original_tax_triple_is_blocked(self):
        class Store:
            @staticmethod
            def get_settings():
                return {
                    "company": {"name": "本企业", "credit_code": "COMPANY001"},
                    "tax": {"input_vat_deductible": False},
                }

        module = object.__new__(BatchImportModule)
        module.store = Store()
        item = sample_item(
            amount=101.0, total_amount=101.0, tax_amount=1.0, net_amount=90.0
        )
        messages = " | ".join(module._posting_errors([item]))
        self.assertIn("原始价税金额不平", messages)

    def test_red_invoice_original_reference_survives_build(self):
        class Store:
            @staticmethod
            def get_settings():
                return {"tax": {"input_vat_deductible": False}}

        module = object.__new__(BatchImportModule)
        module.store = Store()
        item = sample_item(
            document_type="红字发票", original_invoice_no="BLUE-001",
            invoice_type="销项", direction="贷方", matched_subject="5001 主营业务收入",
            amount=101.0, tax_amount=1.0, net_amount=100.0,
        )
        entry = module._build_posting_entry(item)
        self.assertEqual(entry["invoice"]["original_invoice_no"], "BLUE-001")
        self.assertIn("posting_request_id", entry["invoice"])
        self.assertEqual(entry["lines"][0]["借方"], 100.0)
        self.assertEqual(entry["lines"][0]["counterparty"], "本企业")

    def test_invoice_identity_requires_invoice_number(self):
        self.assertIsNone(_invoice_identity(
            {"invoice_code": "SHARED-BATCH-CODE", "invoice_no": ""}
        ))
        self.assertEqual(
            _invoice_identity({"invoice_code": "011001", "invoice_no": "00012345"}),
            ("011001", "00012345"),
        )

    def test_posting_errors_reject_non_finite_tax_and_duplicate_status(self):
        class Store:
            @staticmethod
            def get_settings():
                return {
                    "company": {"name": "本企业", "credit_code": "COMPANY001"},
                    "tax": {"input_vat_deductible": False},
                }

        module = object.__new__(BatchImportModule)
        module.store = Store()
        bad_amount = sample_item(amount=float("nan"))
        bad_tax = sample_item(tax_amount=float("inf"))
        duplicate = sample_item(
            status="重复票据", duplicate_invoice=True,
        )
        messages = " | ".join(module._posting_errors([
            bad_amount, bad_tax, duplicate,
        ]))
        self.assertIn("有效金额", messages)
        self.assertIn("有效税额", messages)
        self.assertIn("票据状态不可入账", messages)

    def test_platform_order_uses_review_default_without_model_call(self):
        class NoModelMatcher:
            @staticmethod
            def match_rules(_text):
                raise AssertionError("平台订单不应逐条调用规则匹配")

            @staticmethod
            def match_with_ai(_text):
                raise AssertionError("平台订单不应逐条调用本地模型")

        module = object.__new__(BatchImportModule)
        module.semantic_matcher = NoModelMatcher()
        module._subject_match_cache = {}
        module.subject_options = ["5001 主营业务收入", "5602 管理费用-其他"]
        item = sample_item(
            source_type="platform_excel",
            source_reference="ORDER-001",
            description="支付方式：支付宝，支付单号：20260730001",
            invoice_type="销项",
            direction="贷方",
        )

        module._apply_automatic_match(item)

        self.assertEqual(item["matched_subject"], "5001 主营业务收入")
        self.assertEqual(item["match_type"], "platform_order_default")
        self.assertTrue(item["needs_review"])
        self.assertIn("平台待结算款", item["rule_basis"])

    def test_empty_ai_result_is_cached_for_repeated_tax_category(self):
        class EmptyMatcher:
            def __init__(self):
                self.ai_calls = 0

            @staticmethod
            def match_rules(_text):
                return []

            def match_with_ai(self, _text):
                self.ai_calls += 1
                return []

        matcher = EmptyMatcher()
        module = object.__new__(BatchImportModule)
        module.semantic_matcher = matcher
        module._subject_match_cache = {}
        module.subject_options = ["5602 管理费用-其他"]
        items = [
            sample_item(description="茶叶礼盒A", tax_categories=["茶"]),
            sample_item(description="茶叶礼盒B", tax_categories=["茶"]),
        ]

        for item in items:
            module._apply_automatic_match(item)

        self.assertEqual(matcher.ai_calls, 1)
        self.assertTrue(all(item["matched_subject"] for item in items))
        self.assertTrue(all(item["match_type"] == "review_fallback" for item in items))

    def test_large_batch_uses_semantic_bridge_without_model_call(self):
        class BridgeMatcher:
            @staticmethod
            def match_rules(_text):
                return []

            @staticmethod
            def match_semantic_bridge(_text):
                return [{
                    "record": {
                        "subject": "1405 库存商品",
                        "law": "小企业会计准则",
                    },
                    "match_type": "semantic_bridge",
                    "matched_word": "茶叶",
                    "score": 30,
                }]

            @staticmethod
            def match_with_ai(_text):
                raise AssertionError("large batch must defer model matching")

        module = object.__new__(BatchImportModule)
        module.semantic_matcher = BridgeMatcher()
        module._subject_match_cache = {}
        module.subject_options = ["1405 库存商品"]
        item = sample_item(description="茶叶礼盒采购", tax_categories=["茶"])

        module._apply_automatic_match(item, allow_ai=False)

        self.assertEqual(item["matched_subject"], "1405 库存商品")
        self.assertEqual(item["match_type"], "semantic_bridge")
        self.assertTrue(item["ai_deferred"])
        self.assertTrue(item["needs_review"])

    def test_bulk_updates_change_only_checked_fields(self):
        item = sample_item()
        unchanged = {
            "amount": item["amount"],
            "invoice_no": item["invoice_no"],
            "seller": item["seller"],
        }

        changed = apply_bulk_review_updates(
            [item],
            {
                "matched_subject": "1405 库存商品",
                "description": "采购待售茶叶",
            },
        )

        self.assertEqual(changed, [item])
        self.assertEqual(item["matched_subject"], "1405 库存商品")
        self.assertEqual(item["description"], "采购待售茶叶")
        self.assertEqual(item["amount"], unchanged["amount"])
        self.assertEqual(item["invoice_no"], unchanged["invoice_no"])
        self.assertEqual(item["seller"], unchanged["seller"])
        self.assertEqual(item["status"], "待定")

    def test_bulk_invoice_type_synchronizes_direction(self):
        item = sample_item()
        apply_bulk_review_updates([item], {"invoice_type": "销项"})
        self.assertEqual(item["invoice_type"], "销项")
        self.assertEqual(item["direction"], "贷方")
        self.assertFalse(item["manual_direction_confirmed"])

    def test_combobox_wheel_binding_blocks_changes(self):
        class DummyCombo:
            def __init__(self):
                self.bindings = {}

            def bind(self, event, callback):
                self.bindings[event] = callback()

        combo = DummyCombo()
        disable_combobox_wheel(combo)
        self.assertEqual(combo.bindings["<MouseWheel>"], "break")
        self.assertEqual(combo.bindings["<Button-4>"], "break")
        self.assertEqual(combo.bindings["<Button-5>"], "break")

    def test_full_invoice_edit_writes_every_supported_field(self):
        item = sample_item()
        before = review_snapshot(item)
        apply_confirmed_review_data(
            item,
            {
                "invoice_code": "NEW-CODE",
                "invoice_no": "NEW-NO",
                "invoice_date": "2026-07-30",
                "seller": "新销售方",
                "buyer": "新购买方",
                "amount": 206.0,
                "total_amount": 206.0,
                "tax_amount": 6.0,
                "net_amount": 200.0,
                "description": "补录后的业务",
                "subject": "1405 库存商品",
                "counter_subject": "1002 银行存款",
                "invoice_type": "销项",
                "direction": "贷方",
            },
        )
        after = review_snapshot(item)
        self.assertEqual(item["invoice_code"], "NEW-CODE")
        self.assertEqual(item["invoice_no"], "NEW-NO")
        self.assertEqual(item["invoice_date"], "2026-07-30")
        self.assertEqual(item["tax_amount"], 6.0)
        self.assertEqual(item["net_amount"], 200.0)
        self.assertEqual(item["matched_subject"], "1405 库存商品")
        self.assertEqual(item["counter_subject"], "1002 银行存款")
        self.assertEqual(item["invoice_type"], "销项")
        self.assertEqual(item["direction"], "贷方")
        self.assertFalse(item["manual_direction_confirmed"])
        self.assertIn("发票代码", changed_review_fields(before, after))
        self.assertIn("税额", changed_review_fields(before, after))


class AuditLoggerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "operation_log.json"
        self.logger = AuditLogger(self.path, default_operator="测试员")

    def tearDown(self):
        self.temp.cleanup()

    def test_signed_log_contains_before_after_and_verifies(self):
        self.assertTrue(
            self.logger.log(
                "批量复核修改",
                "0001；修改字段：会计科目",
                before={"会计科目": "5602 管理费用"},
                after={"会计科目": "1405 库存商品"},
            )
        )
        entries = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(entries[0]["operator"], "测试员")
        self.assertEqual(entries[0]["before"]["会计科目"], "5602 管理费用")
        self.assertEqual(entries[0]["after"]["会计科目"], "1405 库存商品")
        self.assertTrue(entries[0]["event_id"])
        self.assertTrue(entries[0]["entry_hash"])
        self.assertEqual(self.logger.verify_integrity()["status"], "valid")

    def test_manual_tampering_is_detected_and_append_is_refused(self):
        self.assertTrue(self.logger.log("测试", "原始内容", after={"金额": 100}))
        entries = json.loads(self.path.read_text(encoding="utf-8"))
        entries[0]["after"]["金额"] = 999
        self.path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")

        self.assertEqual(self.logger.verify_integrity()["status"], "invalid")
        with redirect_stdout(io.StringIO()):
            self.assertFalse(self.logger.log("测试", "不应追加"))
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))), 1)

    def test_legacy_logs_are_preserved_and_anchored(self):
        legacy = [{"timestamp": "2026-01-01 00:00:00", "operation": "旧操作"}]
        self.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.logger.verify_integrity()["status"], "legacy")
        self.assertTrue(self.logger.log("新操作", "签名日志"))
        entries = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(entries[0], legacy[0])
        self.assertEqual(self.logger.verify_integrity()["status"], "mixed")


if __name__ == "__main__":
    unittest.main()
