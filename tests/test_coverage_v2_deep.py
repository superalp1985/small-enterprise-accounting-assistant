"""Depth tests for release-critical error and recovery branches.

These tests exercise real validation, replay, migration and projection code
paths that are easy to miss in happy-path lifecycle suites.
"""
from __future__ import annotations

import io
import hashlib
import json
import sqlite3
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import policy_cloud as pc
import policy_pack as pp
import sync_pack
import tax_rules as tr
import v2_projection as proj
from events import EventEngine, TemplateError, _bal_index, _eval_expr, _jsonable
from ledger import Ledger, LedgerError, _recorded
from migrate_v1_v2 import _stable_invoice_doc_key, event_type_for, money_minor


def _base_pack(**overrides):
    pack = {
        "pack_id": "pack-depth",
        "version": "2027.1",
        "issued_at": "2026-12-01",
        "effective_from": "2027-01-01",
        "basis": [{
            "doc_no": "财政部 税务总局公告2023年第19号",
            "title": "小规模纳税人减免增值税",
            "date": "2023-08-02",
        }],
        "rules": [{
            "rule_id": "vat-levy",
            "kind": "TAX_RATE",
            "effective_from": "2027-01-01",
            "body": {"rate": "1/100", "note": "减按1%"},
        }],
    }
    pack.update(overrides)
    return pack


