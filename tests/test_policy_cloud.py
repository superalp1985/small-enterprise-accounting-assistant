"""tests/test_policy_cloud.py — M6 云端政策候选：解析器 + 强校验器 + 降级。

规范验收：负向 ≥ 15 例（缺文号 / 超范围 / 幻觉字段必须被拒）。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import policy_cloud as pc
from policy_pack import PACK_KINDS

GOOD_TEXT = (
    "财政部 税务总局公告2023年第19号 《关于增值税小规模纳税人减免增值税政策的公告》\n"
    "2023年8月2日发布：增值税小规模纳税人适用3%征收率的应税销售收入，"
    "减按1%征收率征收增值税；执行至2027年12月31日。")


def good_pack(**over) -> dict:
    pack = {
        "pack_id": "pack-test",
        "version": "2027.1",
        "issued_at": "2026-12-01",
        "effective_from": "2027-01-01",
        "basis": [{"doc_no": "财政部 税务总局公告2023年第19号", "title": "增值税优惠",
                   "date": "2023-08-02", "expires": "2027-12-31"}],
        "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                   "body": {"rate": "1/100", "note": "减按 1%"},
                   "effective_from": "2027-01-01"}],
        "note": "单测",
        "source": "unit-test",
    }
    pack.update(over)
    return pack


class ParseTests(unittest.TestCase):
    def test_doc_no(self):
        self.assertEqual(pc.parse_policy_text(GOOD_TEXT)["doc_no"],
                         "财政部 税务总局公告2023年第19号")

    def test_title(self):
        self.assertEqual(pc.parse_policy_text(GOOD_TEXT)["title"],
                         "关于增值税小规模纳税人减免增值税政策的公告")

    def test_date(self):
        self.assertEqual(pc.parse_policy_text(GOOD_TEXT)["date"], "2023-08-02")

    def test_expires(self):
        self.assertEqual(pc.parse_policy_text(GOOD_TEXT)["expires"], "2027-12-31")

    def test_rates_are_fractions(self):
        rates = pc.parse_policy_text(GOOD_TEXT)["rates"]
        self.assertEqual(rates["3%"], Fraction(3, 100))
        self.assertEqual(rates["1%"], Fraction(1, 100))

    def test_tax_keyword(self):
        self.assertIn("vat-levy", pc.parse_policy_text(GOOD_TEXT)["taxes"])

    def test_threshold_wan_yuan(self):
        text = "国家税务总局公告2024年第6号 小型微利企业年应纳税所得额不超过300万元的部分，" \
               "减按25%计入应纳税所得额，2024年4月1日发布。"
        parsed = pc.parse_policy_text(text)
        self.assertTrue(any(v == 3_000_000 for v in parsed["thresholds"].values()),
                        parsed["thresholds"])

    def test_empty_text(self):
        self.assertTrue(pc.parse_policy_text("")["errors"])

    def test_missing_doc_no(self):
        parsed = pc.parse_policy_text("2026年5月1日起增值税征收率调整为1%。")
        self.assertTrue(any("文号" in e for e in parsed["errors"]))

    def test_bad_date(self):
        parsed = pc.parse_policy_text("财政部 税务总局公告2026年第3号 2026年13月45日发布，征收率1%。")
        self.assertTrue(any("发文日非法" in e for e in parsed["errors"]))

    def test_mixed_tax_rates_are_assigned_by_clause_not_sorted_globally(self):
        text = (
            "财政部 税务总局公告2026年第8号 2026年1月1日发布："
            "增值税征收率3%，印花税税率0.1%，2026年1月1日起施行。"
        )
        parsed = pc.parse_policy_text(text)
        rules = {row["rule_id"]: row for row in pc.rules_from_text(parsed)}
        self.assertEqual(rules["vat-levy"]["body"]["rate"], "3/100")
        self.assertEqual(rules["stamp-duty-rates"]["body"]["rate"], "1/1000")

    def test_comma_separated_surtax_and_vat_keep_nearest_tax_owner(self):
        text = (
            "财政部 税务总局公告2026年第14号 2026年1月1日发布："
            "城建税附加率7%，增值税征收率1%。"
        )
        parsed = pc.parse_policy_text(text)
        self.assertEqual(
            [(item["raw"], item["tax"]) for item in parsed["rate_entries"]],
            [("7%", "surtax-levy"), ("1%", "vat-levy")],
        )
        rules = {row["rule_id"]: row for row in pc.rules_from_text(parsed)}
        self.assertEqual(rules["surtax-levy"]["body"]["rate"], "7/100")
        self.assertEqual(rules["vat-levy"]["body"]["rate"], "1/100")

    def test_local_degraded_pack_carries_effective_start_and_half_open_expiry(self):
        text = (
            "财政部 税务总局公告2026年第8号，2026年12月1日发布，"
            "自2027年1月1日起增值税征收率减按1%，执行至2027年12月31日。"
        )
        out = pc.build_candidate(text)
        pack = out["pack"]
        self.assertEqual(pack["effective_from"], "2027-01-01")
        self.assertEqual(pack["effective_to"], "2028-01-01")
        self.assertEqual(out["errors"], [])

    def test_multi_clause_discount_and_surtax_rates_keep_correct_owners(self):
        text = (
            "财政部 税务总局公告2026年第13号 2026年1月1日发布："
            "增值税征收率3%减按1%，城市维护建设税及教育费附加按增值税额计征，"
            "附加率7%；小型微利企业年应纳税所得额不超过300万元；"
            "印花税购销合同0.3‰。"
        )
        parsed = pc.parse_policy_text(text)
        self.assertEqual(
            [(item["raw"], item["tax"]) for item in parsed["rate_entries"]],
            [("3%", "vat-levy"), ("1%", "vat-levy"), ("7%", "surtax-levy"),
             ("0.3‰", "stamp-duty-rates")],
        )
        rules = {row["rule_id"]: row for row in pc.rules_from_text(parsed)}
        self.assertEqual(rules["vat-levy"]["body"]["rate"], "1/100")
        self.assertEqual(rules["surtax-levy"]["body"]["rate"], "7/100")
        self.assertEqual(rules["stamp-duty-rates"]["body"]["rate"], "3/10000")
        self.assertEqual(rules["cit-small-micro"]["body"]["threshold"], 3_000_000.0)

    def test_threshold_units_are_canonicalized_to_yuan(self):
        variants = [
            "小型微利企业应纳税所得额300万",
            "小型微利企业应纳税所得额300万元",
            "小型微利企业应纳税所得额3000000元",
        ]
        results = []
        for phrase in variants:
            parsed = pc.parse_policy_text(
                "财政部 税务总局公告2026年第9号 2026年1月1日发布：" + phrase
            )
            results.append(parsed["threshold_entries"][0])
        self.assertEqual({item["value"] for item in results}, {3_000_000.0})
        self.assertEqual({item["unit"] for item in results}, {"元"})
        for phrase in variants:
            parsed = pc.parse_policy_text(
                "财政部 税务总局公告2026年第9号 2026年1月1日发布：" + phrase
            )
            rule = next(
                row for row in pc.rules_from_text(parsed)
                if row["rule_id"] == "cit-small-micro"
            )
            self.assertEqual(rule["body"]["threshold"], 3_000_000.0)
            self.assertEqual(rule["body"]["unit"], "元")

    def test_rate_adjustment_uses_the_new_value(self):
        parsed = pc.parse_policy_text(
            "财政部 税务总局公告2026年第10号 2026年5月1日起"
            "增值税征收率由1%调整为3%。"
        )
        rules = {row["rule_id"]: row for row in pc.rules_from_text(parsed)}
        self.assertEqual(rules["vat-levy"]["body"]["rate"], "3/100")

    def test_cit_rate_does_not_masquerade_as_vat_rate(self):
        parsed = pc.parse_policy_text(
            "财政部 税务总局公告2026年第11号 2026年1月1日发布："
            "企业所得税税率25%。"
        )
        rules = pc.rules_from_text(parsed)
        self.assertFalse(any(row["rule_id"] == "vat-levy" for row in rules))

    def test_threshold_prefers_taxable_income_over_employee_count(self):
        parsed = pc.parse_policy_text(
            "财政部 税务总局公告2026年第12号 2026年1月1日发布："
            "小型微利企业从业人数不超过300人，年应纳税所得额不超过300万元。"
        )
        rule = next(
            row for row in pc.rules_from_text(parsed)
            if row["rule_id"] == "cit-small-micro"
        )
        self.assertEqual(rule["body"]["threshold"], 3_000_000.0)
        self.assertEqual(rule["body"]["unit"], "元")
        self.assertEqual(
            parsed["threshold_entries"][0]["metric"], "从业人数"
        )


class ValidatorTests(unittest.TestCase):
    def assertRejected(self, pack: dict, needle: str):
        errors = pc.validate_candidate(pack)
        self.assertTrue(any(needle in e for e in errors),
                        f"{needle} 未被拒：{errors}")

    def test_good_pack_passes(self):
        self.assertEqual(pc.validate_candidate(good_pack()), [])

    # ---- 负向 1：结构 ----
    def test_not_dict(self):
        self.assertEqual(pc.validate_candidate(["x"]), ["pack 不是对象"])

    def test_missing_pack_id(self):
        self.assertRejected(good_pack(pack_id=""), "pack_id")

    def test_missing_version(self):
        self.assertRejected(good_pack(version=""), "version")

    def test_missing_issued_at(self):
        self.assertRejected(good_pack(issued_at=""), "issued_at")

    def test_missing_effective_from(self):
        self.assertRejected(good_pack(effective_from=""), "effective_from")

    def test_hallucinated_pack_key(self):
        self.assertRejected(good_pack(authority="税务局"), "幻觉字段（pack）")

    # ---- 负向 2：basis ----
    def test_empty_basis(self):
        self.assertRejected(good_pack(basis=[]), "basis 不能为空")

    def test_basis_missing_doc_no(self):
        p = good_pack()
        p["basis"][0]["doc_no"] = ""
        self.assertRejected(p, "缺文号")

    def test_basis_bad_doc_no_format(self):
        p = good_pack()
        p["basis"][0]["doc_no"] = "财税改革文件"
        self.assertRejected(p, "文号格式不对")

    def test_basis_doc_no_out_of_range(self):
        p = good_pack()
        p["basis"][0]["doc_no"] = "财政部 税务总局公告2023年第1200号"
        self.assertRejected(p, "文号序号超范围")

    def test_basis_missing_date(self):
        p = good_pack()
        p["basis"][0]["date"] = ""
        self.assertRejected(p, "缺发文日")

    def test_basis_bad_date(self):
        p = good_pack()
        p["basis"][0]["date"] = "2023-02-30"
        self.assertRejected(p, "发文日非法")

    def test_basis_expires_before_date(self):
        p = good_pack()
        p["basis"][0]["expires"] = "2020-01-01"
        self.assertRejected(p, "有效期早于发文日")

    def test_basis_hallucinated_key(self):
        p = good_pack()
        p["basis"][0]["issuer_extra"] = "x"
        self.assertRejected(p, "幻觉字段（basis[0]）")

    # ---- 负向 3：rules ----
    def test_empty_rules(self):
        self.assertRejected(good_pack(rules=[]), "rules 不能为空")

    def test_unknown_kind(self):
        p = good_pack()
        p["rules"][0]["kind"] = "TAX_RATEZ"
        self.assertRejected(p, "未知 kind")

    def test_unknown_rule_id(self):
        p = good_pack()
        p["rules"][0]["rule_id"] = "vat-levy-2"
        self.assertRejected(p, "未知 rule_id")

    def test_duplicate_rule_id(self):
        p = good_pack()
        p["rules"].append(dict(p["rules"][0]))
        self.assertRejected(p, "rule_id 重复")

    def test_empty_body(self):
        p = good_pack()
        p["rules"][0]["body"] = {}
        self.assertRejected(p, "body 不能为空")

    def test_body_hallucinated_key(self):
        p = good_pack()
        p["rules"][0]["body"]["foo"] = 1
        self.assertRejected(p, "幻觉字段（rules[0].body）")

    def test_rule_hallucinated_key(self):
        p = good_pack()
        p["rules"][0]["priority"] = 1
        self.assertRejected(p, "幻觉字段（rules[0]）")

    # ---- 负向 4：数值范围 ----
    def test_tax_rate_missing(self):
        p = good_pack()
        p["rules"][0]["body"] = {"note": "无 rate"}
        self.assertRejected(p, "缺 rate")

    def test_tax_rate_over_range(self):
        p = good_pack()
        p["rules"][0]["body"] = {"rate": "9/10"}
        self.assertRejected(p, "rate 超上限")

    def test_tax_rate_negative(self):
        p = good_pack()
        p["rules"][0]["body"] = {"rate": "-1/100"}
        self.assertRejected(p, "rate 为负")

    def test_tax_rate_unparsable(self):
        p = good_pack()
        p["rules"][0]["body"] = {"rate": "一点 percent"}
        self.assertRejected(p, "rate 无法解析")

    def test_threshold_missing(self):
        p = good_pack()
        p["rules"][0] = {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
                         "body": {"unit": "万元"}}
        self.assertRejected(p, "缺 threshold")

    def test_threshold_out_of_range(self):
        p = good_pack()
        p["rules"][0] = {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
                         "body": {"threshold": 0}}
        self.assertRejected(p, "threshold 超范围")

    def test_threshold_bad_unit(self):
        p = good_pack()
        p["rules"][0] = {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
                         "body": {"threshold": 300, "unit": "箱"}}
        self.assertRejected(p, "unit 非法")

    def test_executable_threshold_rejects_missing_or_non_yuan_unit(self):
        for body in (
            {"threshold": 3000000},
            {"threshold": 3000000, "unit": "人"},
            {"threshold": 3000000, "unit": "%"},
        ):
            p = good_pack()
            p["rules"][0] = {
                "rule_id": "cit-small-micro", "kind": "THRESHOLD",
                "body": body,
            }
            self.assertRejected(p, "unit 非法")

    def test_policy_window_missing_expires(self):
        p = good_pack()
        p["rules"][0] = {"rule_id": "vat-levy", "kind": "POLICY_WINDOW",
                         "body": {"note": "窗口"}}
        self.assertRejected(p, "POLICY_WINDOW 缺")

    def test_qualification_missing_applies_to(self):
        p = good_pack()
        p["rules"][0] = {"rule_id": "cit-small-micro", "kind": "QUALIFICATION",
                         "body": {"note": ""}}
        self.assertRejected(p, "QUALIFICATION 缺")

    # ---- 负向 5：日期一致性 / 幻觉文号 ----
    def test_pack_effective_before_issued(self):
        self.assertRejected(good_pack(effective_from="2020-01-01"), "包生效日早于发文日")

    def test_rule_effective_before_issued(self):
        p = good_pack()
        p["rules"][0]["effective_from"] = "2020-01-01"
        self.assertRejected(p, "生效日早于发文日")

    def test_rule_to_before_from(self):
        p = good_pack()
        p["rules"][0]["effective_to"] = "2026-01-01"
        self.assertRejected(p, "失效日早于生效日")

    def test_hallucinated_doc_year(self):
        p = good_pack(issued_at="2026-12-01", effective_from="2027-01-01")
        p["basis"][0]["date"] = "2009-01-01"
        self.assertRejected(p, "文号年份过早")

    def test_doc_year_after_issued(self):
        p = good_pack(issued_at="2026-12-01", effective_from="2027-01-01")
        p["basis"][0]["date"] = "2030-01-01"
        self.assertRejected(p, "文号年份晚于发文年份")

    def test_old_doc_no_still_allowed(self):
        p = good_pack(issued_at="2026-12-01", effective_from="2027-01-01")
        p["basis"][0]["date"] = "2023-08-02"
        self.assertEqual(pc.validate_candidate(p), [])

    def test_all_kinds_known(self):
        self.assertEqual(set(PACK_KINDS), {"TAX_RATE", "THRESHOLD", "QUALIFICATION",
                                           "ALLOCATION_RULE", "REPORT_FORMULA",
                                           "SUBJECT_MAP", "POLICY_WINDOW"})


class BuildCandidateTests(unittest.TestCase):
    def test_local_fallback_when_llm_down(self):
        out = pc.build_candidate(GOOD_TEXT, llm={"error": "broker 不可达"},
                                 source="unit")
        self.assertEqual(out["used"], "local")
        self.assertTrue(out["degraded"])
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["pack"]["basis"][0]["doc_no"],
                         "财政部 税务总局公告2023年第19号")

    def test_local_pack_id_is_slug(self):
        out = pc.build_candidate(GOOD_TEXT, llm=None, source="unit")
        self.assertTrue(out["pack"]["pack_id"].startswith("pack-"))
        self.assertIn("2023", out["pack"]["pack_id"])

    def test_llm_pack_accepted(self):
        llm = {"pack": {"pack_id": "", "version": "", "issued_at": "",
                        "effective_from": "",
                        "basis": [{"doc_no": "", "title": "t", "date": ""}],
                        "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                                   "body": {"rate": "1/100"}}]}}
        out = pc.build_candidate(GOOD_TEXT, llm=llm, source="unit")
        self.assertEqual(out["used"], "llm")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["pack"]["basis"][0]["doc_no"],
                         "财政部 税务总局公告2023年第19号")
        self.assertTrue(out["sha256"])

    def test_llm_pack_rejected_falls_back(self):
        llm = {"pack": {"pack_id": "p", "version": "v", "issued_at": "2026-12-01",
                        "effective_from": "2027-01-01",
                        "basis": [{"doc_no": "财政部 税务总局公告2023年第19号",
                                   "date": "2023-08-02"}],
                        "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                                   "body": {"rate": "9/10"}}],
                        "magic": True}}
        out = pc.build_candidate(GOOD_TEXT, llm=llm, source="unit")
        self.assertEqual(out["used"], "local")
        self.assertTrue(any("云端候选被拒" in e for e in out["errors"]), out["errors"])

    def test_rules_from_text_multi_tax(self):
        text = ("财政部 税务总局公告2024年第6号 增值税征收率3%减按1%，"
                "城市维护建设税及教育费附加按增值税额计征，附加率7%；"
                "小型微利企业年应纳税所得额不超过300万元；印花税购销合同0.3‰。"
                "2024年4月1日发布。")
        parsed = pc.parse_policy_text(text)
        rules = pc.rules_from_text(parsed)
        ids = {r["rule_id"] for r in rules}
        self.assertIn("vat-levy", ids)
        self.assertIn("surtax-levy", ids)
        self.assertIn("cit-small-micro", ids)
        self.assertIn("stamp-duty-rates", ids)

    def test_rules_do_not_invent_vat_without_a_vat_keyword(self):
        parsed = pc.parse_policy_text("2026年1月1日起某项收费按5%计征。")
        rules = pc.rules_from_text(parsed)
        self.assertEqual(rules, [])

    def test_extract_json_fenced(self):
        value = pc._extract_json("```json\n{\"a\": 1}\n```")
        self.assertEqual(value, {"a": 1})

    def test_extract_json_plain(self):
        self.assertEqual(pc._extract_json('prefix {"a": [1,2]} suffix'), {"a": [1, 2]})

    def test_extract_json_garbage(self):
        self.assertIsNone(pc._extract_json("没有 JSON 的一段话"))
        self.assertIsNone(pc._extract_json(""))

    def test_llm_candidate_unreachable(self):
        out = pc.llm_candidate("测试", base_url="http://127.0.0.1:1/v1", timeout=1.0)
        self.assertIn("error", out)

    def test_candidate_sha256_stable(self):
        a = pc.build_candidate(GOOD_TEXT, llm=None, source="unit")
        b = pc.build_candidate(GOOD_TEXT, llm=None, source="unit")
        self.assertEqual(a["sha256"], b["sha256"])
        self.assertEqual(len(a["sha256"]), 64)

    def test_cli_local_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.txt"
            path.write_text(GOOD_TEXT, encoding="utf-8")
            rc = pc.main(["--file", str(path), "--no-llm"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
