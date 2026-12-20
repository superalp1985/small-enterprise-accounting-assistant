#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path

from account_catalog import semantic_payload
from finance_store import FinanceDataStore
from model_runner import SemanticMatcher
from natural_entry import (
    _plan_payload_digest,
    build_voucher_plan,
    extract_amount,
    post_voucher_plan,
)
from scripts import generate_vocab_v2 as generator


REPO = Path(__file__).resolve().parents[1]


class Round8NaturalAndSubmitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="round8-natural-")
        self.root = Path(self.temp.name)
        self.store = FinanceDataStore(
            self.root / "small",
            "enterprise", "小企业会计", "小企业会计准则",
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    @staticmethod
    def match(subject: str, **extra):
        return {
            "record": {"subject": subject},
            "match_type": "exact",
            "matched_word": "测试词",
            "score": 100,
            **extra,
        }

    def test_chinese_decimals_mixed_currency_and_unicode_negatives(self):
        self.assertEqual(extract_amount("购买设备十二点五元"), 12.5)
        self.assertEqual(extract_amount("金额1万2千元"), 12000)
        self.assertEqual(extract_amount("−￥300元"), -300)
        self.assertEqual(extract_amount("(￥300)元"), -300)
        self.assertEqual(extract_amount("支付一笔办公费"), 0)
        with self.assertRaisesRegex(ValueError, "多个金额"):
            extract_amount("购买打印纸100元购买签字笔100元")

    def test_explicit_net_rejects_extra_unlabelled_settlement_amount(self):
        with self.assertRaisesRegex(ValueError, "金额冲突"):
            extract_amount("不含税金额100元，税额13元，付款120元")
        self.assertEqual(
            extract_amount("不含税金额100元，税额13元，付款113元"),
            113,
        )

    def test_non_cash_business_templates_and_tax_payment_submit(self):
        cases = [
            (
                "结转已售商品成本5000元", "5401 主营业务成本",
                "1405 库存商品", 5000,
            ),
            (
                "计提企业所得税800元", "5801 所得税费用",
                "2221 应交税费-应交企业所得税", 800,
            ),
            (
                "股东分红10000元", "3104 利润分配",
                "2232 应付股利", 10000,
            ),
            (
                "缴纳上季度增值税和附加税1200元", "2221 应交税费",
                "1002 银行存款", 1200,
            ),
        ]
        for text, primary, counter, amount in cases:
            plan = build_voucher_plan(text, self.match(primary))
            self.assertEqual(plan["counter_subject"], counter, text)
            self.assertFalse(
                primary != "2221 应交税费"
                and any("1002" in row["subject"] for row in plan["lines"]),
                text,
            )
            added = post_voucher_plan(self.store, plan)
            self.assertGreaterEqual(len(added), 2, text)

    def test_reversal_templates_survive_non_revenue_red_guard(self):
        for text, primary in (
            ("冲回生产车间设备折旧200元", "1602 累计折旧"),
            ("冲回办公费300元", "5602 管理费用-办公费"),
        ):
            plan = build_voucher_plan(text, self.match(primary))
            self.assertTrue(plan["lines"])
        with self.assertRaisesRegex(ValueError, "采购红字"):
            build_voucher_plan(
                "收到供应商采购红字发票113元，税额13元",
                self.match("5602 管理费用-办公费"),
            )
        for text in (
            "还没支付供应商货款3000元",
            "上月已入账的供应商货款3000元尚未支付",
        ):
            with self.assertRaisesRegex(ValueError, "新的采购"):
                build_voucher_plan(text, self.match("2202 应付账款"))
        paid = build_voucher_plan(
            "已经偿还欠供应商的货款3000元",
            self.match("2202 应付账款"),
        )
        self.assertEqual(paid["direction"], "借方")
        self.assertEqual(paid["counter_subject"], "1002 银行存款")

    def test_red_revenue_direction_and_invoice_type_share_the_same_words(self):
        plan = build_voucher_plan(
            "出售商品开红字发票退款给客户113元，税额13元，发票号87654321",
            self.match("5001 主营业务收入"),
        )
        self.assertEqual(plan["direction"], "借方")
        self.assertEqual(plan["lines"][0]["debit"], 100)
        self.assertEqual(plan["lines"][1]["credit"], 113)
        # The same word set must select the red invoice document type.
        post_voucher_plan(self.store, plan)
        self.assertEqual(self.store.list_invoices()[0]["document_type"], "红字发票")

    def test_unknown_invoice_type_cannot_create_deductible_input_tax(self):
        plan = build_voucher_plan(
            "购买办公用品，价税合计113元，税额13元",
            self.match("5602 管理费用-办公费"),
            tax_context={"input_vat_deductible": True},
        )
        self.assertFalse(plan["input_vat_deductible"])
        self.assertFalse(any("2221" in row["subject"] for row in plan["lines"]))

    def test_submit_validates_roles_sides_and_declared_counter_subject(self):
        original = build_voucher_plan(
            "购买办公用品300元", self.match("5602 管理费用-办公费")
        )
        without_digest = copy.deepcopy(original)
        without_digest.pop("plan_digest")
        with self.assertRaisesRegex(ValueError, "缺少确认摘要"):
            post_voucher_plan(self.store, without_digest)

        wrong_direction = copy.deepcopy(original)
        wrong_direction["direction"] = "贷方"
        wrong_direction["plan_digest"] = _plan_payload_digest(wrong_direction)
        with self.assertRaisesRegex(ValueError, "方向与主科目"):
            post_voucher_plan(self.store, wrong_direction)

        wrong_counter = copy.deepcopy(original)
        wrong_counter["counter_subject"] = "1001 库存现金"
        wrong_counter["plan_digest"] = _plan_payload_digest(wrong_counter)
        with self.assertRaisesRegex(ValueError, "对方科目"):
            post_voucher_plan(self.store, wrong_counter)

        sibling = copy.deepcopy(original)
        sibling["lines"][0]["subject"] = "5602 管理费用-差旅费"
        sibling["counter_subject"] = "1002 银行存款"
        sibling["plan_digest"] = _plan_payload_digest(sibling)
        with self.assertRaisesRegex(ValueError, "兄弟明细"):
            post_voucher_plan(self.store, sibling)
        self.assertEqual(self.store.list_vouchers(), [])

    def test_request_namespace_is_shared_and_concurrent_retry_is_single_voucher(self):
        first = build_voucher_plan(
            "支付办公费300元",
            self.match("5602 管理费用-办公费", request_id="cross-request"),
        )
        post_voucher_plan(self.store, first)
        invoiced = build_voucher_plan(
            "软件服务收入300元，发票号12345678，税额0元",
            self.match("5001 主营业务收入", request_id="cross-request"),
        )
        with self.assertRaisesRegex(ValueError, "已用于无票"):
            post_voucher_plan(self.store, invoiced)

        shared_root = self.root / "concurrent"
        left = FinanceDataStore(
            shared_root, "enterprise", "小企业会计", "小企业会计准则"
        )
        right = FinanceDataStore(
            shared_root, "enterprise", "小企业会计", "小企业会计准则"
        )
        plan = build_voucher_plan(
            "支付办公费500元",
            self.match("5602 管理费用-办公费", request_id="concurrent-request"),
        )
        errors = []
        barrier = threading.Barrier(2)

        def submit(store):
            barrier.wait()
            try:
                post_voucher_plan(store, plan)
            except Exception as exc:
                errors.append(str(exc))

        workers = [
            threading.Thread(target=submit, args=(left,)),
            threading.Thread(target=submit, args=(right,)),
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertEqual(
                len({row["voucher_no"] for row in left.list_vouchers()}),
                1,
            )
        finally:
            left.close()
            right.close()


class Round8SemanticTests(unittest.TestCase):
    def _matcher(self, records, categories, tag_index=None, reply="[]"):
        temp = tempfile.TemporaryDirectory(prefix="round8-semantic-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for record in records:
            record.setdefault("reviewed", True)
            record.setdefault("layer2", [])
            record.setdefault("layer3", [])
        (root / "vocab.json").write_text(
            json.dumps(records, ensure_ascii=False), encoding="utf-8"
        )
        doc = {"categories": categories}
        if tag_index is not None:
            doc["tag_index"] = tag_index
        (root / "categories.json").write_text(
            json.dumps(doc, ensure_ascii=False), encoding="utf-8"
        )
        runner = type("Runner", (), {
            "complete": lambda *_a, **_k: {"text": reply},
        })()
        return SemanticMatcher(
            runner, root / "vocab.json", root / "categories.json"
        ), root

    def test_semantic_payload_keeps_explicit_null_review_status(self):
        rows = [{
            "id": 1, "input": "测试",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [],
            "reviewed": True, "review_status": None,
        }]
        encoded = semantic_payload(rows)
        self.assertIn("review_status", encoded[0])
        self.assertIsNone(encoded[0]["review_status"])

    def test_reload_uses_new_catalog_snapshot_not_old_catalog(self):
        source_catalog = json.loads(
            (REPO / "account_catalog_small_enterprise.json").read_text(
                encoding="utf-8"
            )
        )
        old_catalog = copy.deepcopy(source_catalog)
        new_catalog = copy.deepcopy(source_catalog)
        for account in new_catalog["accounts"]:
            if str(account["code"]) == "5602":
                account["name"] = "管理支出"
        temp = tempfile.TemporaryDirectory(prefix="round8-reload-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        vocab = root / "vocab.json"
        categories = root / "categories.json"
        catalog = root / "catalog.json"
        catalog.write_text(json.dumps(old_catalog, ensure_ascii=False), encoding="utf-8")
        vocab.write_text(json.dumps([{
            "id": 1, "input": "办公费",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [], "reviewed": True,
        }], ensure_ascii=False), encoding="utf-8")
        categories.write_text(json.dumps({"categories": {
            "办公": {
                "tags": ["办公费"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }}, ensure_ascii=False), encoding="utf-8")
        matcher = SemanticMatcher(object(), vocab, categories, catalog)
        catalog.write_text(json.dumps(new_catalog, ensure_ascii=False), encoding="utf-8")
        vocab.write_text(json.dumps([{
            "id": 1, "input": "办公费",
            "subject": "5602 管理支出-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [], "reviewed": True,
        }], ensure_ascii=False), encoding="utf-8")
        categories.write_text(json.dumps({"categories": {
            "办公": {
                "tags": ["办公费"],
                "subjects": ["5602 管理支出-办公费"],
            },
        }}, ensure_ascii=False), encoding="utf-8")
        matcher.reload()
        self.assertEqual(
            matcher.vocab_library[0]["subject"],
            "5602 管理支出-办公费",
        )

    def test_equal_amount_businesses_are_review_not_compressed(self):
        records = [{
            "id": 1, "input": "打印纸",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
        }]
        matcher, _root = self._matcher(records, {
            "办公": {
                "tags": ["打印纸"],
                "subjects": ["5602 管理费用-办公费"],
            },
        })
        for text in (
            "买了打印纸100元又买了打印纸100元",
            "购买打印纸不含税金额100元，税额13元，价税合计113元；另付搬运费113元",
        ):
            self.assertEqual(matcher.match_rules(text), [], text)
            rows = matcher.match_exact(text)
            self.assertTrue(rows)
            with self.assertRaises(ValueError):
                build_voucher_plan(text, rows[0])
        self.assertFalse(matcher._has_multi_business_signal(
            "销售商品，不含税金额100元，税额13元，价税合计113元"
        ))

    def test_one_eligible_rule_and_bridge_results_are_not_auto_eligible(self):
        records = [
            {"id": 1, "input": "打印纸",
             "subject": "5602 管理费用-办公费",
             "subject_code": "5602", "subject_detail": "办公费"},
            {"id": 2, "input": "签字笔",
             "subject": "5602 管理费用-办公费",
             "subject_code": "5602", "subject_detail": "办公费"},
        ]
        matcher, _root = self._matcher(records, {
            "办公": {
                "tags": ["打印纸", "签字笔"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }, tag_index={
            "打印纸": [{
                "category": "办公",
                "subjects": ["5602 管理费用-办公费"],
            }],
        })
        rules = matcher.match_rules("打印纸100元")
        self.assertTrue(rules[0]["posting_eligible"])
        bridge = matcher.match_semantic_bridge("打印纸100元")
        self.assertTrue(bridge)
        self.assertFalse(bridge[0]["posting_eligible"])
        with self.assertRaisesRegex(ValueError, "入账资格"):
            build_voucher_plan("打印纸100元", bridge[0])

    def test_category_metadata_survives_derived_rebuild_and_unknown_manual_routes_drop(self):
        catalog = json.loads(
            (REPO / "account_catalog_small_enterprise.json").read_text(
                encoding="utf-8"
            )
        )
        accounts = {str(a["code"]): a for a in catalog["accounts"]}
        records = [{
            "id": 1, "input": "抖店结算",
            "subject_code": "1012", "subject_detail": "平台待结算款",
            "platform": "抖店", "layer2": [], "layer3": [],
            "reviewed": True, "review_status": "approved",
        }]
        old = {"categories": {
            "平台结算·抖店": {
                "dimension": "platform",
                "tags": ["抖店结算"],
                "subjects": ["1012 其他货币资金-平台待结算款"],
                "description": "保留说明",
                "manual_review": False,
            },
            "平台净额结算拆分": {
                "manual_review": True,
                "tags": ["净到账"],
                "subjects": [
                    "1012 其他货币资金-平台待结算款",
                    "1002 银行存款",
                ],
                "review_message": "必须人工核对",
            },
        }}
        data = generator.build_categories(catalog, accounts, records, old)
        platform = data["categories"]["平台结算·抖店"]
        self.assertEqual(platform["description"], "保留说明")
        self.assertIn("1012 其他货币资金-平台待结算款", platform["subjects"])
        manual = data["categories"]["平台净额结算拆分"]
        self.assertTrue(manual["manual_review"])
        self.assertEqual(manual["review_message"], "必须人工核对")
        self.assertNotIn("1002 银行存款", manual["subjects"])

    def test_category_tag_edges_do_not_cross_pollinate(self):
        catalog = json.loads(
            (REPO / "account_catalog_small_enterprise.json").read_text(
                encoding="utf-8"
            )
        )
        accounts = {str(a["code"]): a for a in catalog["accounts"]}
        records = [
            {"id": 1, "input": "打印纸",
             "subject_code": "5602", "subject_detail": "办公费",
             "layer2": [], "layer3": [], "reviewed": True,
             "review_status": "approved"},
            {"id": 2, "input": "销售收入",
             "subject_code": "5001", "subject_detail": "",
             "layer2": [], "layer3": [], "reviewed": True,
             "review_status": "approved"},
        ]
        old = {"categories": {
            "混合历史类": {
                "tags": ["打印纸", "销售收入"],
                "subjects": [
                    "5602 管理费用-办公费",
                    "5001 主营业务收入",
                ],
            },
        }}
        data = generator.build_categories(catalog, accounts, records, old)
        category = data["categories"]["混合历史类"]
        self.assertEqual(
            category["subject_tags"]["5602 管理费用-办公费"],
            ["打印纸"],
        )
        self.assertEqual(
            category["subject_tags"]["5001 主营业务收入"],
            ["销售收入"],
        )
        index = generator.build_tag_index(
            data["categories"], records, accounts
        )
        self.assertEqual(
            next(
                entry["subjects"] for entry in index["打印纸"]
                if entry["category"] == "混合历史类"
            ),
            ["5602 管理费用-办公费"],
        )
        self.assertEqual(
            next(
                entry["subjects"] for entry in index["销售收入"]
                if entry["category"] == "混合历史类"
            ),
            ["5001 主营业务收入"],
        )

    def test_batch_input_identity_includes_negative_and_review_revision(self):
        row = {
            "id": 1, "input": "办公费", "subject_code": "5602",
            "subject_detail": "办公费", "layer2": [], "layer3": [],
            "negative": ["差旅费"], "review_revision": "r1",
            "reviewed": True,
        }
        changed_negative = {**row, "negative": ["培训费"]}
        changed_revision = {**row, "review_revision": "r2"}
        self.assertNotEqual(
            generator._batch_identity([row]),
            generator._batch_identity([changed_negative]),
        )
        self.assertNotEqual(
            generator._batch_identity([row]),
            generator._batch_identity([changed_revision]),
        )

    def test_bad_checkpoint_metadata_is_rebuilt_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch = root / "batch-0001.jsonl"
            row = {"id": 1, "input": "办公费", "subject_code": "5602",
                   "subject_detail": "办公费"}
            batch.write_text(
                json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            import hashlib
            digest = hashlib.sha256(batch.read_bytes()).hexdigest()
            (root / "batch-0001.meta.json").write_text("[]", encoding="utf-8")
            rows, actual = generator._read_resume_batch(
                batch,
                chunk=[row],
                owner=generator.Owner(),
                catalog_sha256="x",
                expected_file_hash=digest,
            )
            self.assertIsNone(rows)
            self.assertEqual(actual, "")


if __name__ == "__main__":
    unittest.main()
