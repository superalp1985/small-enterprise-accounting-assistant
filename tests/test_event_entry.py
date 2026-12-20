"""test_event_entry.py — 事件录入控制器（M3.5）与事件中心面板渲染（M3.6）。

表单模型、校验、预览、过账、自定义事件、CLI 全覆盖；
GUI 只测与 Tk 无关的链路渲染部分。
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from event_entry import (FIELD_LABELS, EventEntryController, money_text,   # noqa: E402
                         main as event_entry_main)
from events import TemplateError                                            # noqa: E402
from ledger import Ledger                                                   # noqa: E402


class FieldSpecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.led = Ledger(Path(self.tmp.name) / "entry.db", device="t")
        self.ctl = EventEntryController(self.led)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def test_money_text(self):
        self.assertEqual(money_text(0), "0.00")
        self.assertEqual(money_text(1), "0.01")
        self.assertEqual(money_text(12345), "123.45")
        self.assertEqual(money_text(-5), "-0.05")
        self.assertEqual(money_text(100000000), "1000000.00")

    def test_catalog_has_94_builtin_types(self):
        rows = self.ctl.catalog()
        self.assertEqual(len(rows), 94)
        self.assertEqual(len({r["code"] for r in rows}), 94)
        for r in rows:
            self.assertIn("group", r)
            self.assertTrue(r["builtin"])

    def test_groups_include_all_17(self):
        groups = self.ctl.groups()
        self.assertEqual(len(groups), 17)
        self.assertIn("税", groups)
        self.assertIn("兜底", groups)

    def test_field_specs_of_bank_receipt(self):
        specs = self.ctl.field_specs("BANK_RECEIPT")
        self.assertEqual([s.name for s in specs], ["amount", "date", "note", "counterparty"])
        self.assertEqual([s.kind for s in specs], ["money", "date", "text", "text"])
        self.assertEqual(specs[0].label, "金额（元）")
        self.assertEqual(specs[1].label, "日期")
        self.assertTrue(all(s.required for s in specs))
        self.assertEqual([s.as_dict()["name"] for s in specs][0], "amount")

    def test_defaults_include_every_field_for_every_type(self):
        bad = []
        for code in self.ctl.eng.all_codes():
            params = self.ctl.defaults(code)
            expected = set(self.ctl.type_info(code)["param_kinds"])
            if set(params) != expected:
                bad.append((code, expected - set(params)))
        self.assertEqual(bad, [], bad[:5])

    def test_account_field_has_choices(self):
        # 找一个带 account 参数的类型
        code = next(c for c in self.ctl.eng.all_codes()
                    if "account" in self.ctl.type_info(c)["param_kinds"].values())
        spec = [s for s in self.ctl.field_specs(code) if s.kind == "account"][0]
        self.assertTrue(spec.choices)
        self.assertTrue(spec.choices[0][:4].isdigit())

    def test_label_fallback_to_param_name(self):
        self.assertEqual(FIELD_LABELS.get("amount"), "金额（元）")
        self.assertNotIn("no_such_param", FIELD_LABELS)

    def test_type_info_custom(self):
        self.ctl.register_custom("MY_EVENT", "我的事件",
                                 {"amount": "money", "date": "date"},
                                 [{"sub": "1002", "side": "D", "expr": "amount"},
                                  {"sub": "1122", "side": "C", "expr": "amount"}])
        info = self.ctl.type_info("MY_EVENT")
        self.assertFalse(info["builtin"])
        self.assertEqual(info["group"], "自定义")
        self.assertEqual(info["leg_count"], 2)
        self.assertIn("自定义", self.ctl.groups())


class ValidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.led = Ledger(Path(self.tmp.name) / "v.db", device="t")
        self.ctl = EventEntryController(self.led)
        self.params = self.ctl.defaults("BANK_RECEIPT")
        self.params.update({"amount": "1000.00", "note": "收款",
                            "counterparty": "甲公司", "date": "2026-12-05"})

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def test_valid(self):
        self.assertEqual(self.ctl.validate("BANK_RECEIPT", self.params), {})

    def test_empty_amount(self):
        p = dict(self.params, amount="")
        self.assertIn("amount", self.ctl.validate("BANK_RECEIPT", p))

    def test_zero_money_is_rejected_before_template_rendering(self):
        p = dict(self.params, amount="0.00")
        errors = self.ctl.validate("BANK_RECEIPT", p)
        self.assertEqual(errors.get("amount"), "金额必须大于0")

    def test_optional_platform_settlement_components_may_be_zero(self):
        p = self.ctl.defaults("PLATFORM_SETTLEMENT")
        p.update({
            "gross": "1000.00", "commission": "50.00", "fee": "0.00",
            "deposit": "0.00", "refund": "0.00", "tax": "10.00",
            "platform": "抖音", "note": "抖音订单结算",
        })
        self.assertEqual(self.ctl.validate("PLATFORM_SETTLEMENT", p), {})

    def test_additive_money_component_cannot_be_negative(self):
        p = self.ctl.defaults("PLATFORM_SETTLEMENT")
        p.update({
            "gross": "1000.00", "commission": "50.00", "fee": "-1.00",
            "deposit": "0.00", "refund": "0.00", "tax": "10.00",
            "platform": "抖音", "note": "抖音订单结算",
        })
        self.assertIn("fee", self.ctl.validate("PLATFORM_SETTLEMENT", p))

    def test_bad_money(self):
        p = dict(self.params, amount="一千")
        self.assertIn("amount", self.ctl.validate("BANK_RECEIPT", p))

    def test_missing_param(self):
        p = dict(self.params)
        p.pop("counterparty")
        errors = self.ctl.validate("BANK_RECEIPT", p)
        self.assertEqual(errors["counterparty"], "未填写")

    def test_bad_account(self):
        code = next(c for c in self.ctl.eng.all_codes()
                    if "account" in self.ctl.type_info(c)["param_kinds"].values())
        kinds = self.ctl.type_info(code)["param_kinds"]
        p = self.ctl.defaults(code)
        for name, kind in kinds.items():
            if kind == "account":
                p[name] = "9999"
        errors = self.ctl.validate(code, p)
        self.assertTrue(any(errors.values()), errors)

    def test_account_choice_label_is_accepted_and_normalized(self):
        p = self.ctl.defaults("BANK_TRANSFER")
        p.update({
            "amount": "100.00", "date": "2026-12-05", "note": "平台提现",
            "amount_from": "1012 其他货币资金",
            "amount_to": "1002 银行存款",
        })
        self.assertEqual(self.ctl.validate("BANK_TRANSFER", p), {})
        normalized = self.ctl.autofill("BANK_TRANSFER", p)
        self.assertEqual(normalized["amount_from"], "1012")
        self.assertEqual(normalized["amount_to"], "1002")
        view = self.ctl.preview("BANK_TRANSFER", p, occurred_at="2026-12-05")
        self.assertTrue(view["balanced"])
        self.assertEqual(
            [leg["account"] for leg in view["legs"]], ["1002", "1012"]
        )

    def test_bad_lines_json(self):
        code = "OPENING_BALANCE"
        p = self.ctl.defaults(code)
        p["lines"] = "[not json"
        self.assertIn("lines", self.ctl.validate(code, p))
        p["lines"] = "[]"
        self.assertIn("lines", self.ctl.validate(code, p))
        p["lines"] = '[{"sub": "1002", "side": "D", "amount": "1"}]'
        self.assertNotIn("lines", self.ctl.validate(code, p))

    def test_bad_json_object(self):
        code = "CUSTOM"
        p = self.ctl.defaults(code)
        p["values"] = "[1,2]"
        self.assertIn("values", self.ctl.validate(code, p))

    def test_bad_rate(self):
        code = "SALE_INVOICED"
        p = self.ctl.defaults(code)
        p["tax_rate"] = "abc"
        self.assertIn("tax_rate", self.ctl.validate(code, p))


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.led = Ledger(Path(self.tmp.name) / "p.db", device="t")
        self.ctl = EventEntryController(self.led)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def _bank(self, amount="1000.00"):
        p = {"amount": amount, "date": "2026-12-05", "note": "客户回款",
             "counterparty": "甲公司"}
        return self.ctl.preview("BANK_RECEIPT", p, occurred_at="2026-12-05")

    def test_balanced_two_legs(self):
        view = self._bank()
        self.assertTrue(view["balanced"])
        self.assertEqual(view["debit_total"], "1000.00")
        self.assertEqual(view["credit_total"], "1000.00")
        sides = [(l["account"], l["side_code"]) for l in view["legs"]]
        self.assertEqual(sides, [("1002", "D"), ("1122", "C")])
        self.assertEqual(view["legs"][0]["account_name"], "银行存款")
        self.assertEqual(view["name"], "银行收款")
        self.assertEqual(view["period"], "2026-12")

    def test_tax_split_preview(self):
        p = {"amount": "10000.00", "date": "2026-12-05", "note": "销售",
             "tax_rate": "0.13", "buyer": "乙公司", "invoice_no": "INV-1"}
        view = self.ctl.preview("SALE_INVOICED", p, occurred_at="2026-12-05")
        self.assertTrue(view["balanced"])
        self.assertEqual(len(view["legs"]), 3)
        self.assertIn("2221", [l["account"] for l in view["legs"]])

    def test_balance_leg_flagged(self):
        p = self.ctl.defaults("VAT_ACCRUAL")
        p.update({"amount": "10000.00", "levy_rate": "0.03", "exempt": False,
                  "period": "2026-12", "note": "12月增值税"})
        view = self.ctl.preview("VAT_ACCRUAL", p, occurred_at="2026-12-31")
        self.assertEqual(view["legs"][0]["amount"], "300.00")   # 10000 × 3%
        self.assertTrue(view["balanced"])
        self.assertTrue(any(l["bal"] for l in view["legs"]))

    def test_invalid_params_raise(self):
        with self.assertRaises(TemplateError):
            self.ctl.preview("BANK_RECEIPT", {"amount": "x"}, occurred_at="2026-12-05")


class SubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.led = Ledger(Path(self.tmp.name) / "s.db", device="submit")
        self.ctl = EventEntryController(self.led)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def _params(self, amount="1000.00"):
        return {"amount": amount, "date": "2026-12-05", "note": "客户回款",
                "counterparty": "甲公司"}

    def test_submit_creates_voucher_postings_allocations(self):
        result = self.ctl.submit("BANK_RECEIPT", self._params(),
                                 occurred_at="2026-12-05", memo="12月收款")
        self.assertTrue(result["event_id"])
        self.assertTrue(result["voucher_no"].startswith("V-2026-"))
        self.assertEqual(result["period"], "2026-12")
        self.assertEqual(result["type"], "银行收款")
        postings = self.led.db.execute(
            "SELECT * FROM postings WHERE event_id=?", (result["event_id"],)).fetchall()
        self.assertEqual(len(postings), 2)
        allocs = self.led.db.execute(
            "SELECT * FROM allocations WHERE event_id=?", (result["event_id"],)).fetchall()
        self.assertEqual(len(allocs), 2)
        event = self.led.db.execute(
            "SELECT status FROM events WHERE event_id=?", (result["event_id"],)).fetchone()
        self.assertEqual(event["status"], "POSTED")

    def test_submit_validates_first(self):
        with self.assertRaises(TemplateError):
            self.ctl.submit("BANK_RECEIPT", {"amount": ""}, occurred_at="2026-12-05")

    def test_submit_draft(self):
        result = self.ctl.submit("BANK_RECEIPT", self._params(),
                                 occurred_at="2026-12-05", status="DRAFT")
        event = self.led.db.execute(
            "SELECT status FROM events WHERE event_id=?", (result["event_id"],)).fetchone()
        self.assertEqual(event["status"], "DRAFT")

    def test_recent_lists_submitted_event(self):
        result = self.ctl.submit("BANK_RECEIPT", self._params("250.00"),
                                 occurred_at="2026-12-05")
        rows = self.ctl.recent(limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_id"], result["event_id"])
        self.assertEqual(rows[0]["voucher_no"], result["voucher_no"])
        self.assertEqual(rows[0]["name"], "银行收款")
        self.assertEqual(rows[0]["status"], "POSTED")

    def test_trace_after_submit(self):
        from reporting import ReportTracer
        result = self.ctl.submit("BANK_RECEIPT", self._params(),
                                 occurred_at="2026-12-05")
        chain = ReportTracer(self.led).trace_event(result["event_id"])
        self.assertEqual(len(chain["postings"]), 2)
        self.assertEqual(chain["debit_minor"], chain["credit_minor"])
        self.assertIn(result["voucher_no"], chain["voucher_nos"])

    def test_two_submissions_get_separate_vouchers(self):
        a = self.ctl.submit("BANK_RECEIPT", self._params("100.00"), occurred_at="2026-12-05")
        b = self.ctl.submit("BANK_RECEIPT", self._params("200.00"), occurred_at="2026-12-06")
        self.assertNotEqual(a["voucher_no"], b["voucher_no"])
        self.assertEqual(len(self.ctl.recent(limit=10)), 2)

    def test_custom_event_submit(self):
        self.ctl.register_custom("MY_EVENT", "我的事件",
                                 {"amount": "money", "date": "date"},
                                 [{"sub": "1002", "side": "D", "expr": "amount"},
                                  {"sub": "1122", "side": "C", "expr": "amount"}])
        result = self.ctl.submit("MY_EVENT", {"amount": "88.80", "date": "2026-12-09"},
                                 occurred_at="2026-12-09")
        self.assertTrue(result["voucher_no"])
        self.assertEqual(result["type"], "我的事件")

    def test_custom_delete_and_deactivate(self):
        self.ctl.register_custom("TMP_EVENT", "临时", {"amount": "money"},
                                 [{"sub": "1002", "side": "D", "expr": "amount"}])
        self.assertEqual([c["code"] for c in self.ctl.custom_types()], ["TMP_EVENT"])
        self.ctl.set_custom_active("TMP_EVENT", False)
        row = self.led.db.execute(
            "SELECT active FROM event_type_defs WHERE code='TMP_EVENT'").fetchone()
        self.assertEqual(row["active"], 0)
        self.assertEqual(self.ctl.delete_custom("TMP_EVENT"), 1)
        self.assertEqual(self.ctl.delete_custom("TMP_EVENT"), 0)

    def test_differences_queue(self):
        # 分摊尾差会进差异队列（若有）
        rows = self.ctl.open_differences()
        self.assertIsInstance(rows, list)
        for row in rows:
            self.ctl.resolve_difference(row["diff_id"], "RESOLVED", memo="测试处理")
        self.assertEqual(self.ctl.open_differences(), [])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "cli.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = event_entry_main([str(self.db)] + args)
        self.assertEqual(code, 0)
        return buf.getvalue()

    def test_default_summary(self):
        out = json.loads(self._run([]))
        self.assertEqual(out["types"], 94)
        self.assertEqual(len(out["groups"]), 17)

    def test_list(self):
        rows = json.loads(self._run(["--list"]))
        self.assertEqual(len(rows), 94)

    def test_form(self):
        specs = json.loads(self._run(["--form", "BANK_RECEIPT"]))
        self.assertEqual([s["name"] for s in specs],
                         ["amount", "date", "note", "counterparty"])

    def test_preview_and_submit(self):
        view = json.loads(self._run([
            "--preview", "BANK_RECEIPT",
            "--params", json.dumps({"amount": "10.00", "date": "2026-12-01",
                                    "note": "x", "counterparty": "y"})]))
        self.assertTrue(view["balanced"])
        result = json.loads(self._run([
            "--submit", "BANK_RECEIPT", "--date", "2026-12-01",
            "--params", json.dumps({"amount": "10.00", "date": "2026-12-01",
                                    "note": "x", "counterparty": "y"})]))
        self.assertTrue(result["voucher_no"])


class GuiChainTests(unittest.TestCase):
    """事件中心面板里与 Tk 无关的部分。"""

    def test_render_chain(self):
        from modules.event_center_module import _render_chain
        chain = {
            "event": {"event_id": "E1", "type": "BANK_RECEIPT",
                      "occurred_at": "2026-12-05", "status": "POSTED",
                      "payload_json": json.dumps({"amount": "1000.00"}, ensure_ascii=False),
                      "prev_hash": "a" * 64, "hash": "b" * 64},
            "voucher_nos": ["V-2026-0001"],
            "links": [{"from_event": "E0", "to_event": "E1", "link_type": "REVERSES"}],
            "postings": [{"voucher_no": "V-2026-0001", "line_no": 1, "side": "D",
                          "subject_code": "1002", "subject_label": "银行存款",
                          "amount_minor": 100000}],
            "allocations": [{"target_kind": "POSTING", "target_id": "P1",
                             "amount_minor": 100000}],
            "documents": [{"doc_id": "D1", "doc_type": "INVOICE", "doc_key": "INV-1"}],
            "artifacts": [{"artifact_id": "A1", "sha256": "c" * 64}],
            "debit_minor": 100000, "credit_minor": 100000,
        }
        text = _render_chain(chain)
        for needle in ("事件 E1", "银行收款" if False else "BANK_RECEIPT",
                       "V-2026-0001", "1002", "银行存款", "1000.00",
                       "冲销：E0 → E1", "分摊：POSTING→P1", "单据：D1 INVOICE",
                       "原件：A1", "借/贷合计：1000.00 / 1000.00"):
            self.assertIn(needle, text, needle)

    def test_module_constructs(self):
        import tkinter as tk
        from modules.event_center_module import EventCenterModule
        root = tk.Tk()
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                mod = EventCenterModule(root, ledger_db=Path(tmp) / "gui.db")
                mod._connect()
                self.assertIsNotNone(mod.ctl)
                self.assertEqual(len(mod.ctl.catalog()), 94)
                if mod.led is not None:
                    mod.led.close()
                    mod.led = None
                mod.destroy()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
