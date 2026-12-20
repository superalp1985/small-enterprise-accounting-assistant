#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from account_catalog import account_index, load_account_catalog
from cloud_updates import CloudUpdateError, sync_tax_settings_projection
from finance_store import FinanceDataStore
from ledger import Ledger, LedgerError
from model_runner import SemanticMatcher, SemanticModelError
from natural_entry import (
    _plan_payload_digest,
    build_voucher_plan,
    extract_amount,
    extract_tax_amount,
    post_voucher_plan,
)
from policy_cloud import build_candidate, parse_policy_text, validate_candidate
from policy_pack import PackError, PolicyPackStore, pack_sha256
from scripts import generate_vocab_v2 as generator
from tax_rules import seed_builtin_rules


REPO = Path(__file__).resolve().parents[1]
SETTINGS = {
    "tax": {
        "vat_rate": 0.03,
        "vat_monthly_exemption_threshold": 100000,
        "vat_quarterly_exemption_threshold": 300000,
        "vat_filing_frequency": "按季",
        "surcharge_rate": 0.06,
        "cit_rate": 0.05,
        "cit_taxable_threshold": 3000000,
        "small_low_profit": True,
    }
}


def _pack(pack_id: str, version: str, effective_from: str, rate: str = "1/100"):
    return {
        "pack_id": pack_id,
        "version": version,
        "issued_at": "2026-12-01",
        "effective_from": effective_from,
        "basis": [{
            "doc_no": "财政部 税务总局公告2026年第20号",
            "title": "测试政策",
            "date": "2026-12-01",
            "url": "https://www.chinatax.gov.cn/example",
        }],
        "rules": [{
            "rule_id": "vat-levy",
            "kind": "TAX_RATE",
            "effective_from": effective_from,
            "body": {"rate": rate},
        }],
    }