class PolicyCloudDepthTests(unittest.TestCase):
    def test_parser_loose_doc_no_units_regions_and_conflicts(self):
        self.assertEqual(pc._nearest_tax("增值税3%", 0, 4), "vat-levy")
        self.assertEqual(pc._tax_for_rate("增值税额按7%计征，增值税征收率1%", 20, 21),
                         "vat-levy")
        loose = pc.parse_policy_text(
            "国家税务总局公告2026第7号 2026年1月1日："
            "小规模纳税人按季销售额30万元以下免征增值税。"
        )
        self.assertEqual(loose["doc_no"], "公告2026年第7号")
        self.assertEqual(loose["threshold_entries"][0]["value"], 300000.0)
        missing_date = pc.parse_policy_text("财政部 税务总局公告2026年第8号 增值税1%。")
        self.assertIn("缺发文日", missing_date["errors"])
        mismatch = pc.parse_policy_text(
            "财政部 税务总局公告2026年第9号 2026年1月1日：销售额300人。"
        )
        self.assertTrue(any("不匹配" in item for item in mismatch["errors"]))
        region = pc.parse_policy_text(
            "财政部 税务总局公告2026年第10号 2026年1月1日："
            "城建税附加率7%，县城5%。"
        )
        self.assertEqual([row["tax"] for row in region["rate_entries"]],
                         ["surtax-levy", "surtax-levy"])

    def test_parser_and_rule_compiler_edge_semantics(self):
        manual = {
            "source_text": "增值税征收率1%",
            "taxes": ["vat-levy"],
            "rates": {"1%": Fraction(1, 100)},
            "rate_entries": [],
            "rate_markers": [],
            "threshold_entries": [],
        }
        rules = pc.rules_from_text(manual)
        self.assertEqual(rules[0]["body"]["rate"], "1/100")

        threshold = pc.parse_policy_text(
            "财政部 税务总局公告2026年第21号 2026年1月1日发布："
            "小规模纳税人按季销售额30万元以下免征增值税。"
        )
        threshold_rules = pc.rules_from_text(threshold)
        self.assertEqual(threshold_rules[0]["body"]["period"], "按季")
        self.assertEqual(threshold_rules[0]["body"]["threshold"], 300000.0)

        no_exempt = pc.parse_policy_text(
            "财政部 税务总局公告2026年第22号 2026年1月1日发布："
            "小规模纳税人销售额30万元。"
        )
        pc.rules_from_text(no_exempt)
        self.assertTrue(any("免征" in item for item in no_exempt["errors"]))

        mixed = pc.parse_policy_text(
            "财政部 税务总局公告2026年第23号 2026年1月1日发布："
            "增值税征收率1%，销售额30万元免征增值税。"
        )
        pc.rules_from_text(mixed)
        self.assertTrue(any("人工拆分" in item for item in mixed["errors"]))

        already_adjusted = pc.parse_policy_text(
            "财政部 税务总局公告2026年第24号 2026年1月1日发布："
            "增值税征收率调整为1%，之后调整为2%。"
        )
        self.assertFalse([
            row for row in pc.rules_from_text(already_adjusted)
            if row["rule_id"] == "vat-levy"
        ])
        self.assertTrue(any("多个不同税率" in item or "同一调整语义" in item
                            for item in already_adjusted["errors"]))

        manual_thresholds = {
            "source_text": "小型微利企业",
            "taxes": ["cit-small-micro"],
            "rates": {},
            "thresholds": {"年应纳税所得额元": 3000000.0},
            "threshold_entries": [],
            "rate_entries": [],
        }
        cit = pc.rules_from_text(manual_thresholds)
        self.assertEqual(cit[0]["body"]["threshold"], 3000000.0)

    def test_validator_and_normalizer_edge_paths(self):
        self.assertTrue(pc._valid_date("2026-02-30") is False)
        bad = _base_pack(
            effective_from="bad",
            effective_to="also-bad",
            basis=[None, {
                "doc_no": "财政部 税务总局公告2020年第1号",
                "date": "bad-date",
                "expires": "bad-expires",
            }],
            rules=[None, {
                "rule_id": "vat-levy",
                "kind": "TAX_RATE",
                "effective_from": "bad-rule-start",
                "effective_to": "bad-rule-end",
                "body": {"rate": "1/100"},
            }],
        )
        errors = pc.validate_candidate(bad)
        self.assertTrue(any("日期非法" in item for item in errors))
        self.assertTrue(any("basis[0] 不是对象" in item for item in errors))
        self.assertTrue(any("rules[0] 不是对象" in item for item in errors))
        self.assertTrue(any("有效期非法" in item for item in errors))
        old_year = _base_pack(
            issued_at="2026-01-01",
            effective_from="2026-02-01",
            basis=[{
                "doc_no": "财政部 税务总局公告2010年第1号",
                "date": "2010-01-01",
            }],
        )
        self.assertTrue(any("文号年份过早" in item
                            for item in pc.validate_candidate(old_year)))

        empty_window = _base_pack(
            issued_at="2026-01-01",
            effective_from="2026-02-01",
            effective_to="2026-02-02",
            rules=[{
                "rule_id": "vat-levy",
                "kind": "TAX_RATE",
                "effective_from": "2026-02-02",
                "effective_to": "2026-02-02",
                "body": {"rate": "1/100"},
            }],
        )
        self.assertTrue(any("有效窗口为空" in item
                            for item in pc.validate_candidate(empty_window)))

        normalized = pc._normalize_pack({}, {
            "date": "", "effective_from": "", "expires": "",
        }, source="test")
        self.assertEqual(normalized["issued_at"], "")
        self.assertNotIn("effective_to", normalized)
        self.assertTrue(normalized["pack_id"])
        self.assertEqual(normalized["version"], "draft")

        normalized = pc._normalize_pack({
            "basis": [],
            "rules": [
                None,
                {"rule_id": "vat-levy", "kind": "TAX_RATE",
                 "body": {"rate": "bad%"}},
                {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
                 "body": {"threshold": True, "unit": "万元"}},
                {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
                 "body": {"threshold": 3, "unit": "亿元"}},
            ],
            "effective_to": "  ",
        }, {
            "date": "2026-01-01", "expires": "not-a-date",
        }, source="test")
        self.assertIsNone(normalized["rules"][0])
        self.assertEqual(normalized["rules"][2]["body"]["threshold"], True)
        self.assertEqual(normalized["rules"][3]["body"]["threshold"], 300000000.0)
        self.assertEqual(normalized["effective_to"], "  ")
        blank_expiry = pc._normalize_pack(
            {"basis": [], "rules": [], "effective_to": "  "},
            {"date": "2026-01-01", "expires": ""},
            source="test",
        )
        self.assertNotIn("effective_to", blank_expiry)

    def test_llm_response_failures_and_cli(self):
        class Resp:
            def __init__(self, body):
                self.body = json.dumps(body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self.body

        with patch.object(pc.urllib.request, "urlopen",
                          return_value=Resp({"choices": [], "model": "m"})):
            out = pc.llm_candidate("增值税1%")
        self.assertIn("error", out)
        with patch.object(pc.urllib.request, "urlopen",
                          side_effect=ValueError("bad response")):
            out = pc.llm_candidate("增值税1%")
        self.assertIn("ValueError", out["error"])
        with patch.object(pc.urllib.request, "urlopen", return_value=Resp({
            "choices": [{"message": {"content": "not json"}}],
        })):
            out = pc.llm_candidate("增值税1%", api_key="secret")
        self.assertIn("不是合法 JSON", out["error"])
        self.assertIsNone(pc._extract_json("{broken"))
        self.assertIsNone(pc._extract_json("[1,2]"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "policy.txt"
            source.write_text(
                "财政部 税务总局公告2026年第30号 2026年1月1日发布："
                "增值税小规模纳税人征收率1%。",
                encoding="utf-8",
            )
            code = pc.main([
                "--file", str(source), "--no-llm",
                "--ledger", str(root / "ledger.sqlite"),
            ])
            self.assertEqual(code, 0)


class PolicyPackDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.led = Ledger(self.root / "policy.sqlite", device="P")
        self.addCleanup(self.led.close)
        self.store = pp.PolicyPackStore(self.led)

    def test_validation_reports_all_schema_and_date_failures(self):
        self.assertIsNone(pp._fraction_text(None))
        self.assertIsNone(pp._fraction_text("bad%"))
        self.assertIsNone(pp._fraction_text(object()))
        self.assertIsNone(pp._fraction_value(None))
        self.assertIsNone(pp._fraction_value(""))
        self.assertEqual(pp._fraction_text(0.01), "1/100")
        self.assertFalse(pp._valid_iso_date("2026-1-1"))
        self.assertFalse(pp._valid_iso_date("2026-02-30"))

        pack = _base_pack(effective_from="bad", effective_to="bad")
        pack["basis"] = [None, {"doc_no": "", "date": ""}]
        pack["rules"] = [
            None,
            {"rule_id": "", "kind": "NOPE", "body": {}},
            {"rule_id": "vat-levy", "kind": "TAX_RATE",
             "effective_from": "bad", "effective_to": "bad",
             "body": {"rate": "2/1", "unexpected": "x"}},
            {"rule_id": "cit-small-micro", "kind": "THRESHOLD",
             "effective_to": "2026-01-01",
             "body": {"threshold": -1, "unit": "万元", "bad": []}},
            {"rule_id": "map-x", "kind": "SUBJECT_MAP",
             "body": {"sub": {"left": "9999"}}},
        ]
        result = self.store.validate(pack)
        self.assertFalse(result.ok)
        self.assertTrue(any("effective_from 日期非法" in e for e in result.errors))
        self.assertTrue(any("effective_to 日期非法" in e for e in result.errors))
        self.assertTrue(any("basis[0] 不是对象" in e for e in result.errors))
        self.assertTrue(any("不允许携带税率字段" in e for e in result.errors) is False)
        self.assertTrue(any("税率须在 0–1" in e for e in result.errors))
        self.assertTrue(any("阈值须在" in e for e in result.errors))
        self.assertTrue(any("9999" in e for e in result.errors))

        duplicate = _base_pack()
        duplicate["rules"].append(dict(duplicate["rules"][0]))
        dup_result = self.store.validate(duplicate)
        self.assertTrue(any("rule_id 重复" in e for e in dup_result.errors))

        threshold = _base_pack()
        threshold["rules"] = [{
            "rule_id": "surtax-levy", "kind": "THRESHOLD",
            "body": {"threshold": 100, "unit": "元", "period": "按月", "extra": 1},
        }]
        threshold_result = self.store.validate(threshold)
        self.assertTrue(any("仅 VAT THRESHOLD" in e for e in threshold_result.errors))

    def test_direct_effective_body_guards(self):
        with self.assertRaisesRegex(pp.PackError, "类型不兼容"):
            pp._validate_effective_body(
                "vat-levy", "REPORT_FORMULA", {}, incoming={}
            )
        with self.assertRaisesRegex(pp.PackError, "未授权字段"):
            pp._validate_effective_body(
                "vat-levy", "TAX_RATE", {}, incoming={"unexpected": 1}
            )
        with self.assertRaisesRegex(pp.PackError, "不得携带税率字段"):
            pp._validate_effective_body(
                "unclassified", "THRESHOLD",
                {"rate": "1/100"}, incoming={"rate": "1/100"},
            )
        with self.assertRaisesRegex(pp.PackError, "不在允许范围"):
            pp._validate_effective_body(
                "vat-levy", "TAX_RATE", {"rate": "9/10"}, incoming={"rate": "9/10"}
            )
        with self.assertRaisesRegex(pp.PackError, "unit 非法"):
            pp._validate_effective_body(
                "vat-levy", "THRESHOLD",
                {"threshold": 100, "unit": "万元", "period": "按月"},
                incoming={"threshold": 100, "unit": "万元", "period": "按月"},
            )
        with self.assertRaisesRegex(pp.PackError, "必须是数字"):
            pp._validate_effective_body(
                "custom", "QUALIFICATION",
                {"taxable_income_threshold": "bad"},
                incoming={},
            )
        with self.assertRaisesRegex(pp.PackError, "非负有限数"):
            pp._validate_effective_body(
                "custom", "QUALIFICATION",
                {"monthly_exemption_threshold": -1},
                incoming={},
            )

    def test_store_failure_transactions_and_missing_records(self):
        self.assertIsNone(self.store.get_pack(""))
        self.assertEqual(self.store.active_pack(), None)
        with self.assertRaisesRegex(pp.PackError, "候选不存在"):
            self.store.confirm("missing")
        imported = self.store.import_pack(_base_pack())
        with self.assertRaisesRegex(pp.PackError, "当前没有生效"):
            self.store.rollback(imported)
        with self.assertRaisesRegex(pp.PackError, "政策包不存在"):
            self.store.rollback("missing")
        with self.assertRaisesRegex(pp.PackError, "政策包不存在"):
            self.store.apply("missing")
        with self.assertRaisesRegex(pp.PackError, "政策包不存在"):
            self.store.reverse_application("missing")

        with self.assertRaisesRegex(pp.PackError, "commit=False"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                self.store.propose(_base_pack())
            finally:
                self.led.db.rollback()

        with self.assertRaisesRegex(pp.PackError, "commit=False"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                self.store.import_pack(_base_pack())
            finally:
                self.led.db.rollback()

        with self.assertRaisesRegex(pp.PackError, "不能嵌套执行独立政策回滚"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                self.store.rollback("missing")
            finally:
                self.led.db.rollback()

        failed = self.store.propose(_base_pack(), extra_errors=["云端诊断"])
        self.assertIn("云端诊断", failed["errors"])
        with self.assertRaisesRegex(pp.PackError, "校验未过"):
            self.store.confirm(failed["id"])
        self.assertTrue(self.store.audit(limit=10, pack_id=failed["pack_id"]))
        rejected = self.store.reject(failed["id"], reason="测试驳回")
        self.assertEqual(rejected["state"], "REJECTED")
        with self.assertRaisesRegex(pp.PackError, "状态非法"):
            self.store.reject(failed["id"])

        with self.assertRaisesRegex(pp.PackError, "commit=False"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                self.store.reverse_application(
                    failed["pack_id"], expected_rules=[],
                )
            finally:
                self.led.db.rollback()


class EventsDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.led = Ledger(self.root / "events.sqlite", device="E")
        self.addCleanup(self.led.close)
        self.eng = EventEngine(self.led)

    def test_coercion_json_lines_and_registration_edges(self):
        self.assertEqual(_jsonable(object()).split()[0], "<object")
        self.assertEqual(_jsonable(Fraction(1, 2)), "1/2")
        self.assertIsNone(_bal_index({"legs": [{"sub": "1002"}]}))
        self.assertEqual(_bal_index({"legs": [{"bal": True}]}), 0)
        self.assertEqual(_eval_expr("1+2", {}, "X", 0), Fraction(3))
        with self.assertRaisesRegex(TemplateError, "缺少表达式"):
            _eval_expr(None, {}, "X", 0)
        with self.assertRaisesRegex(TemplateError, "求值失败"):
            _eval_expr("1/0", {}, "X", 0)
        with self.assertRaisesRegex(TemplateError, "不是数"):
            _eval_expr("'x'", {}, "X", 0)

        self.assertEqual(self.eng._coerce_value("X", "v", "qty", 2), Fraction(2))
        with self.assertRaisesRegex(TemplateError, "数量非法"):
            self.eng._coerce_value("X", "v", "qty", True)
        with self.assertRaisesRegex(TemplateError, "不能为空"):
            self.eng._coerce_value("X", "v", "text", "  ")
        self.assertEqual(self.eng._coerce_value("X", "v", "json", '{"a":1}'), {"a": 1})
        with self.assertRaisesRegex(TemplateError, "合法 JSON"):
            self.eng._coerce_value("X", "v", "json", "{bad")
        with self.assertRaisesRegex(TemplateError, "必须是对象"):
            self.eng._coerce_value("X", "v", "json", "[]")
        with self.assertRaisesRegex(TemplateError, "必须是借贷行列表"):
            self.eng._coerce_value("X", "v", "lines", [])
        with self.assertRaisesRegex(TemplateError, "方向非法"):
            self.eng._coerce_value("X", "v", "lines", [
                {"sub": "1002", "side": "X", "amount": "1.00"},
            ])
        with self.assertRaisesRegex(TemplateError, "金额非法"):
            self.eng._coerce_value("X", "v", "lines", [
                {"sub": "1002", "side": "D", "amount": "bad"},
            ])
        with self.assertRaisesRegex(TemplateError, "未知参数类型"):
            self.eng._coerce_value("X", "v", "mystery", 1)
        with self.assertRaisesRegex(TemplateError, "缺少 code"):
            self.eng.register_custom({"name": "x", "legs": []})
        self.assertEqual(self.eng.register_custom({
            "code": "CUSTOM_META", "name": "带说明",
            "accounts": ["1002"],
            "params": {"amount": "money"},
            "legs": [
                {"sub": "5602", "side": "D", "expr": "amount"},
                {"sub": "1002", "side": "C", "expr": "amount"},
            ],
        }), "CUSTOM_META")
        with self.assertRaisesRegex(TemplateError, "腿方向非法"):
            self.eng.register_custom({
                "code": "CUSTOM_SIDE", "name": "坏方向",
                "params": {"amount": "money"},
                "legs": [{"sub": "5602", "side": "X", "expr": "amount"}],
            })
        with self.assertRaisesRegex(TemplateError, "只能有一条平衡腿"):
            self.eng.register_custom({
                "code": "CUSTOM_BAL", "name": "双平衡",
                "params": {"amount": "money"},
                "legs": [
                    {"sub": "5602", "side": "D", "bal": True},
                    {"sub": "1002", "side": "C", "bal": True},
                ],
            })
        tmpl = self.eng.template("CUSTOM_META")
        with self.assertRaisesRegex(TemplateError, "无法解析"):
            self.eng._static_legs("X", {
                "legs": [{"sub": "9999", "side": "D", "expr": "1"}],
            }, {}, [], "2026-01-01")

    def test_close_negative_branches_and_errors(self):
        with self.assertRaisesRegex(TemplateError, "没有需要结转"):
            self.eng._period_close_legs("2099-01")
        self.eng.post("ADJUSTMENT", {"lines": [
            {"sub": "5001", "side": "D", "amount": "100.00"},
            {"sub": "1002", "side": "C", "amount": "100.00"},
            {"sub": "1002", "side": "D", "amount": "200.00"},
            {"sub": "5602", "side": "C", "amount": "200.00"},
        ]}, occurred_at="2026-01-15")
        close = self.eng._period_close_legs("2026-01")
        self.assertTrue(any(leg.account == "5001" and leg.side == "C" for leg in close))
        self.assertTrue(any(leg.account == "5602" and leg.side == "D" for leg in close))
        self.eng.post("PERIOD_CLOSE", {"period": "2026-01"},
                      occurred_at="2026-01-31")
        year = self.eng._year_close_legs("2026-01")
        self.assertEqual({(leg.account, leg.side) for leg in year},
                         {("3104", "C"), ("3103", "D")})
        zero_led = Ledger(self.root / "zero-close.sqlite", device="Z")
        self.addCleanup(zero_led.close)
        zero_eng = EventEngine(zero_led)
        with self.assertRaisesRegex(TemplateError, "本年利润为零"):
            zero_eng._year_close_legs("2099-01")

    def test_reversal_guard_paths_and_post_guards(self):
        with self.assertRaisesRegex(TemplateError, "冲销比例非法"):
            self.eng._reversal_legs("V", "not-a-ratio")
        with self.assertRaisesRegex(TemplateError, "0 到 1"):
            self.eng._reversal_legs("V", "0")
        with self.assertRaisesRegex(TemplateError, "原凭证不存在"):
            self.eng._reversal_legs("missing", "1")
        draft = self.eng.post(
            "BANK_FEE",
            {"date": "2026-02-01", "note": "草稿", "amount": "10.00"},
            occurred_at="2026-02-01", status="DRAFT",
        )
        with self.assertRaisesRegex(TemplateError, "尚未正式过账"):
            self.eng._reversal_legs(self.eng.voucher_of(draft), "1")
        self.led.add_voucher("EMPTY-POSTED", "2026-02-02", "test")
        with self.assertRaisesRegex(TemplateError, "没有分录"):
            self.eng._reversal_legs("EMPTY-POSTED", "1")

        eid = self.eng.post(
            "BANK_FEE",
            {"date": "2026-02-03", "note": "正式", "amount": "10.00"},
            occurred_at="2026-02-03",
        )
        voucher = self.eng.voucher_of(eid)
        self.eng.post("REVERSAL", {"original_voucher": voucher, "ratio": "1"},
                      occurred_at="2026-02-04")
        with self.assertRaisesRegex(TemplateError, "已无可冲销余额"):
            self.eng._reversal_legs(voucher, "1")

        with self.assertRaisesRegex(TemplateError, "未提交事务"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                self.eng.post(
                    "BANK_FEE",
                    {"date": "2026-02-05", "note": "事务", "amount": "1.00"},
                    occurred_at="2026-02-05",
                )
            finally:
                self.led.db.rollback()

        with self.led.db:
            self.led.db.execute(
                "INSERT OR REPLACE INTO periods(period,status) VALUES('2026-03','CLOSED')"
            )
        with self.assertRaisesRegex(TemplateError, "已归档"):
            self.eng.post(
                "BANK_FEE",
                {"date": "2026-03-01", "note": "归档", "amount": "1.00"},
                occurred_at="2026-03-01",
            )
        self.led.db.execute("INSERT OR IGNORE INTO voucher_sequence(period,last_number) "
                            "VALUES('2026-04',0)")
        self.led.db.commit()
        self.led.add_voucher("V-2026-04-0001", "2026-04-01", "test")
        self.assertEqual(self.eng._next_voucher_no("2026-04"), "V-2026-04-0002")

        with patch.object(self.eng, "add_difference", side_effect=RuntimeError("disk")):
            self.eng.post("VAT_ACCRUAL", {
                "date": "2026-05-01", "period": "2026-05",
                "levy_rate": "1/3", "exempt": False,
                "note": "舍入", "amount": "100.00",
            }, occurred_at="2026-05-01")


class LedgerAndMigrationDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.led = Ledger(self.root / "ledger.sqlite", device="L")
        self.addCleanup(self.led.close)

    def test_date_helpers_money_and_migration_classifiers(self):
        from datetime import date, datetime
        self.assertEqual(_recorded(date(2026, 1, 2)), "2026-01-02")
        self.assertEqual(_recorded(datetime(2026, 1, 2, 3, 4, 5)),
                         "2026-01-02T03:04:05")
        self.assertEqual(_recorded("raw"), "raw")
        self.assertEqual(money_minor(2), 200)
        self.assertEqual(_stable_invoice_doc_key({"id": "i", "invoice_code": "c",
                                                  "invoice_no": "n"}),
                         "id:i|c|n")
        self.assertEqual(_stable_invoice_doc_key({"invoice_code": "c",
                                                  "invoice_no": "n"}),
                         "invoice:c|n")
        self.assertTrue(_stable_invoice_doc_key({"amount": 1}).startswith("content:"))
        self.assertEqual(event_type_for("manual", []), "ADJUSTMENT")
        self.assertEqual(event_type_for("", [
            {"subject_code": "1401", "debit": 10, "credit": 0},
            {"subject_code": "4001", "debit": 0, "credit": 10},
        ]), "PRODUCTION_COMPLETE")
        self.assertEqual(event_type_for("", [
            {"subject_code": "5401", "debit": 10, "credit": 0},
            {"subject_code": "1401", "debit": 0, "credit": 10},
        ]), "CUSTOM")
        self.assertEqual(event_type_for("", [
            {"subject_code": "4001", "debit": 10, "credit": 0},
            {"subject_code": "1401", "debit": 0, "credit": 10},
        ]), "PRODUCTION_ISSUE")
        self.assertEqual(event_type_for("", [
            {"subject_code": "5001", "debit": 10, "credit": 0},
            {"subject_code": "1002", "debit": 0, "credit": 10},
        ]), "CUSTOM")
        self.assertEqual(event_type_for("bank", [
            {"subject_code": "1002", "debit": 10, "credit": 0},
            {"subject_code": "1122", "debit": 0, "credit": 10},
        ]), "BANK_RECEIPT")
        self.assertEqual(event_type_for("invoice", []), "SALE_INVOICED")
        self.assertEqual(event_type_for("natural_language", [
            {"subject_code": "1122", "debit": 10, "credit": 0},
            {"subject_code": "5001", "debit": 0, "credit": 10,
             "description": "未开票收入"},
        ]), "SALE_UNINVOICED")
        self.assertEqual(event_type_for("", [
            {"subject_code": "1401", "debit": 10, "credit": 0},
            {"subject_code": "2202", "debit": 0, "credit": 10},
        ]), "PURCHASE_INVOICED")

    def test_ledger_duplicate_missing_and_tamper_invariants(self):
        with self.assertRaisesRegex(LedgerError, "凭证号已存在"):
            self.led.add_voucher("V1", "2026-01-01", "test")
            self.led.add_voucher("V1", "2026-01-01", "test")
        eid = self.led.append_event("ADJUSTMENT", "2026-01-02",
                                    {"note": "原始"}, status="POSTED")
        self.assertIn("事件不存在", self.led._post_violations("missing", "V1")[0])
        self.assertIn("凭证不存在", self.led._post_violations(
            eid, "NO-VOUCHER")[0])
        self.led.add_voucher("V2", "2026-01-02", "test")
        pid = self.led.add_posting("V2", 1, "1002", "D", 100, eid)
        self.led.add_posting("V2", 2, "1002", "C", 100, eid)
        with self.assertRaisesRegex(LedgerError, "凭证不存在"):
            self.led.post_event(eid, "NO-VOUCHER")
        self.led.register_event_types([{
            "code": "X", "name": "X", "builtin": False,
            "template": {"params": {}, "legs": []},
        }])
        self.assertEqual(self.led.event_type("X")["code"], "X")

        tampered = self.led.append_event("ADJUSTMENT", "2026-01-03",
                                         {"note": "将被篡改"}, status="DRAFT")
        with self.led.db:
            self.led.db.execute("DROP TRIGGER IF EXISTS events_content_immutable")
            self.led.db.execute(
                "UPDATE events SET payload_json='{broken' WHERE event_id=?",
                (tampered,),
            )
        bad = self.led.invariants()
        self.assertTrue(any("载荷不是有效 JSON" in item for item in bad))
        self.led.db.execute(
            "UPDATE events SET payload_json='{}', payload_sha256=? WHERE event_id=?",
            (hashlib.sha256(b"{}").hexdigest(), tampered),
        )
        self.led.db.commit()
        self.assertTrue(any("事件哈希不符" in item for item in self.led.invariants()))

        self.assertIn("unexplained_minor", self.led.trace_posting(pid))
        self.assertIn("unexplained_minor", self.led.trace_artifact("0" * 64))


class ProjectionAndTaxDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.led = Ledger(self.root / "projection.sqlite", device="R")
        self.addCleanup(self.led.close)

    def test_projection_resilient_helpers(self):
        with self.led.db:
            self.led.db.executemany(
                "INSERT INTO documents(doc_id,doc_type,doc_key,facts_json) "
                "VALUES(?,?,?,?)",
                [
                    ("d1", "SETTINGS", "bad", "{broken"),
                    ("d2", "SETTINGS", "scalar", "123"),
                    ("d3", "BANK_TXN", "b2", json.dumps({
                        "date": "2026-01-01", "direction": "收款",
                        "amount": "bad", "summary": "测试",
                    })),
                    ("d4", "SETTINGS", "settings", json.dumps({
                        "policy_sources": [{"doc_no": "A"}],
                    })),
                ],
            )
            self.led.db.execute(
                "INSERT INTO policy_packs(pack_id,version,sha256,effective_from,"
                "basis_json,rules_json,status) VALUES(?,?,?,?,?,?,?)",
                ("p1", "1", "s", "2026-01-01", json.dumps([
                    None, {"doc_no": ""}, {"doc_no": "B", "title": "政策"}
                ]), "[]", "ACTIVE"),
            )
            self.led.db.execute(
                "INSERT INTO legal_references(reference_id,doc_no,title,url,"
                "issued_at,effective_from,version,status,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("r1", "C", "法规", "https://example.test", "2026-01-01",
                 "2026-01-01", "1", "ACTIVE", "2026-01-01"),
            )
        rows = proj._docs_by_type(self.led.db, "SETTINGS")
        self.assertEqual(len(rows), 2)
        self.assertEqual(proj._payload(sqlite3.Row(
            {"payload_json": "{bad"}
        ) if False else type("R", (), {"__getitem__": lambda s, k: "{bad"})()), {})
        stats = proj.project_v1_docs(self.led, self.root / "out")
        self.assertGreaterEqual(stats["bank_txns"], 1)
        settings = json.loads((self.root / "out" / "settings.json")
                              .read_text(encoding="utf-8"))
        self.assertTrue(settings["policy_sources"])

        with self.led.db:
            self.led.db.execute(
                "INSERT INTO events(event_id,device_id,seq,type,occurred_at,"
                "recorded_at,status,payload_json,payload_sha256,prev_hash,hash) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("e-open", "R", 99, "OPENING_BALANCE", "2026-01-01",
                 "2026-01-01T00:00:00", "POSTED",
                 json.dumps({"params": {"lines": [
                     {"account": "1002", "side": "D", "amount": "12.34"}
                 ]}}), "x", "y", "z"),
            )
        opening = proj._opening_rows_from_events(self.led.db, proj.load_catalog())
        self.assertTrue(any(row["debit_balance"] == 12.34 for row in opening))

        raw = sqlite3.connect(":memory:")
        self.addCleanup(raw.close)
        raw.row_factory = sqlite3.Row
        self.assertEqual(proj._policy_sources(raw), [])
        raw.execute(
            "CREATE TABLE policy_packs(pack_id TEXT,version TEXT,"
            "effective_from TEXT,status TEXT,basis_json TEXT)"
        )
        raw.execute(
            "CREATE TABLE legal_references(reference_id TEXT,doc_no TEXT,"
            "title TEXT,issued_at TEXT,expires TEXT,url TEXT,version TEXT,"
            "effective_from TEXT,status TEXT)"
        )
        raw.execute(
            "INSERT INTO policy_packs VALUES(?,?,?,?,?)",
            ("p", "1", "2026-01-01", "ACTIVE",
             json.dumps([{"doc_no": ""}, {"doc_no": "D"}]))
        )
        raw.execute(
            "INSERT INTO legal_references VALUES(?,?,?,?,?,?,?,?,?)",
            ("r", "", "t", "", "", "", "1", "", "ACTIVE")
        )
        self.assertEqual([x["doc_no"] for x in proj._policy_sources(raw)], ["D"])

    def test_tax_rule_error_and_transaction_paths(self):
        self.assertEqual(tr._rule_body_from_settings("vat", {})["rate"], 0.01)
        self.led.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "commit=False"):
                tr.seed_builtin_rules(self.led, {}, commit=True)
            with self.assertRaisesRegex(ValueError, "commit=False"):
                tr.propose_rule(self.led, "vat", {}, "2026-01-01")
        finally:
            self.led.db.rollback()

        seed = {
            "tax": {
                "vat_rate": 0.01, "surcharge_rate": 0.06, "cit_rate": 0.05,
                "vat_monthly_exemption_threshold": 100000.0,
                "vat_quarterly_exemption_threshold": 300000.0,
                "vat_filing_frequency": "按季",
                "stamp_duty_rates": {"买卖合同": 0.0003},
            },
            "accounting": {"opening_date": "2026-01-01"},
        }
        tr.seed_builtin_rules(self.led, seed, effective_from="2026-01-01")
        with self.assertRaisesRegex(ValueError, "数值非法"):
            tr.propose_rule(
                self.led, "vat", {"rate": True}, "2026-07-01",
            )
        bad_window = tr.propose_rule(
            self.led, "surtax", {"rate": 0.07}, "2027-01-01",
            effective_to="2027-01-01",
        )
        with self.assertRaisesRegex(ValueError, "有效窗口为空"):
            tr.activate_rule(self.led, "surtax-levy", bad_window)

        future = tr.propose_rule(
            self.led, "surtax", {"rate": 0.09}, "2027-06-01",
        )
        tr.activate_rule(self.led, "surtax-levy", future)
        next_version = self.led.db.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM rules "
            "WHERE rule_id='surtax-levy'"
        ).fetchone()[0]
        with self.led.db:
            self.led.db.execute(
                "INSERT INTO rules(rule_id,version,kind,effective_from,status,"
                "body_json,pack_id) VALUES(?,?,?,?,?,?,?)",
                ("surtax-levy", next_version, "surtax", "2026-06-01",
                 tr.STATUS_PENDING, json.dumps({"rate": 0.08}), None),
            )
            self.led.db.execute(
                "INSERT INTO pending_rule_base(rule_id,version,baseline,"
                "explicit_body_json) VALUES(?,?,?,?)",
                ("surtax-levy", next_version, "null", "{}"),
            )
        with self.assertRaisesRegex(ValueError, "禁止倒序插入"):
            tr.activate_rule(self.led, "surtax-levy", next_version)
        bad_date = tr.propose_rule(
            self.led, "surtax", {"rate": 0.08}, "bad-date",
        )
        with self.assertRaisesRegex(ValueError, "生效日非法"):
            tr.activate_rule(self.led, "surtax-levy", bad_date)

        cit_id = tr.RULE_ID_BY_KIND["cit"]
        pending = tr.propose_rule(
            self.led, "cit", {"rate": 0.04}, "2027-01-01",
        )
        self.led.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(ValueError, "commit=False"):
                tr.activate_rule(self.led, cit_id, pending)
            with self.assertRaisesRegex(ValueError, "commit=False"):
                tr.reject_rule(self.led, cit_id, pending)
        finally:
            self.led.db.rollback()
        tr.reject_rule(self.led, cit_id, pending)
        with self.assertRaisesRegex(ValueError, "不是待审状态"):
            tr.reject_rule(self.led, cit_id, pending)

        self.led.db.execute(
            "UPDATE rules SET body_json='{bad' WHERE rule_id='stamp-duty-rates'"
        )
        self.led.db.commit()
        self.assertIn({}, [row["body"] for row in tr.active_rules(self.led,
                                                                   "stamp_duty")])

        class Store:
            def get_settings(self):
                return {"tax": {"vat_rate": 0.03}}

        fallback = tr._settings_for_seed(
            self.root / "missing" / "ledger.sqlite", str(self.root / "s.json")
        )
        self.assertIn("tax", fallback)
        fallback2 = tr._settings_for_seed(
            self.root / "missing" / "ledger.sqlite", None
        )
        self.assertIn("tax", fallback2)


class SyncPackDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.led = Ledger(self.root / "sync.sqlite", device="S")
        self.addCleanup(self.led.close)
        self.eng = EventEngine(self.led)

    def test_payload_spec_errors_and_nonconflict_helpers(self):
        self.assertEqual(sync_pack._pack_json(self.led, "missing"),
                         {"pack_id": "missing"})
        with self.assertRaisesRegex(TemplateError, "载荷缺"):
            sync_pack._posting_specs_from_payload(
                self.led, {"event_id": "e"}, {}, self.eng
            )
        row = {
            "event_id": "e", "device_id": "S", "seq": 1,
            "type": "ADJUSTMENT", "occurred_at": "2026-01-01",
            "recorded_at": "2026-01-01T00:00:00", "status": "POSTED",
            "payload_json": "{}", "payload_sha256": "x",
            "prev_hash": "GENESIS", "hash": "y",
        }
        self.assertIn("事件身份不完整",
                      sync_pack._valid_event_row({**row, "device_id": ""}))
        self.assertIn("来源序号必须为正整数",
                      sync_pack._valid_event_row({**row, "seq": 0}))
        self.assertIn("事件状态非法",
                      sync_pack._valid_event_row({**row, "status": "BAD"}))
        self.assertIn("业务日期非法",
                      sync_pack._valid_event_row({**row, "occurred_at": "bad"}))
        self.assertIn("事件链路字段不完整",
                      sync_pack._valid_event_row({**row, "seq": "bad"}))
        self.assertIn("payload_json", " ".join(sync_pack._valid_event_row(
            {**row, "payload_json": "not-json"}
        )))
        self.assertIn("payload_sha256 不符",
                      sync_pack._valid_event_row({**row, "payload_json": "{}"}))
        self.assertEqual(sync_pack._replay_summary(self.led, "missing"),
                         {"event_id": "missing", "voucher_no": "",
                          "replayed": False})
        with self.assertRaisesRegex(ValueError, "不能嵌套裁决"):
            self.led.db.execute("BEGIN IMMEDIATE")
            try:
                sync_pack.resolve_conflict(self.led, "missing")
            finally:
                self.led.db.rollback()


if __name__ == "__main__":
    unittest.main()
