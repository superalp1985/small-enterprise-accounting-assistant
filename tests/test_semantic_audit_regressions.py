#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from account_catalog import account_index, load_account_catalog
from main import AppConfig
from model_runner import LlamaServerRunner, ModelConfig, SemanticMatcher, SemanticModelError
from natural_entry import build_voucher_plan
from scripts import generate_vocab_v2 as generator
from tools.eval_vocab import evaluate as evaluate_vocab


REPO = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO / "config.json"


class _ReplyRunner:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def complete(self, prompt, max_tokens=None, temperature=None):
        self.prompts.append(prompt)
        reply = self.replies[min(len(self.prompts) - 1, len(self.replies) - 1)]
        return {"text": reply, "elapsed_seconds": 0.01}


def _matcher(runner):
    config = AppConfig(CONFIG_PATH, "enterprise")
    return SemanticMatcher(
        runner,
        config.vocab_path,
        config.semantic_categories_path,
        config.account_catalog_path,
    )


class SemanticAuditRegressionTests(unittest.TestCase):
    def test_match_length_dominates_layer_and_shadows_shorter_account(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        short = matcher.match_exact("固定资产")[0]
        long = matcher.match_exact("固定资产折旧")[0]
        self.assertEqual(short["match_type"], "exact")
        self.assertEqual(long["match_type"], "layer2")
        self.assertGreater(long["score"], short["score"])
        self.assertEqual(long["record"]["subject_code"], "1602")
        sentence = matcher.match_exact("计提这个月固定资产折旧200元")[0]
        self.assertEqual(sentence["matched_word"], "固定资产折旧")
        self.assertEqual(sentence["record"]["subject_code"], "1602")

    def test_ambiguous_layer2_does_not_autopost_but_exact_l1_does(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        self.assertEqual(matcher.match_rules("所得税"), [])
        self.assertEqual(matcher.match_rules("缴纳所得税"), [])
        self.assertEqual(matcher.match_rules("购买办公用品")[0]["record"]["subject_code"], "5602")
        self.assertEqual(matcher.match_rules("股东分红")[0]["record"]["subject_code"], "3104")

    def test_hidden_detail_is_rejected_and_swapped_fields_require_review(self):
        water = json.dumps([{
            "category": "【水电费】",
            "subject": "5602 管理费用-水电费",
            "rule_basis": "电费属于管理费用",
            "reason": "公司付电费",
        }], ensure_ascii=False)
        water_match = _matcher(_ReplyRunner([water])).match_with_ai(
            "收到物业公司开的电费专票，公司账户付了款520元"
        )
        self.assertEqual(water_match, [])

        swapped = json.dumps([{
            "category": "科目-应付账款",
            "subject": "供应商欠款",
            "rule_basis": "支付上一批货款",
            "reason": "偿还供应商",
        }], ensure_ascii=False)
        purchase_matches = _matcher(_ReplyRunner([swapped])).match_with_ai(
            "支付八马茶业上一批茶叶货款5万元"
        )
        self.assertEqual(purchase_matches, [])

    def test_truncated_model_json_retries_then_resolves_compact_subject(self):
        broken = '[{"category":"平台销售退回","subject":"主营业务收入","reason":"退回","reason":'
        valid = json.dumps([{
            "category": "平台销售退回",
            "subject": "主营业务收入",
            "rule_basis": "卖货后退款",
            "reason": "冲减主营收入",
        }], ensure_ascii=False)
        runner = _ReplyRunner([broken, valid])
        results = _matcher(runner).match_with_ai(
            "卖出去的一批茶叶客户退货，退款给客户500元"
        )
        self.assertEqual(len(runner.prompts), 2)
        self.assertIn("上一次输出不是完整合法的JSON数组", runner.prompts[1])
        self.assertEqual(results, [])

    def test_forced_platform_review_does_not_depend_on_model(self):
        class FailIfCalled:
            def complete(self, *_args, **_kwargs):
                raise AssertionError("强制复核不应调用模型")

        results = _matcher(FailIfCalled()).match_with_ai(
            "抖音小店这周货款到账，平台先扣了佣金和手续费"
        )
        self.assertGreaterEqual(len(results), 4)
        self.assertTrue(all(row["manual_review_required"] for row in results))

    def test_relevant_category_is_first_and_prompt_numbers_are_sequential(self):
        runner = _ReplyRunner([
            json.dumps([{
                "category": "确认销售收入",
                "subject": "5001 主营业务收入",
                "rule_basis": "客户收到货并付款",
                "reason": "主营商品销售",
            }], ensure_ascii=False)
        ])
        _matcher(runner).match_with_ai(
            "客户已经收到茶叶礼盒，把货款微信转给公司了，一共880元"
        )
        lines = runner.prompts[0].splitlines()
        category_lines = [line for line in lines if re.match(r"^\d+\.【", line)]
        numbers = [int(re.match(r"^(\d+)\.【", line).group(1)) for line in category_lines]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))
        self.assertLessEqual(len(numbers), 90)
        self.assertTrue(category_lines[0].startswith("1.【确认销售收入】"))
        declared = re.search(r"提供(\d+)个候选分类", runner.prompts[0])
        self.assertIsNotNone(declared)
        self.assertEqual(int(declared.group(1)), len(numbers))

    def test_null_model_fields_do_not_crash(self):
        reply = json.dumps([{
            "category": None,
            "subject": None,
            "rule_basis": None,
            "reason": None,
        }])
        with self.assertRaisesRegex(SemanticModelError, "缺少有效字段"):
            _matcher(_ReplyRunner([reply])).match_with_ai("模糊业务")

    def test_missing_detail_never_resolves_to_sibling_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vocab = [
                {"id": 1, "input": "差旅费", "subject": "5602 管理费用-差旅费",
                 "subject_code": "5602", "subject_detail": "差旅费",
                 "layer2": [], "layer3": [], "reviewed": True},
                {"id": 2, "input": "办公费", "subject": "5602 管理费用-办公费",
                 "subject_code": "5602", "subject_detail": "办公费",
                 "layer2": [], "layer3": [], "reviewed": True},
            ]
            categories = {"categories": {
                "办公支出": {
                    "tags": ["办公费"],
                    "subjects": ["5602 管理费用-办公费"],
                },
            }}
            (root / "vocab.json").write_text(json.dumps(vocab, ensure_ascii=False), encoding="utf-8")
            (root / "categories.json").write_text(json.dumps(categories), encoding="utf-8")
            matcher = SemanticMatcher(
                _ReplyRunner(["[]"]), root / "vocab.json", root / "categories.json"
            )
            self.assertIsNone(matcher._find_vocab_record("5602 管理费用-业务招待费"))
            self.assertEqual(
                matcher._find_vocab_record("5602 管理费用-差旅费")["subject"],
                "5602 管理费用-差旅费",
            )

    def test_swapped_fields_prefer_exact_detail_and_reject_ambiguous_parent(self):
        reply = json.dumps([{
            "category": "科目-主营业务收入-平台销售退回",
            "subject": "平台收入",
            "rule_basis": "客户退货",
            "reason": "冲减收入",
        }], ensure_ascii=False)
        matcher = _matcher(_ReplyRunner([reply]))
        matcher.semantic_categories["categories"]["平台收入"] = {
            "tags": ["平台收入"],
            "subjects": [
                "5001 主营业务收入-平台商品销售",
                "5001 主营业务收入-平台销售退回",
            ],
        }
        self.assertEqual(matcher.match_with_ai("平台收入卖货退回"), [])

        ambiguous = json.dumps([{
            "category": "科目-主营业务收入",
            "subject": "平台收入",
            "rule_basis": "平台收入",
            "reason": "平台业务",
        }], ensure_ascii=False)
        self.assertEqual(_matcher(_ReplyRunner([ambiguous])).match_with_ai("平台业务"), [])

        wrong_code = json.dumps([{
            "category": "科目-9999 主营业务收入-平台销售退回",
            "subject": "平台收入",
            "rule_basis": "客户退货",
            "reason": "冲减收入",
        }], ensure_ascii=False)
        self.assertEqual(
            _matcher(_ReplyRunner([wrong_code])).match_with_ai("平台收入卖货退回"),
            [],
        )

    def test_unknown_category_and_loose_subject_guesses_are_rejected(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        allowed = ["5602 管理费用", "5001 主营业务收入"]
        self.assertEqual(
            matcher._resolve_ai_subject("5602 管理费用-不存在的明细", allowed),
            None,
        )
        self.assertEqual(matcher._resolve_ai_subject("费用", ["5602 管理费用"]), None)
        self.assertEqual(
            matcher._resolve_ai_subject("管理费用", ["5602 管理费用-业务招待费"]),
            None,
        )
        self.assertEqual(
            matcher._resolve_ai_subject("5602 管理费用-水电费", ["5602 管理费用"]),
            None,
        )
        reply = json.dumps([{
            "category": "完全不存在的分类",
            "subject": "5001 主营业务收入",
            "rule_basis": "主营业务收入",
            "reason": "销售",
        }], ensure_ascii=False)
        self.assertEqual(_matcher(_ReplyRunner([reply])).match_with_ai("一笔说不清的业务"), [])

    def test_strict_json_rejects_duplicate_keys_and_embedded_arrays(self):
        duplicate = json.dumps([{
            "category": "软件订阅",
            "subject": "5602 管理费用-办公费",
            "rule_basis": "买软件",
            "reason": "办公",
        }], ensure_ascii=False).replace(
            '"reason": "办公"', '"reason": "办公", "reason": "重复"'
        )
        with self.assertRaises(SemanticModelError):
            _matcher(_ReplyRunner([duplicate])).match_with_ai("购买软件")
        embedded = '[{"category":"软件订阅","extra":[]'
        with self.assertRaises(SemanticModelError):
            _matcher(_ReplyRunner([embedded])).match_with_ai("购买软件")
        with self.assertRaises(SemanticModelError):
            _matcher(_ReplyRunner(['{"result":[]}'])).match_with_ai("购买软件")

    def test_independent_occurrence_is_not_pruned(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        matches = matcher.match_exact("购买固定资产3000元，同时计提固定资产折旧200元")
        codes = {row["record"]["subject_code"] for row in matches}
        self.assertIn("1601", codes)
        self.assertIn("1602", codes)
        self.assertEqual(
            matcher.match_rules("购买固定资产3000元，同时计提固定资产折旧200元"),
            [],
        )

    def test_exact_l1_cannot_override_shared_l2_autopick(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vocab = [
                {"id": 1, "input": "所得税", "subject": "2221 应交税费",
                 "subject_code": "2221", "subject_detail": "",
                 "layer2": [], "layer3": [], "reviewed": True},
                {"id": 2, "input": "所得税费用", "subject": "5801 所得税费用",
                 "subject_code": "5801", "subject_detail": "",
                 "layer2": ["所得税"], "layer3": [], "reviewed": True},
            ]
            (root / "vocab.json").write_text(json.dumps(vocab, ensure_ascii=False), encoding="utf-8")
            (root / "categories.json").write_text(json.dumps({"categories": {
                "税费": {"tags": ["税费"], "subjects": ["2221 应交税费"]},
            }}, ensure_ascii=False), encoding="utf-8")
            matcher = SemanticMatcher(
                _ReplyRunner(["[]"]), root / "vocab.json", root / "categories.json"
            )
            self.assertEqual(matcher.match_rules("所得税"), [])

    def test_all_negative_candidates_do_not_resurrect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vocab = [{
                "id": 1, "input": "住宿费", "subject": "5602 管理费用-差旅费",
                "subject_code": "5602", "subject_detail": "差旅费",
                "layer2": [], "layer3": [], "negative": ["员工培训"],
                "reviewed": True,
            }]
            (root / "vocab.json").write_text(json.dumps(vocab, ensure_ascii=False), encoding="utf-8")
            (root / "categories.json").write_text(json.dumps({"categories": {
                "差旅支出": {
                    "tags": ["住宿费"],
                    "subjects": ["5602 管理费用-差旅费"],
                },
            }}, ensure_ascii=False), encoding="utf-8")
            matcher = SemanticMatcher(
                _ReplyRunner(["[]"]), root / "vocab.json", root / "categories.json"
            )
            self.assertEqual(matcher.match_exact("员工培训住宿费"), [])

    def test_hidden_subject_and_dropped_category_are_not_accepted(self):
        hidden_reply = json.dumps([{
            "category": "平台结算·抖店",
            "subject": "5001 主营业务收入-平台带货佣金",
            "rule_basis": "抖店佣金",
            "reason": "佣金",
        }], ensure_ascii=False)
        self.assertEqual(_matcher(_ReplyRunner([hidden_reply])).match_with_ai("抖店某笔款项"), [])

        matcher = _matcher(_ReplyRunner(["[]"]))
        usable = [
            (name, info) for name, info in matcher.semantic_categories["categories"].items()
            if (info.get("subjects") and info.get("dimension") not in {
                "template", "industry", "industry_detail", "disambiguation"
            })
        ]
        self.assertGreater(len(usable), 90)
        dropped_name, dropped_info = usable[95]
        dropped_reply = json.dumps([{
            "category": dropped_name,
            "subject": dropped_info["subjects"][0],
            "rule_basis": "清单外分类",
            "reason": "不应接受",
        }], ensure_ascii=False)
        self.assertEqual(_matcher(_ReplyRunner([dropped_reply])).match_with_ai("某某事项备忘"), [])

    def test_prompt_budget_caps_giant_tags_and_user_text(self):
        runner = _ReplyRunner([
            json.dumps([{
                "category": "确认销售收入",
                "subject": "5001 主营业务收入",
                "rule_basis": "货款",
                "reason": "销售",
            }], ensure_ascii=False)
        ])
        matcher = _matcher(runner)
        giant = {"tags": ["超长标签" * 3000], "subjects": ["5602 管理费用-办公费"]}
        matcher.semantic_categories["categories"] = {
            "超长分类": giant,
            **matcher.semantic_categories["categories"],
        }
        matcher.match_with_ai("超长标签 " + "业务描述" * 1200)
        self.assertLess(len(runner.prompts[0]), 11000)

    def test_multiple_review_categories_are_all_preserved_and_bank_fee_not_platform(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        self.assertEqual(matcher._matched_platform_review_categories("银行转账扣了手续费"), [])
        multi = matcher.match_with_ai("平台退款并扣服务费，平台代扣税费后净到账800元")
        categories = {row["rule_category"] for row in multi}
        self.assertGreaterEqual(len(multi), 5)
        self.assertTrue(all(row["manual_review_required"] for row in multi))
        self.assertIn("平台净额结算拆分", categories)
        self.assertIn("平台代扣税费复核", categories)
        self.assertIn("平台退款扣费拆分", categories)

    def test_forced_review_ignores_max_results_and_reports_missing_config(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        results = matcher.match_with_ai(
            "抖音小店这周货款到账，平台先扣了佣金和手续费", max_results=1
        )
        self.assertEqual(len(results), 5)
        self.assertTrue(all(row["manual_review_required"] for row in results))

        broken = _matcher(_ReplyRunner(["[]"]))
        category = broken.semantic_categories["categories"]["平台净额结算拆分"]
        category["subjects"].append("9999 不存在科目")
        with self.assertRaisesRegex(SemanticModelError, "强制复核科目未完整配置"):
            broken.match_with_ai("抖音小店这周货款到账，平台先扣了佣金和手续费")

        empty = _matcher(_ReplyRunner(["[]"]))
        empty.semantic_categories["categories"]["平台净额结算拆分"]["subjects"] = []
        with self.assertRaisesRegex(SemanticModelError, "缺少有效科目配置"):
            empty.match_with_ai("抖音小店这周货款到账，平台先扣了佣金和手续费")

    def test_regression_corpus_records_ambiguous_contracts(self):
        rows = [
            json.loads(line)
            for line in (REPO / "vocab_eval_small_enterprise.jsonl")
            .read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(rows), 2000)
        contracts = [row for row in rows if row.get("forbid_autopick")]
        self.assertGreaterEqual(len(contracts), 80)
        self.assertTrue(all(row.get("allow_no_match") for row in contracts))
        self.assertEqual(
            len({str(row.get("input") or "").casefold() for row in contracts}),
            len(contracts),
        )
        dividend = [row for row in rows if row.get("input") == "分红"]
        self.assertTrue(dividend)
        self.assertTrue(all(len(row.get("expect_in", [])) >= 4 for row in dividend))

    def test_build_seeds_preserves_unreviewed_and_source(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vocab.json"
            path.write_text(json.dumps([{
                "id": 1, "input": "办公费", "subject_code": "5602",
                "subject_detail": "办公费", "layer2": ["办公开支"],
                "layer3": ["买纸"], "negative": [], "reviewed": False,
                "source": "云端候选",
            }], ensure_ascii=False), encoding="utf-8")
            with patch.object(generator, "VOCAB_PATH", path):
                seeds = generator.build_seeds(catalog, accounts)
        self.assertFalse(seeds[0]["reviewed"])
        self.assertEqual(seeds[0]["source"], "云端候选")

    def test_approved_records_rejects_noncanonical_unreviewed_values(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        rows = []
        for index, value in enumerate((True, False, 0, None, "false")):
            row = {
                "id": index, "input": f"词{index}", "subject_code": "5602",
                "subject_detail": "", "layer2": [], "layer3": [],
            }
            if value is not None:
                row["reviewed"] = value
            rows.append(row)
        approved = matcher._approved_records(rows)
        self.assertEqual([row["id"] for row in approved], [0])

    def test_eval_covers_every_trigger_and_labels_layers_honestly(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = json.loads((REPO / "vocab_library_small_enterprise.json").read_text(encoding="utf-8"))
        semantic = json.loads((REPO / "semantic_categories_small_enterprise.json").read_text(encoding="utf-8"))
        samples = generator.build_eval(records, accounts, semantic["disambiguation"], generator.Owner())
        by_input = {}
        for sample in samples:
            by_input.setdefault(sample["input"], []).append(sample)
        all_owners = {}
        for row in records:
            label = generator.subject_label(
                accounts, row["subject_code"], row.get("subject_detail") or ""
            )
            for word in (
                [row.get("input") or ""]
                + list(row.get("layer2") or [])
                + list(row.get("layer3") or [])
            ):
                if str(word).strip():
                    all_owners.setdefault(str(word).strip(), set()).add(label)
        for rule in semantic["disambiguation"]:
            if str(rule.get("kind") or "") == "detail_pair":
                continue
            for trigger in rule["triggers"]:
                if len(all_owners.get(trigger, set())) <= 1:
                    continue
                self.assertTrue(any(
                    row.get("source") in {"disambiguation", "negative"}
                    and row.get("forbid_autopick")
                    for row in by_input.get(trigger, [])
                ), trigger)
        layer3_sample = next(
            row for row in samples
            if row["source"] == "vocab" and row["layer"] == 3
        )
        self.assertEqual(layer3_sample["layer"], 3)

    def test_disambiguation_generator_keeps_doc_and_platform_not_industry(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = json.loads((REPO / "vocab_library_small_enterprise.json").read_text(encoding="utf-8"))
        rules = generator.disambiguation_rules(catalog, accounts, records)
        all_triggers = {trigger for rule in rules for trigger in rule["triggers"]}
        self.assertTrue(set(generator.DOC_KINDS) <= all_triggers)
        self.assertTrue(set(generator.PLATFORM_SHORT) <= all_triggers)
        self.assertFalse(any("行业：" in rule["text"] for rule in rules))

    def test_gold_labels_do_not_expand_from_untrusted_record_owner(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = [{
            "id": 1, "input": "办公费", "subject_code": "1002",
            "subject_detail": "", "layer2": [], "layer3": ["发票报销"],
            "reviewed": False,
        }]
        rule = {
            "rule_id": "X", "a_code": "5602", "a_detail": "差旅费",
            "a_label": "5602 管理费用-差旅费",
            "b_code": "5602", "b_detail": "业务招待费",
            "b_label": "5602 管理费用-业务招待费",
            "triggers": ["发票报销"], "text": "测试",
        }
        samples = generator.build_eval(records, accounts, [rule], generator.Owner())
        contract = next(
            row for row in samples
            if row.get("input") == "发票报销"
            and row.get("forbid_autopick")
        )
        self.assertNotIn("1002 库存现金", contract["expect_in"])

    def test_health_check_rejects_existing_service_with_smaller_context(self):
        class Response:
            status_code = 200
            ok = True

            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

            def raise_for_status(self):
                return None

        config = ModelConfig(
            name="Qwen3.5-2B-Q4_K_M",
            model_path=REPO / "models" / "dummy.gguf",
            context_size=12288,
        )
        runner = LlamaServerRunner(config, REPO / "runtime" / "llama_cpp" / "llama-server.exe")
        def fake_get(url, **_kwargs):
            if url.endswith("/health"):
                return Response({"status": "ok"})
            if url.endswith("/v1/models"):
                return Response({"data": [{"id": "Qwen3.5-2B-Q4_K_M"}]})
            return Response({"default_generation_settings": {"n_ctx": 4096}})

        with patch("model_runner.requests.get", side_effect=fake_get):
            self.assertFalse(runner.health_check())
            self.assertIn("上下文为4096", runner.last_error)
            self.assertFalse(runner.ensure_ready(timeout=1))

    def test_model_request_uses_tokenizer_budget_and_fails_closed(self):
        class Response:
            def __init__(self, payload, status_code=200, text=""):
                self.payload = payload
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self.text = text

            def json(self):
                return self.payload

        config = ModelConfig(
            name="Qwen3.5-2B-Q4_K_M",
            model_path=REPO / "models" / "dummy.gguf",
            context_size=400,
            max_tokens=120,
        )
        runner = LlamaServerRunner(
            config,
            REPO / "runtime" / "llama_cpp" / "llama-server.exe",
        )
        calls = []

        def fake_post(url, json, timeout=None):
            calls.append((url, json, timeout))
            if url.endswith("/apply-template"):
                return Response({"prompt": "<|im_start|>user\n测试<|im_end|>"})
            if url.endswith("/tokenize"):
                return Response({"tokens": [1] * 270})
            return Response({"choices": [{
                "message": {"content": "ok"},
                "finish_reason": "stop",
            }]})

        with patch.object(runner, "ensure_ready", return_value=True):
            with patch("model_runner.requests.post", side_effect=fake_post):
                with self.assertRaisesRegex(RuntimeError, "超过模型上下文400"):
                    runner.complete("需要检查的超长提示词")
        self.assertEqual([row[0].rsplit("/", 1)[-1] for row in calls],
                         ["apply-template", "tokenize"])

        calls.clear()

        def exact_post(url, json, timeout=None):
            calls.append((url, json, timeout))
            if url.endswith("/apply-template"):
                return Response({"prompt": "<|im_start|>user\n测试<|im_end|>"})
            if url.endswith("/tokenize"):
                return Response({"tokens": [1] * 270})
            return Response({"choices": [{
                "message": {"content": "ok"},
                "finish_reason": "stop",
            }]})

        config.context_size = 500
        with patch.object(runner, "ensure_ready", return_value=True):
            with patch("model_runner.requests.post", side_effect=exact_post):
                result = runner.complete("刚好在上限内的提示词")
        self.assertEqual(result["text"], "ok")
        self.assertEqual([row[0].rsplit("/", 1)[-1] for row in calls],
                         ["apply-template", "tokenize", "completions"])

        calls.clear()

        def tokenizer_error(url, json, timeout=None):
            calls.append((url, json, timeout))
            if url.endswith("/apply-template"):
                return Response({"prompt": "<|im_start|>user\n测试<|im_end|>"})
            return Response({}, status_code=404, text="not found")

        with patch.object(runner, "ensure_ready", return_value=True):
            with patch("model_runner.requests.post", side_effect=tokenizer_error):
                with self.assertRaisesRegex(RuntimeError, "已停止请求"):
                    runner.complete("无法统计token的请求")
        self.assertEqual([row[0].rsplit("/", 1)[-1] for row in calls],
                         ["apply-template", "tokenize"])

    def _temp_matcher(self, records, categories):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        normalized_records = []
        for record in records:
            row = dict(record)
            row.setdefault("reviewed", True)
            normalized_records.append(row)
        (root / "vocab.json").write_text(
            json.dumps(normalized_records, ensure_ascii=False), encoding="utf-8"
        )
        if not categories:
            categories = {"测试分类": {
                "tags": ["测试"],
                "subjects": ["5602 管理费用-办公费"],
            }}
        (root / "categories.json").write_text(
            json.dumps({"categories": categories}, ensure_ascii=False),
            encoding="utf-8",
        )
        return SemanticMatcher(
            _ReplyRunner(["[]"]),
            root / "vocab.json",
            root / "categories.json",
        )

    def test_exact_l1_rejects_shared_layer3_other_account_and_detail(self):
        records = [
            {"id": 1, "input": "所得税", "subject": "2221 应交税费",
             "subject_code": "2221", "subject_detail": "",
             "layer2": [], "layer3": [], "reviewed": True},
            {"id": 2, "input": "所得税费用", "subject": "5801 所得税费用",
             "subject_code": "5801", "subject_detail": "",
             "layer2": ["所得税"], "layer3": [], "reviewed": True},
        ]
        matcher = self._temp_matcher(records, {})
        self.assertEqual(matcher.match_rules("所得税"), [])

        detail_records = [
            {"id": 1, "input": "办公用品", "subject": "5602 管理费用-办公费",
             "subject_code": "5602", "subject_detail": "办公费",
             "layer2": [], "layer3": [], "reviewed": True},
            {"id": 2, "input": "采购杂项", "subject": "5602 管理费用-差旅费",
             "subject_code": "5602", "subject_detail": "差旅费",
             "layer2": [], "layer3": ["办公用品"], "reviewed": True},
        ]
        self.assertEqual(
            self._temp_matcher(detail_records, {}).match_rules("办公用品"), []
        )

    def test_non_best_short_word_preserves_independent_transaction(self):
        records = [
            {"id": 1, "input": "设备", "subject": "1601 固定资产",
             "subject_code": "1601", "subject_detail": "",
             "layer2": ["固定资产"], "layer3": [], "reviewed": True},
            {"id": 2, "input": "固定资产折旧", "subject": "1602 累计折旧",
             "subject_code": "1602", "subject_detail": "",
             "layer2": [], "layer3": [], "reviewed": True},
        ]
        matcher = self._temp_matcher(records, {})
        text = "购买设备3000元，同时计提固定资产折旧200元"
        matches = matcher.match_exact(text)
        self.assertTrue({"1601", "1602"} <= {
            row["record"]["subject_code"] for row in matches
        })
        self.assertEqual(matcher.match_rules(text), [])

    def test_forced_review_rejects_template_flag_and_whitespace_category(self):
        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("强制复核不应调用模型")

        matcher = _matcher(type("R", (), {"complete": fail_if_called})())
        matcher.semantic_categories["categories"] = {
            "平台净额结算": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["1012 其他货币资金-平台待结算款"],
            },
            "平台代扣税费": {
                "manual_review": True, "industry_template": True,
                "tags": ["代扣税费"], "subjects": ["2221 应交税费"],
            },
        }
        with self.assertRaisesRegex(SemanticModelError, "行业模板"):
            matcher.match_with_ai("平台代扣税费后净到账800元")

        matcher.semantic_categories["categories"] = {
            "平台净额结算": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["1012 其他货币资金-平台待结算款"],
            },
            "平台代扣税费 ": {
                "manual_review": True, "tags": ["代扣税费"],
                "subjects": ["2221 应交税费"],
            },
        }
        with self.assertRaisesRegex(SemanticModelError, "首尾空白"):
            matcher.match_with_ai("平台代扣税费后净到账800元")

    def test_wrong_code_negated_alias_and_fake_review_subject_are_rejected(self):
        matcher = _matcher(_ReplyRunner(["[]"]))
        matcher.semantic_categories["categories"] = {
            "平台退货退款": {
                "tags": ["退货"],
                "subjects": ["5001 主营业务收入-平台销售退回"],
            },
            "办公用品采购": {
                "tags": ["办公用品"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }
        wrong_code = json.dumps([{
            "category": "9999 平台销售退回",
            "subject": "主营业务收入",
            "rule_basis": "退货",
            "reason": "冲减收入",
        }], ensure_ascii=False)
        # Use the mutated matcher's full-category path for the three variants.
        matcher.runner = _ReplyRunner([wrong_code])
        self.assertEqual(matcher.match_with_ai("退货退款"), [])
        negated = json.dumps([{
            "category": "非办公用品", "subject": "5602 管理费用-办公费",
            "rule_basis": "费用", "reason": "支出",
        }], ensure_ascii=False)
        matcher.runner = _ReplyRunner([negated])
        self.assertEqual(matcher.match_with_ai("一笔暂时说不清的业务"), [])

        matcher.semantic_categories["categories"] = {
            "平台净额结算拆分": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["1012 其他货币资金-平台待结算款", "5001 主营业务收入"],
            },
        }
        fake_subject = json.dumps([{
            "category": "平台净额结算拆分", "subject": "9999 虚构科目",
            "rule_basis": "不明确", "reason": "需要处理",
        }], ensure_ascii=False)
        matcher.runner = _ReplyRunner([fake_subject])
        self.assertEqual(matcher.match_with_ai("一笔暂时说不清的业务"), [])

    def test_parent_subject_is_not_silently_upgraded_but_forced_review_is_complete(self):
        matcher = _matcher(_ReplyRunner([json.dumps([{
            "category": "销售收入", "subject": "5001 主营业务收入",
            "rule_basis": "销售", "reason": "主营",
        }], ensure_ascii=False)]))
        matcher.semantic_categories["categories"] = {
            "销售收入": {
                "tags": ["销售"],
                "subjects": [
                    "5001 主营业务收入",
                    "5001 主营业务收入-平台销售退回",
                ],
            },
        }
        result = matcher.match_with_ai("模糊销售业务")[0]
        self.assertEqual(result["record"]["subject"], "5001 主营业务收入")

    def test_reload_is_atomic_when_categories_are_missing_or_invalid(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        vocab = root / "vocab.json"
        categories = root / "categories.json"
        vocab.write_text(json.dumps([{
            "id": 1, "input": "办公费", "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [], "reviewed": True,
        }], ensure_ascii=False), encoding="utf-8")
        categories.write_text(json.dumps({"categories": {
            "平台净额结算拆分": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }}, ensure_ascii=False), encoding="utf-8")
        matcher = SemanticMatcher(object(), vocab, categories)
        before = matcher.semantic_categories
        categories.write_text('{"categories": {}}', encoding="utf-8")
        with self.assertRaisesRegex(SemanticModelError, "保留原配置"):
            matcher.reload()
        self.assertIs(matcher.semantic_categories, before)

    def test_eval_does_not_double_count_same_contract_or_trust_unreviewed(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = json.loads(
            (REPO / "vocab_library_small_enterprise.json").read_text(encoding="utf-8")
        )
        semantic = json.loads(
            (REPO / "semantic_categories_small_enterprise.json").read_text(encoding="utf-8")
        )
        samples = generator.build_eval(
            records, accounts, semantic["disambiguation"], generator.Owner()
        )
        contracts = [row for row in samples if row.get("forbid_autopick")]
        self.assertEqual(
            len({row["input"] for row in contracts}), len(contracts)
        )
        records.append({
            "id": 999999, "input": "隐藏词", "subject_code": "5602",
            "subject_detail": "办公费", "layer2": ["隐藏别名"],
            "layer3": [], "reviewed": False,
        })
        samples = generator.build_eval(records, accounts, [], generator.Owner())
        self.assertFalse([
            row for row in samples
            if row.get("input") in {"隐藏词", "隐藏别名"}
        ])

    def test_rule_evaluator_counts_unique_inputs_and_rejects_conflicting_duplicates(self):
        strict = {
            "input": "购买办公用品",
            "expect": {"subject_code": "5602", "detail": "办公费"},
            "source": "vocab",
        }
        contract = {
            "input": "押金",
            "expect": {"subject_code": "", "detail": ""},
            "expect_in": [
                "1221 其他应收款",
                "1221 其他应收款-平台保证金",
                "2241 其他应付款",
            ],
            "allow_no_match": True,
            "forbid_autopick": True,
            "source": "disambiguation",
        }
        report = evaluate_vocab([strict, dict(strict), contract, dict(contract)])
        self.assertEqual(report["samples"], 2)
        self.assertEqual(report["duplicate_samples_removed"], 2)
        self.assertEqual(report["duplicate_contract_conflicts"], 0)
        conflict = dict(contract, expect_in=["2241 其他应付款"])
        report = evaluate_vocab([contract, conflict])
        self.assertEqual(report["samples"], 1)
        self.assertEqual(report["duplicate_contract_conflicts"], 1)

    def test_category_alias_rejects_negation_and_arbitrary_extension(self):
        records = [{
            "id": 1, "input": "办公费", "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [], "reviewed": True,
        }]
        categories = {
            "办公用品采购": {
                "tags": ["办公用品"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }
        matcher = self._temp_matcher(records, categories)
        for invalid in ("不是办公用品", "不含办公用品", "无办公用品", "办公用品类"):
            reply = json.dumps([{
                "category": invalid,
                "subject": "5602 管理费用-办公费",
                "rule_basis": "费用", "reason": "支出",
            }], ensure_ascii=False)
            matcher.runner = _ReplyRunner([reply])
            self.assertEqual(
                matcher.match_with_ai("一笔暂时说不清的业务"), [],
                invalid,
            )
        valid_reply = json.dumps([{
            "category": "【办公用品】",
            "subject": "5602 管理费用-办公费",
            "rule_basis": "办公用品", "reason": "办公耗材",
        }], ensure_ascii=False)
        matcher.runner = _ReplyRunner([valid_reply])
        accepted = matcher.match_with_ai("一笔暂时说不清的业务")
        self.assertEqual(accepted[0]["record"]["subject_code"], "5602")

    def test_hidden_third_review_subject_is_rejected_for_ordinary_model(self):
        records = []
        for index, (code, detail, subject) in enumerate([
            ("1012", "平台待结算款", "1012 其他货币资金-平台待结算款"),
            ("5001", "平台商品销售", "5001 主营业务收入-平台商品销售"),
            ("2221", "", "2221 应交税费"),
        ], start=1):
            records.append({
                "id": index, "input": subject,
                "subject": subject, "subject_code": code,
                "subject_detail": detail, "layer2": [], "layer3": [],
                "reviewed": True,
            })
        categories = {
            "平台净额结算拆分": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": [
                    "1012 其他货币资金-平台待结算款",
                    "5001 主营业务收入-平台商品销售",
                    "2221 应交税费",
                ],
                "review_message": "请按结算单拆分",
            },
        }
        matcher = self._temp_matcher(records, categories)
        hidden = json.dumps([{
            "category": "平台净额结算拆分", "subject": "2221 应交税费",
            "rule_basis": "税费", "reason": "代扣税",
        }], ensure_ascii=False)
        matcher.runner = _ReplyRunner([hidden])
        self.assertEqual(matcher.match_with_ai("一笔暂时说不清的业务"), [])

        shown = json.dumps([{
            "category": "平台净额结算拆分",
            "subject": "1012 其他货币资金-平台待结算款",
            "rule_basis": "待结算", "reason": "平台待结算",
        }], ensure_ascii=False)
        matcher.runner = _ReplyRunner([shown])
        rows = matcher.match_with_ai("一笔暂时说不清的业务")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["manual_review_required"])

    def test_multi_business_is_preserved_for_review_and_never_compressed(self):
        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("多笔独立业务不应交给单科目模型压缩")

        records = [
            {"id": 1, "input": "设备", "subject": "1601 固定资产",
             "subject_code": "1601", "subject_detail": "",
             "layer2": ["固定资产"], "layer3": [], "reviewed": True},
            {"id": 2, "input": "固定资产折旧", "subject": "1602 累计折旧",
             "subject_code": "1602", "subject_detail": "",
             "layer2": [], "layer3": [], "reviewed": True},
        ]
        matcher = self._temp_matcher(records, {
            "固定资产": {"tags": ["设备"], "subjects": ["1601 固定资产"]},
        })
        matcher.runner = type("R", (), {"complete": fail_if_called})()
        text = "购买设备3000元，同时计提固定资产折旧200元"
        rows = matcher.match_with_ai(text)
        self.assertEqual(
            {row["record"]["subject_code"] for row in rows},
            {"1601", "1602"},
        )
        self.assertTrue(all(row["manual_review_required"] for row in rows))
        with self.assertRaisesRegex(ValueError, "拆分成多张凭证"):
            build_voucher_plan(text, rows[0])

    def test_reload_rejects_missing_vocab_or_cleared_review_tags(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        vocab = root / "vocab.json"
        categories = root / "categories.json"
        vocab_rows = [{
            "id": 1, "input": "办公费", "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer2": [], "layer3": [], "reviewed": True,
        }]
        category_doc = {"categories": {
            "平台净额结算拆分": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }}
        vocab.write_text(json.dumps(vocab_rows, ensure_ascii=False), encoding="utf-8")
        categories.write_text(json.dumps(category_doc, ensure_ascii=False), encoding="utf-8")
        matcher = SemanticMatcher(object(), vocab, categories)
        old_vocab = matcher.vocab_library
        old_categories = matcher.semantic_categories
        vocab.unlink()
        with self.assertRaisesRegex(SemanticModelError, "保留原配置"):
            matcher.reload()
        self.assertIs(matcher.vocab_library, old_vocab)
        self.assertIs(matcher.semantic_categories, old_categories)
        vocab.write_text(json.dumps(vocab_rows, ensure_ascii=False), encoding="utf-8")
        category_doc["categories"]["平台净额结算拆分"]["tags"] = []
        categories.write_text(json.dumps(category_doc, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(SemanticModelError, "保留原配置"):
            matcher.reload()
        self.assertIs(matcher.semantic_categories, old_categories)

    def test_unreviewed_records_never_enter_categories_index_or_quality(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = [
            {"id": 1, "input": "正式平台结算", "subject_code": "1012",
             "subject_detail": "平台待结算款", "platform": "抖店",
             "layer2": [], "layer3": [], "reviewed": True},
            {"id": 2, "input": "待审核特殊平台业务", "subject_code": "5001",
             "subject_detail": "", "platform": "抖店",
             "layer2": [], "layer3": [], "reviewed": False},
        ]
        cat_data = generator.build_categories(catalog, accounts, records, {})
        serialized = json.dumps(cat_data, ensure_ascii=False)
        self.assertNotIn("待审核特殊平台业务", serialized)
        tag_index = generator.build_tag_index(
            cat_data["categories"], records, accounts
        )
        self.assertNotIn(
            "待审核特殊平台业务", json.dumps(tag_index, ensure_ascii=False)
        )
        self.assertFalse(generator._generation_trusted(records[1]))
        self.assertFalse(generator._generation_trusted({
            **records[0],
            "generated_terms_pending_spotcheck": ["新口语"],
        }))

    def test_independent_contracts_and_negative_context_are_reconstructible(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        samples = generator.build_eval([], accounts, [], generator.Owner())
        inputs = {row["input"] for row in samples}
        self.assertTrue(set(generator.INDEPENDENT_AMBIGUOUS_CONTRACTS) <= inputs)
        self.assertTrue(any(row.get("source") == "negative" for row in samples))
        self.assertEqual(
            len([row for row in samples if row.get("forbid_autopick")]),
            len({row["input"] for row in samples if row.get("forbid_autopick")}),
        )

    def test_resume_batch_validation_rejects_empty_or_changed_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "batch-0001.jsonl"
            rows = [{"id": 1, "input": "办公费", "subject_code": "5602",
                     "subject_detail": "办公费"}]
            path.write_text("", encoding="utf-8")
            self.assertFalse(generator._read_valid_resume_batch(
                path, generator._batch_identity(rows)
            ))
            path.write_text(json.dumps(rows[0], ensure_ascii=False) + "\n",
                            encoding="utf-8")
            self.assertTrue(generator._read_valid_resume_batch(
                path, generator._batch_identity(rows)
            ))
            changed = [{**rows[0], "input": "差旅费"}]
            self.assertFalse(generator._read_valid_resume_batch(
                path, generator._batch_identity(changed)
            ))

    def test_full_generation_publishes_atomic_candidate_not_production(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for source in (
                REPO / "vocab_library_small_enterprise.json",
                REPO / "semantic_categories_small_enterprise.json",
                REPO / "vocab_eval_small_enterprise.jsonl",
            ):
                (root / source.name).write_bytes(source.read_bytes())
            vocab = root / "vocab_library_small_enterprise.json"
            semantic = root / "semantic_categories_small_enterprise.json"
            evaluation = root / "vocab_eval_small_enterprise.jsonl"
            before = {
                path.name: path.read_bytes()
                for path in (vocab, semantic, evaluation)
            }
            candidate_root = root / "candidates"
            with patch.object(generator, "VOCAB_PATH", vocab), \
                    patch.object(generator, "CATEGORY_PATH", semantic), \
                    patch.object(generator, "EVAL_PATH", evaluation), \
                    patch.object(generator, "CANDIDATE_ROOT", candidate_root), \
                    patch.object(generator, "BATCH_DIR",
                                 candidate_root / "work" / "vocab_batches"), \
                    patch.object(generator, "STATE_PATH",
                                 candidate_root / "work" / "vocab_v2.state.json"):
                result = generator.generate()
                snapshot = result["report"]["candidate_snapshot"]
                self.assertTrue((candidate_root / "current.json").exists())
                self.assertTrue((Path(snapshot["path"]) / "manifest.json").exists())
                self.assertGreater(
                    result["report"]["pending_candidate_records"], 0
                )
                manifest = json.loads(
                    (Path(snapshot["path"]) / "manifest.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertFalse(manifest["production_files_modified"])
                for path in (vocab, semantic, evaluation):
                    self.assertEqual(path.read_bytes(), before[path.name])

                first_batch = (
                    candidate_root / "work" / "vocab_batches" / "batch-0001.jsonl"
                )
                text = first_batch.read_text(encoding="utf-8")
                self.assertTrue(text.strip())
                # Corrupt a completed batch while keeping its ID; resume must
                # reject the stale content and regenerate it.
                tampered = text.replace('"input": "', '"input": "篡改', 1)
                first_batch.write_text(tampered, encoding="utf-8")
                resumed = generator.generate(resume=True)
                self.assertTrue(resumed["report"]["quality_ok"])
                self.assertTrue(
                    (candidate_root / "work" / "vocab_v2.state.json").exists()
                )

    def test_semantic_bridge_preserves_manual_review_flag(self):
        records = [{
            "id": 1, "input": "平台净到账",
            "subject": "5001 主营业务收入-平台商品销售",
            "subject_code": "5001", "subject_detail": "平台商品销售",
            "layer2": [], "layer3": [], "reviewed": True,
        }]
        categories = {
            "平台净额结算拆分": {
                "manual_review": True, "tags": ["净到账"],
                "subjects": ["5001 主营业务收入-平台商品销售"],
                "review_message": "请拆分平台结算",
            },
        }
        matcher = self._temp_matcher(records, categories)
        matcher.semantic_categories["tag_index"] = {
            "净到账": [{
                "category": "平台净额结算拆分",
                "subjects": ["5001 主营业务收入-平台商品销售"],
            }],
        }
        rows = matcher.match_semantic_bridge("平台净到账800元")
        self.assertTrue(rows[0]["manual_review_required"])
        with self.assertRaisesRegex(ValueError, "拆分"):
            build_voucher_plan("平台净到账800元", rows[0])


if __name__ == "__main__":
    unittest.main()