class Round7NaturalEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="round7-natural-")
        self.root = Path(self.temp.name)
        self.store = FinanceDataStore(
            self.root / "small",
            "enterprise",
            "小企业会计",
            "小企业会计准则",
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

    def test_amounts_fail_closed_for_false_mixed_and_negative_values(self):
        self.assertEqual(extract_amount("购买设备1万2千元"), 12000)
        self.assertEqual(extract_amount("购买设备一万二千元"), 12000)
        self.assertEqual(extract_amount("支付一笔办公费"), 0)
        self.assertEqual(extract_amount("支付八马茶业上一批货款"), 0)
        self.assertEqual(extract_amount("办公费调整-300元"), -300)
        with self.assertRaisesRegex(ValueError, "负数"):
            build_voucher_plan(
                "办公费调整-300元",
                self.match("5602 管理费用-办公费"),
            )

    def test_price_tax_consistency_rejects_zero_and_conflicting_labels(self):
        with self.assertRaisesRegex(ValueError, "价税金额不一致"):
            extract_amount(
                "销售商品，不含税金额100元，税额0元，价税合计113元"
            )
        with self.assertRaisesRegex(ValueError, "未提供税额"):
            extract_amount("销售商品，不含税金额100元，价税合计113元")
        self.assertEqual(
            extract_amount(
                "销售商品，不含税总额100元，税额13元，价税合计113元"
            ),
            113,
        )
        with self.assertRaisesRegex(ValueError, "冲突金额"):
            extract_amount(
                "销售商品，价税合计113元，价税合计120元，税额13元"
            )
        self.assertEqual(extract_tax_amount("税额0元，价税合计100元"), 0)

    def test_amortization_note_and_unpaid_directions_are_symmetric(self):
        amort = build_voucher_plan(
            "计提本月办公软件无形资产摊销500元",
            self.match("1702 累计摊销"),
        )
        self.assertEqual(amort["lines"][0]["credit"], 500)
        self.assertEqual(amort["lines"][1]["subject"], "5602 管理费用-无形资产摊销")
        reverse = build_voucher_plan(
            "转回上月多计提的累计摊销200元",
            self.match("1702 累计摊销"),
        )
        self.assertEqual(reverse["direction"], "借方")
        note = build_voucher_plan(
            "向供应商开出商业承兑汇票抵偿应付账款5000元",
            self.match("2201 应付票据"),
        )
        self.assertEqual(note["lines"][0]["subject"], "2201 应付票据")
        self.assertEqual(note["lines"][0]["credit"], 5000)
        self.assertEqual(note["lines"][1]["subject"], "2202 应付账款")
        self.assertFalse(any("1002" in row["subject"] for row in note["lines"]))
        unpaid = build_voucher_plan(
            "本月采购商品尚未支付货款3000元",
            self.match("2202 应付账款"),
        )
        self.assertEqual(unpaid["direction"], "贷方")
        self.assertFalse(any("1002" in row["subject"] for row in unpaid["lines"]))
        production = build_voucher_plan(
            "计提生产部门机器折旧200元",
            self.match("1602 累计折旧"),
        )
        self.assertEqual(production["lines"][1]["subject"], "4101 制造费用-折旧费")

    def test_preview_and_post_use_same_tax_lines_for_ordinary_and_special_invoice(self):
        ordinary_text = (
            "购买办公用品，价税合计113元，税额13元，取得普通发票，"
            "发票号码12345678"
        )
        ordinary = build_voucher_plan(
            ordinary_text,
            self.match("5602 管理费用-办公费"),
            tax_context={"input_vat_deductible": True},
        )
        self.assertEqual(len(ordinary["lines"]), 2)
        self.assertFalse(any("2221" in row["subject"] for row in ordinary["lines"]))
        post_voucher_plan(self.store, ordinary)
        invoice = self.store.list_invoices()[0]
        self.assertFalse(invoice["deductible"])

        settings = self.store.get_settings()
        settings["tax"]["input_vat_deductible"] = True
        self.store.save_settings(settings)
        special_text = (
            "购买办公用品，价税合计113元，税额13元，取得增值税专用发票，"
            "发票号码12345679"
        )
        special = build_voucher_plan(
            special_text,
            self.match("5602 管理费用-办公费"),
            tax_context={"input_vat_deductible": True},
        )
        self.assertTrue(any("2221" in row["subject"] for row in special["lines"]))
        class EnterpriseTaxProxy:
            def get_settings(self):
                return {"company": {"name": "测试企业"}, "tax": {
                    "input_vat_deductible": True,
                }}

            def post_invoice_vouchers(self, entries):
                entry = entries[0]
                self.last_entry = entry
                return [{
                    "lines": entry["lines"],
                    "invoice": entry["invoice"],
                }]

        proxy = EnterpriseTaxProxy()
        posted = post_voucher_plan(proxy, special)
        self.assertEqual(len(posted), 3)
        self.assertTrue(proxy.last_entry["invoice"]["deductible"])

    def test_edited_plan_is_rejected_before_any_storage_call(self):
        plan = build_voucher_plan(
            "软件服务收入8000元，客户未付款，发票号12345678，其中税额80元",
            self.match("5001 主营业务收入"),
        )
        plan["amount"] = 9000.0
        with self.assertRaisesRegex(ValueError, "预览后被修改"):
            post_voucher_plan(self.store, plan)
        self.assertEqual(self.store.list_vouchers(), [])
        self.assertEqual(self.store.list_invoices(), [])

    def test_no_invoice_request_is_atomic_and_rejects_same_id_different_payload(self):
        first = build_voucher_plan(
            "支付办公费300元",
            self.match("5602 管理费用-办公费", request_id="operation-001"),
        )
        added = post_voucher_plan(self.store, first)
        replay = post_voucher_plan(self.store, first)
        self.assertEqual(
            {row["voucher_no"] for row in added},
            {row["voucher_no"] for row in replay},
        )
        second = build_voucher_plan(
            "支付办公费500元",
            self.match("5602 管理费用-办公费", request_id="operation-001"),
        )
        self.assertNotEqual(_plan_payload_digest(first), _plan_payload_digest(second))
        with self.assertRaisesRegex(ValueError, "内容不一致"):
            post_voucher_plan(self.store, second)
        self.assertEqual(len(self.store.list_vouchers()), 2)

    def test_identical_descriptions_get_distinct_independent_request_ids(self):
        first = build_voucher_plan(
            "支付办公费100元",
            self.match("5602 管理费用-办公费"),
        )
        second = build_voucher_plan(
            "支付办公费100元",
            self.match("5602 管理费用-办公费"),
        )
        self.assertNotEqual(first["request_id"], second["request_id"])
        post_voucher_plan(self.store, first)
        post_voucher_plan(self.store, second)
        self.assertEqual(len({row["voucher_no"] for row in self.store.list_vouchers()}), 2)


class Round7SemanticTests(unittest.TestCase):
    def _matcher(self, records, categories, reply="[]"):
        temp = tempfile.TemporaryDirectory(prefix="round7-semantic-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for record in records:
            record.setdefault("reviewed", True)
            record.setdefault("layer2", [])
            record.setdefault("layer3", [])
        (root / "vocab.json").write_text(
            json.dumps(records, ensure_ascii=False), encoding="utf-8"
        )
        if not categories:
            categories = {
                "测试分类": {
                    "tags": ["测试"],
                    "subjects": ["5602 管理费用-办公费"],
                },
            }
        (root / "categories.json").write_text(
            json.dumps({"categories": categories}, ensure_ascii=False),
            encoding="utf-8",
        )
        runner = type("Runner", (), {
            "complete": lambda *_a, **_k: {"text": reply},
        })()
        return SemanticMatcher(
            runner, root / "vocab.json", root / "categories.json"
        ), root

    def test_review_status_is_an_explicit_allow_list(self):
        rows = []
        for index, status in enumerate((
            "approved", " approved ", "APPROVED", "rejected ",
            "pending_review", "", None, "unknown",
        ), start=1):
            rows.append({
                "id": index, "input": f"词{index}",
                "subject": "5602 管理费用-办公费",
                "subject_code": "5602", "subject_detail": "办公费",
                "layer2": [], "layer3": [], "reviewed": True,
                "review_status": status,
            })
        historical = copy.deepcopy(rows[0])
        historical.pop("review_status")
        historical["id"] = 99
        rows.append(historical)
        matcher, _root = self._matcher(rows, {})
        approved = [row["id"] for row in matcher._approved_records(rows)]
        self.assertEqual(approved, [1, 2, 3, 99])
        self.assertTrue(generator._generation_trusted(rows[0]))
        self.assertFalse(generator._generation_trusted(rows[3]))

    def test_default_catalog_entry_drops_unknown_codes(self):
        records = [
            {"id": 1, "input": "有效词", "subject": "5602 管理费用-办公费",
             "subject_code": "5602", "subject_detail": "办公费"},
            {"id": 2, "input": "无效词", "subject": "9999 未登记科目",
             "subject_code": "9999", "subject_detail": ""},
        ]
        matcher, _root = self._matcher(records, {})
        self.assertEqual([r["subject_code"] for r in matcher.vocab_library], ["5602"])
        self.assertEqual(matcher.match_rules("无效词"), [])
        with self.assertRaisesRegex(SemanticModelError, "没有已审核记录"):
            self._matcher([records[1]], {})

    def test_only_first_match_still_blocks_multi_business_without_punctuation(self):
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
            "购买打印纸200元，同时支付临时搬运款3000元",
            "购买打印纸含税金额300元；购买打印纸200元",
            "购买打印纸300元购买签字笔200元",
        ):
            self.assertEqual(matcher.match_rules(text), [], text)
            rows = matcher.match_exact(text)
            self.assertTrue(rows)
            self.assertFalse(rows[0]["posting_eligible"])
            with self.assertRaises(ValueError):
                build_voucher_plan(text, rows[0])

    def test_negative_disambiguation_keeps_independent_amount_business(self):
        records = [
            {"id": 1, "input": "设备", "layer2": ["固定资产"],
             "subject": "1601 固定资产", "subject_code": "1601",
             "subject_detail": "", "negative": ["固定资产折旧"]},
            {"id": 2, "input": "固定资产折旧",
             "subject": "1602 累计折旧", "subject_code": "1602",
             "subject_detail": ""},
        ]
        matcher, _root = self._matcher(records, {})
        text = "购买设备3000元并计提固定资产折旧200元"
        codes = {row["record"]["subject_code"] for row in matcher.match_exact(text)}
        self.assertEqual(codes, {"1601", "1602"})
        self.assertEqual(matcher.match_rules(text), [])

    def test_pure_retrieval_l3_and_forced_l1_are_not_posting_eligible(self):
        records = [{
            "id": 1, "input": "正式业务词",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "layer3": ["临时口语"],
        }]
        matcher, _root = self._matcher(records, {
            "办公": {"tags": ["办公"], "subjects": ["5602 管理费用-办公费"]},
        })
        row = matcher.match_exact("临时口语300元")[0]
        self.assertFalse(row["posting_eligible"])
        with self.assertRaisesRegex(ValueError, "入账资格"):
            build_voucher_plan("临时口语300元", row)

    def test_hidden_detail_and_reversed_fields_are_rejected(self):
        subjects = [
            "5602 管理费用",
            "5602 管理费用-办公费",
            "5602 管理费用-差旅费",
        ]
        records = []
        for index, subject in enumerate(subjects, start=1):
            detail = subject.split("-", 1)[1] if "-" in subject else ""
            records.append({
                "id": index, "input": subject, "subject": subject,
                "subject_code": "5602", "subject_detail": detail,
            })
        hidden_reply = json.dumps([{
            "category": "日常费用", "subject": "5602 管理费用-差旅费",
            "rule_basis": "出差业务", "reason": "差旅支出",
        }], ensure_ascii=False)
        matcher, _root = self._matcher(records, {
            "日常费用": {"tags": ["日常开支"], "subjects": subjects},
        }, hidden_reply)
        self.assertEqual(matcher.match_with_ai("出差业务"), [])

        swap_reply = json.dumps([{
            "category": "5602 管理费用-办公费", "subject": "办公费",
            "rule_basis": "购买打印纸", "reason": "办公耗材",
        }], ensure_ascii=False)
        swapped, _root2 = self._matcher([{
            "id": 1, "input": "打印纸",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
        }], {
            "办公费": {
                "tags": ["打印纸"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }, swap_reply)
        self.assertEqual(swapped.match_with_ai("购买打印纸"), [])

    def test_bridge_forces_review_without_tag_index(self):
        matcher, _root = self._matcher([{
            "id": 1, "input": "平台净额",
            "subject": "1012 其他货币资金-平台待结算款",
            "subject_code": "1012", "subject_detail": "平台待结算款",
        }], {
            "平台净额结算拆分": {
                "manual_review": True,
                "tags": ["净到账"],
                "subjects": ["1012 其他货币资金-平台待结算款"],
                "review_message": "请按结算单拆分",
            },
        })
        rows = matcher.match_semantic_bridge("平台货款到账，净到账800元")
        self.assertTrue(rows)
        self.assertTrue(all(row["manual_review_required"] for row in rows))
        with self.assertRaisesRegex(ValueError, "拆分"):
            build_voucher_plan("平台货款到账，净到账800元", rows[0])

    def test_reload_rejects_ordinary_invalidation_and_trigger_shape_change(self):
        records = [{
            "id": 1, "input": "办公费",
            "subject": "5602 管理费用-办公费",
            "subject_code": "5602", "subject_detail": "办公费",
            "reviewed": True,
        }]
        categories = {"categories": {
            "办公支出": {
                "tags": ["办公费"],
                "subjects": ["5602 管理费用-办公费"],
            },
            "平台净额结算拆分": {
                "manual_review": True,
                "tags": ["净到账"],
                "subjects": ["5602 管理费用-办公费"],
            },
        }}
        matcher, root = self._matcher(records, categories["categories"])
        before = matcher.semantic_categories
        broken = copy.deepcopy(categories)
        broken["categories"]["办公支出"]["subjects"] = ["9999 不存在科目"]
        (root / "categories.json").write_text(
            json.dumps(broken, ensure_ascii=False), encoding="utf-8"
        )
        with self.assertRaises(SemanticModelError):
            matcher.reload()
        self.assertIs(matcher.semantic_categories, before)
        changed_tag = copy.deepcopy(categories)
        changed_tag["categories"]["平台净额结算拆分"]["tags"] = ["净-到账"]
        (root / "categories.json").write_text(
            json.dumps(changed_tag, ensure_ascii=False), encoding="utf-8"
        )
        with self.assertRaises(SemanticModelError):
            matcher.reload()
        self.assertIs(matcher.semantic_categories, before)

    def test_whitelisted_term_cannot_add_unapproved_route(self):
        catalog = load_account_catalog(REPO / "account_catalog_small_enterprise.json")
        accounts = account_index(catalog)
        records = [
            {"id": 1, "input": "管理费用词", "subject_code": "5602",
             "subject_detail": "办公费", "layer3": ["管理费用"],
             "reviewed": True},
            {"id": 2, "input": "银行词", "subject_code": "1002",
             "subject_detail": "", "layer3": ["管理费用"],
             "reviewed": True},
        ]
        report = generator.quality_report(
            records, {}, {}, [], [], generator.Owner(), accounts
        )
        self.assertIn("管理费用", report["unapproved_ambiguous_routes"])

    def test_resume_reuses_verified_batches_and_snapshot_binds_catalog(self):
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
            candidate_root = root / "candidates"
            calls = {"n": 0}
            original_write_batch = generator.write_batch
            lightweight_eval = {
                "samples": 2500, "strict_samples": 2400,
                "contract_samples": 86, "forbid_autopick_samples": 86,
                "accuracy": 1.0, "subject_accuracy": 1.0,
                "contract_accuracy": 1.0, "unsafe_autopick": 0,
                "wrong_autopick": 0, "autopick_samples": 1000,
                "autopick_precision": 1.0,
                "duplicate_contract_conflicts": 0,
                "misconfig_rate": 0.0, "no_match_rate": 0.0,
            }

            def counted_write_batch(*args, **kwargs):
                calls["n"] += 1
                return original_write_batch(*args, **kwargs)

            with patch.object(generator, "VOCAB_PATH", vocab), \
                    patch.object(generator, "CATEGORY_PATH", semantic), \
                    patch.object(generator, "EVAL_PATH", evaluation), \
                    patch.object(generator, "CANDIDATE_ROOT", candidate_root), \
                    patch.object(generator, "BATCH_DIR",
                                 candidate_root / "work" / "vocab_batches"), \
                    patch.object(generator, "STATE_PATH",
                                 candidate_root / "work" / "vocab_v2.state.json"), \
                    patch.object(generator, "write_batch",
                                 side_effect=counted_write_batch), \
                    patch("tools.eval_vocab.evaluate",
                          return_value=lightweight_eval):
                first = generator.generate()
                first_writes = calls["n"]
                calls["n"] = 0
                second = generator.generate(resume=True)
                parent_manifest = json.loads(
                    (
                        Path(second["report"]["candidate_snapshot"]["path"])
                        / "manifest.json"
                    ).read_text(encoding="utf-8")
                )
                refreshed = generator.refresh_eval_only()
                refreshed_manifest = json.loads(
                    (
                        Path(refreshed["candidate_snapshot"]["path"])
                        / "manifest.json"
                    ).read_text(encoding="utf-8")
                )
                self.assertEqual(
                    refreshed_manifest.get("parent_run_id"),
                    parent_manifest.get("run_id"),
                )
                self.assertEqual(
                    refreshed_manifest.get("batch_hashes"),
                    parent_manifest.get("batch_hashes"),
                )
                pointer = candidate_root / "current.json"
                pointer.write_text(
                    json.dumps({"directory": "missing", "manifest_sha256": "bad"}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(RuntimeError, "局部刷新|不可用"):
                    generator.refresh_disambiguation_only()
            self.assertGreater(first_writes, 0)
            self.assertEqual(calls["n"], 0)
            self.assertTrue(second["report"]["quality_ok"])
            snapshot = Path(first["report"]["candidate_snapshot"]["path"])
            manifest = json.loads(
                (snapshot / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertIn(
                "account_catalog_small_enterprise.json", manifest["artifacts"]
            )
            category_payload = json.loads(
                (snapshot / "semantic_categories_candidate.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                category_payload["metadata"]["catalog_sha256"],
                manifest["catalog_sha256"],
            )
            self.assertTrue(category_payload["metadata"]["vocab_sha256"])


class Round7PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="round7-policy-")
        self.root = Path(self.temp.name)
        self.ledger = Ledger(self.root / "ledger.db", device="round7")
        seed_builtin_rules(self.ledger, SETTINGS)
        self.store = PolicyPackStore(self.ledger)

    def tearDown(self):
        self.ledger.close()
        self.temp.cleanup()

    def test_multilevel_exact_rollback_succeeds_and_independent_change_blocks(self):
        for pack_id, version, effective, rate in (
            ("pack-a", "2027.1", "2027-01-01", "1/100"),
            ("pack-b", "2027.2", "2027-02-01", "2/100"),
            ("pack-c", "2027.3", "2027-03-01", "3/100"),
        ):
            candidate = self.store.propose(
                _pack(pack_id, version, effective, rate)
            )
            self.assertTrue(candidate["valid"], candidate["errors"])
            self.store.confirm(candidate["id"])
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-c")
        self.store.reverse_application("pack-c")
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-b")
        self.store.reverse_application("pack-b")
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-a")
        self.assertEqual(self.store.get_pack("pack-b")["status"], "ROLLED_BACK")

        # A later independent status change must not be overwritten by rollback.
        self.ledger.db.execute(
            "UPDATE rules SET status='REJECTED' "
            "WHERE rule_id='vat-levy' AND pack_id='builtin-v1'"
        )
        self.ledger.db.commit()
        with self.assertRaisesRegex(PackError, "独立修改|禁止用旧快照"):
            self.store.reverse_application("pack-a")

    def test_threshold_contract_is_strict_across_entrances(self):
        for bad in (True, "4000000", 10_000_000_001):
            pack = _pack("pack-threshold", "2027.4", "2027-01-01")
            pack["rules"] = [{
                "rule_id": "cit-small-micro", "kind": "THRESHOLD",
                "body": {"threshold": bad, "unit": "元"},
            }]
            self.assertFalse(self.store.validate(pack).ok, bad)
            self.assertFalse(validate_candidate(pack) == [], bad)
        duplicate = _pack("pack-dup", "2027.5", "2027-01-01")
        duplicate["rules"] = [
            {"rule_id": "vat-levy", "kind": "THRESHOLD",
             "body": {"threshold": 100000, "unit": "元", "period": "按月"}},
            {"rule_id": "vat-levy", "kind": "THRESHOLD",
             "body": {"threshold": 300000, "unit": "元", "period": "按季"}},
        ]
        self.assertFalse(self.store.validate(duplicate).ok)

    def test_model_dates_are_bound_to_source_and_ambiguous_regions_fail(self):
        text = (
            "财政部 税务总局公告2026年第15号，2025年12月20日发布："
            "自2027年1月1日起增值税征收率减按1%，执行至2027年12月31日。"
        )
        model_pack = _pack("pack-model", "2027.1", "2025-12-20", "1/100")
        model_pack["basis"][0]["doc_no"] = "财政部 税务总局公告2026年第15号"
        model_pack["basis"][0]["date"] = "2025-12-20"
        model_pack["effective_to"] = ""
        candidate = build_candidate(text, llm={"pack": model_pack})
        self.assertEqual(candidate["pack"]["effective_from"], "2027-01-01")
        self.assertEqual(candidate["pack"]["effective_to"], "2028-01-01")

        ambiguous = (
            "财政部 税务总局公告2026年第14号，2026年1月1日发布："
            "增值税征收率由3%减按1%，城建税附加率市区7%，县城5%。"
        )
        parsed = parse_policy_text(ambiguous)
        candidate = build_candidate(ambiguous)
        self.assertFalse(any(
            rule["rule_id"] == "surtax-levy"
            for rule in candidate["pack"]["rules"]
        ))
        self.assertTrue(
            any("多个不同税率" in error for error in candidate["errors"])
            or not candidate["errors"]
        )
        self.assertTrue(parsed["rate_entries"])

    def test_public_projection_never_commits_caller_transaction(self):
        temp = tempfile.TemporaryDirectory(prefix="round7-proj-")
        self.addCleanup(temp.cleanup)
        store = FinanceDataStore(
            Path(temp.name) / "small",
            "enterprise", "小企业会计", "小企业会计准则",
        )
        self.addCleanup(store.close)
        self.ledger.db.execute(
            "INSERT INTO schema_meta(key,value) VALUES('caller_marker','1')"
        )
        self.assertTrue(self.ledger.db.in_transaction)
        with self.assertRaises(PackError):
            self.store.propose(_pack("pack-tx", "2027.6", "2027-01-01"))
        with self.assertRaises(LedgerError):
            self.ledger.append_event(
                "ADJUSTMENT", "2027-01-01", {"marker": "must-not-commit"}
            )
        with self.assertRaisesRegex(CloudUpdateError, "禁止.*外部投影"):
            sync_tax_settings_projection(self.ledger, store, on="2027-01-01")
        self.assertTrue(self.ledger.db.in_transaction)
        self.ledger.db.rollback()
        self.assertIsNone(
            self.ledger.db.execute(
                "SELECT value FROM schema_meta WHERE key='caller_marker'"
            ).fetchone()
        )

    def test_concurrent_import_never_overwrites_committed_pack(self):
        other = Ledger(self.root / "ledger.db", device="round7-other")
        try:
            seed_builtin_rules(other, SETTINGS)
            first = _pack("pack-race", "2027.7", "2027-01-01", "1/100")
            second = _pack("pack-race", "2027.7", "2027-01-01", "2/100")
            stores = (self.store, PolicyPackStore(other))
            barrier = threading.Barrier(2)
            outcomes = []

            def run(store, pack):
                barrier.wait()
                try:
                    store.import_pack(pack)
                    outcomes.append("ok")
                except Exception as exc:
                    outcomes.append(type(exc).__name__)

            threads = [
                threading.Thread(target=run, args=(stores[0], first)),
                threading.Thread(target=run, args=(stores[1], second)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(sorted(outcomes), ["PackError", "ok"])
            saved = self.store.export_pack("pack-race")
            self.assertIn(saved["sha256"], {pack_sha256(first), pack_sha256(second)})
            self.assertEqual(
                saved["sha256"], pack_sha256({
                    k: saved[k] for k in (
                        "pack_id", "version", "issued_at", "effective_from",
                        "effective_to", "basis", "rules",
                    )
                })
            )
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
