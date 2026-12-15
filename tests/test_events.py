"""M2 事件中心测试：94 类内置事件 × 正/负用例 + 引擎不变量。

正向用例由 `tests/test_events.py` 在类定义时按事件码动态生成（每类一个方法），
保证「每类事件 ≥ 1 正 1 负」是真实用例数，而不是 subTest 折叠。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from events import EventEngine, Leg, Rendered, TemplateError
from ledger import Ledger

REPO = Path(__file__).resolve().parents[1]


def _flip_side(side: str) -> str:
    return "C" if side == "D" else "D"

# 参数样例：money 用「元」文本，rate 用小数，qty 用整数
DEFAULTS = {
    "amount": "1000.00", "gross": "10000.00", "commission": "500.00", "fee": "60.00",
    "deposit": "200.00", "refund": "100.00", "tax": "800.00", "tax_rate": "0.03",
    "levy_rate": "0.03", "surcharge_rate": "0.12", "stamp_rate": "0.0003",
    "cit_rate": "0.05", "ratio": "1/2", "profit": "100000.00",
    "declared": "12000.00", "prepaid": "9000.00", "depreciation": "2000.00",
    "salvage": "300.00", "proceeds": "3000.00", "employer_social": "300.00",
    "employee_social": "100.00", "employer_part": "300.00", "employee_part": "100.00",
    "withheld_iit": "50.00", "withheld_social": "100.00", "premium": "200.00",
    "discount_interest": "20.00", "process_fee": "80.00", "unit_price": "10.00",
    "interest": "50.00", "qty": "100", "heads": "3", "years": "5", "months": "12",
    "progress": "100", "lines": [{"sub": "5602", "side": "D", "amount": "100.00"},
                                 {"sub": "1002", "side": "C", "amount": "100.00"}],
}
FALLBACK = {"money": "100.00", "rate": "0.03", "qty": "1", "text": "T",
            "date": "2026-01-05", "account": "1002", "bool": True,
            "lines": DEFAULTS["lines"], "json": {}}


def sample_params(spec: dict) -> dict:
    out = {}
    for name, kind in (spec.get("params") or {}).items():
        out[name] = DEFAULTS.get(name, FALLBACK[kind])
    return out


class EngineCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.led = Ledger(Path(cls.tmp.name) / "engine.db", device="t-engine")
        cls.eng = EventEngine(cls.led)

    @classmethod
    def tearDownClass(cls):
        cls.led.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.led.db.execute("DELETE FROM differences")
        self.led.db.commit()


# ---------------------------------------------------------------- 每类事件正/负用例
class StaticEventTests(EngineCase):
    """88 个静态模板：每类 1 正 1 负（动态生成）。"""


CODES = [d["code"] for d in json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))]
DEFS = {d["code"]: d for d in json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))}
STATIC = sorted(c for c in CODES if "legs" in DEFS[c]["template"])
DYNAMIC = sorted(c for c in CODES if "legs" not in DEFS[c]["template"])


def _positive(code):
    def test(self):
        spec = DEFS[code]["template"]
        params = sample_params(spec)
        rendered = self.eng.render(code, params, occurred_at="2026-01-05")
        self.assertGreaterEqual(len(rendered.legs), 2, code)
        self.assertEqual(rendered.debit_total(), rendered.credit_total(), code)
        self.assertGreater(rendered.total_minor, 0, code)
        for leg in rendered.legs:
            self.assertGreaterEqual(leg.minor, 0, (code, leg))
            self.assertIn(leg.account, self.eng.accounts, (code, leg))
        bal_flagged = [l for l in rendered.legs if l.bal]
        if "bal" in spec:
            self.assertEqual(len(bal_flagged), 1, code)
        # 落库后不变量必须为 0
        eid = self.eng.post(code, params, occurred_at="2026-01-05")
        self.assertEqual(self.eng.trace_legs(eid) and True, True)
        self.assertEqual([v for v in self.led.invariants(event_id=eid)
                          if v.startswith("分摊不守恒")], [], code)
    return test


def _negative(code):
    def test(self):
        spec = DEFS[code]["template"]
        params = sample_params(spec)
        money_keys = [k for k, v in spec["params"].items() if v == "money"]
        if money_keys:
            broken = dict(params)
            broken.pop(money_keys[0])
            with self.assertRaises(TemplateError):
                self.eng.render(code, broken, occurred_at="2026-01-05")
        with self.assertRaises(TemplateError):
            self.eng.render(code, {**params, "__nope__": 1}, occurred_at="2026-01-05")
        with self.assertRaises(TemplateError):
            self.eng.render("__NO_SUCH_EVENT__", params, occurred_at="2026-01-05")
    return test


for _code in STATIC:
    setattr(StaticEventTests, f"test_positive_{_code}", _positive(_code))
    setattr(StaticEventTests, f"test_negative_{_code}", _negative(_code))


# ---------------------------------------------------------------- 引擎不变量
class FreshEngineCase(unittest.TestCase):
    """每个用例一个独立账本，避免相互污染。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.led = Ledger(Path(self.tmp.name) / "case.db", device="t-case")
        self.addCleanup(self.led.close)
        self.eng = EventEngine(self.led)


class EngineInvariantTests(FreshEngineCase):
    def test_platform_settlement_identity(self):
        r = self.eng.render("PLATFORM_SETTLEMENT", {
            "date": "2026-01-10", "note": "结算", "platform": "抖店",
            "gross": "10000.00", "commission": "500.00", "fee": "60.00",
            "deposit": "200.00", "refund": "100.00", "tax": "800.00"},
            occurred_at="2026-01-10")
        by = {(l.account, l.side): l.minor for l in r.legs}
        self.assertEqual(by[("1012", "D")], 1000000 - 50000 - 6000 - 20000 - 10000)
        self.assertEqual(by[("5001", "C")], 1000000 - 80000)
        self.assertEqual(by[("2221", "C")], 80000)
        self.assertEqual(r.debit_total(), r.credit_total())

    def test_tax_leg_is_balancing(self):
        r = self.eng.render("SALE_INVOICED", {
            "date": "2026-01-05", "note": "x", "buyer": "甲", "invoice_no": "I-1",
            "amount": "1000.00", "tax_rate": "0.03"}, occurred_at="2026-01-05")
        tax = [l for l in r.legs if l.bal][0]
        self.assertEqual((tax.account, tax.side, tax.minor), ("2221", "C", 3000))

    def test_disposal_loss_flips_to_alt_account(self):
        r = self.eng.render("FA_DISPOSAL", {
            "date": "2026-01-20", "note": "x", "asset_name": "设备",
            "amount": "10000.00", "depreciation": "2000.00", "proceeds": "3000.00"},
            occurred_at="2026-01-20")
        loss = [l for l in r.legs if l.bal][0]
        self.assertEqual((loss.account, loss.side, loss.minor, loss.flipped),
                         ("5711", "D", 500000, True))

    def test_disposal_gain_uses_primary_account(self):
        r = self.eng.render("FA_DISPOSAL", {
            "date": "2026-01-20", "note": "x", "asset_name": "设备",
            "amount": "10000.00", "depreciation": "2000.00", "proceeds": "9000.00"},
            occurred_at="2026-01-20")
        gain = [l for l in r.legs if l.bal][0]
        self.assertEqual((gain.account, gain.side, gain.minor), ("5301", "C", 100000))

    def test_float_param_rejected(self):
        with self.assertRaises(Exception):
            self.eng.render("BANK_FEE", {"date": "2026-01-05", "note": "x",
                                         "amount": 12.34}, occurred_at="2026-01-05")

    def test_rounding_residual_enters_differences(self):
        vat = {"date": "2026-01-31", "period": "2026-01", "levy_rate": "1/3",
               "exempt": False, "note": "x", "amount": "100.00"}
        r = self.eng.render("VAT_ACCRUAL", vat, occurred_at="2026-01-31")
        self.assertTrue(any(ev.residual not in ("0", "0/1") for ev in r.roundings))
        self.eng.post("VAT_ACCRUAL", vat, occurred_at="2026-01-31")
        diffs = self.eng.open_differences("ROUNDING")
        self.assertTrue(diffs)
        self.eng.resolve_difference(diffs[0]["diff_id"], "RESOLVED", {"by": "test"})
        self.assertEqual(self.eng.open_differences("ROUNDING"), [])

    def test_voucher_numbering_is_sequential(self):
        a = self.eng.post("BANK_FEE", {"date": "2026-02-03", "note": "x",
                                       "amount": "10.00"}, occurred_at="2026-02-03")
        b = self.eng.post("BANK_FEE", {"date": "2026-02-04", "note": "x",
                                       "amount": "20.00"}, occurred_at="2026-02-04")
        self.assertEqual(self.eng.voucher_of(a), "V-2026-02-0001")
        self.assertEqual(self.eng.voucher_of(b), "V-2026-02-0002")

    def test_draft_not_in_balances(self):
        eid = self.eng.post("BANK_FEE", {"date": "2026-03-03", "note": "x",
                                         "amount": "10.00"},
                            occurred_at="2026-03-03", status="DRAFT")
        self.led.rebuild_balances()
        self.assertEqual(self.led.db.execute(
            "SELECT COUNT(*) n FROM balances").fetchone()["n"], 0)
        self.led.post_event(eid, self.eng.voucher_of(eid))
        self.led.rebuild_balances()
        self.assertGreater(self.led.db.execute(
            "SELECT COUNT(*) n FROM balances").fetchone()["n"], 0)

    def test_one_cent_traceability(self):
        """一分钱追溯：事件 → 分摊 → 分录，金额逐腿可对齐。"""
        eid = self.eng.post("PLATFORM_SETTLEMENT", {
            "date": "2026-04-10", "note": "结算", "platform": "快手",
            "gross": "1000.01", "commission": "0.01", "fee": "0.00",
            "deposit": "0.00", "refund": "0.00", "tax": "0.03"},
            occurred_at="2026-04-10")
        legs = self.eng.trace_legs(eid)
        total = sum(t["amount_minor"] for t in legs if t["side"] == "D")
        self.assertEqual(total, 100001)
        self.assertTrue(all(t["target_id"] for t in legs))
        self.assertEqual(sum(t["amount_minor"] for t in legs if t["side"] == "C"), 100001)
        for t in legs:
            self.assertEqual(t["amount_minor"] > 0, True)

    def test_custom_event_registration_and_post(self):
        self.eng.register_custom({
            "code": "CUSTOM_RENT", "name": "商标授权费", "version": 1,
            "params": {"date": "date", "amount": "money", "lessor": "text"},
            "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                     {"sub": "1002", "side": "C", "expr": "amount"}]})
        self.assertIn("CUSTOM_RENT", self.eng.custom_codes())
        eid = self.eng.post("CUSTOM_RENT", {"date": "2026-05-01", "amount": "800.00",
                                            "lessor": "甲"}, occurred_at="2026-05-01")
        self.assertEqual(self.led.event(eid)["type"], "CUSTOM_RENT")
        # 重新打开账本，自定义类型仍在
        led2 = Ledger(self.led.path, device="t-case")
        eng2 = EventEngine(led2)
        self.assertIn("CUSTOM_RENT", eng2.custom_codes())
        led2.close()

    def test_custom_validation_rejects_bad_legs(self):
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "CUSTOM_BAD", "name": "x",
                                      "legs": [{"sub": "9999", "side": "D", "expr": "amount"}],
                                      "params": {"amount": "money"}})
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "CUSTOM_NOLEGS", "name": "x",
                                      "legs": [], "params": {}})
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "BANK_FEE", "name": "重名", "legs": [
                {"sub": "5603", "side": "D", "expr": "amount"},
                {"sub": "1002", "side": "C", "expr": "amount"}], "params": {}})

    def test_dynamic_types(self):
        for code in ("PERIOD_CLOSE", "YEAR_CLOSE", "ADJUSTMENT", "REVERSAL",
                     "OPENING_BALANCE", "CUSTOM"):
            self.assertIn(code, CODES)
            self.assertIn("dynamic", DEFS[code]["template"])

    def test_period_close_then_year_close(self):
        self.eng.post("SALE_INVOICED", {"date": "2026-06-05", "note": "x",
                                        "buyer": "甲", "invoice_no": "I-9",
                                        "amount": "5000.00", "tax_rate": "0.03"},
                      occurred_at="2026-06-05")
        self.eng.post("BANK_FEE", {"date": "2026-06-06", "note": "x",
                                   "amount": "30.00"}, occurred_at="2026-06-06")
        self.led.rebuild_balances()
        pc = self.eng.post("PERIOD_CLOSE", {"period": "2026-06"}, occurred_at="2026-06-30")
        legs = {(t["account_code"], t["side"]): t["amount_minor"] for t in self.eng.trace_legs(pc)}
        self.assertIn(("3103", "C"), legs)          # 收入结转
        self.assertIn(("3103", "D"), legs)          # 费用结转
        self.led.rebuild_balances()
        yc = self.eng.post("YEAR_CLOSE", {"period": "2026-12"}, occurred_at="2026-12-31")
        ylegs = {(t["account_code"], t["side"]): t["amount_minor"] for t in self.eng.trace_legs(yc)}
        self.assertTrue(("3104", "C") in ylegs or ("3104", "D") in ylegs, ylegs)

    def test_reversal_halves_exactly(self):
        eid = self.eng.post("PLATFORM_SETTLEMENT", {
            "date": "2026-07-10", "note": "结算", "platform": "淘宝",
            "gross": "1000.00", "commission": "50.00", "fee": "6.00",
            "deposit": "0.00", "refund": "0.00", "tax": "80.00"},
            occurred_at="2026-07-10")
        before = {t["target_id"]: t["amount_minor"] for t in self.eng.trace_legs(eid)}
        rev = self.eng.post("REVERSAL", {"original_voucher": self.eng.voucher_of(eid),
                                         "ratio": "1/2"}, occurred_at="2026-07-15")
        after = [(t["account_code"], t["side"], t["amount_minor"]) for t in self.eng.trace_legs(rev)]
        self.assertEqual(sum(m for _a, _s, m in after) * 2, sum(before.values()))
        self.assertEqual(sorted((a, s) for a, s, _m in after),
                         sorted((t["account_code"], _flip_side(t["side"])) for t in self.eng.trace_legs(eid)))
        self.assertTrue(all(t["side"] == "D" for t in self.eng.trace_legs(eid)
                            if t["account_code"] == "1012"))
        self.assertTrue(all(t["side"] == "C" for t in self.eng.trace_legs(rev)
                            if t["account_code"] == "1012"))

    def test_lines_event(self):
        eid = self.eng.post("ADJUSTMENT", {"lines": [
            {"sub": "5602", "side": "D", "amount": "123.45"},
            {"sub": "1002", "side": "C", "amount": "123.45"}]},
            occurred_at="2026-08-01")
        self.assertEqual(self.led.event(eid)["type"], "ADJUSTMENT")

    def test_lines_event_unbalanced_rejected(self):
        with self.assertRaises(TemplateError):
            self.eng.render("ADJUSTMENT", {"lines": [
                {"sub": "5602", "side": "D", "amount": "1.00"},
                {"sub": "1002", "side": "C", "amount": "2.00"}]},
                occurred_at="2026-08-01")

    def test_opening_balance_event(self):
        eid = self.eng.post("OPENING_BALANCE", {"lines": [
            {"sub": "1002", "side": "D", "amount": "50000.00"},
            {"sub": "3001", "side": "C", "amount": "50000.00"}]},
            occurred_at="2026-01-01")
        self.assertTrue(self.eng.trace_legs(eid))

    def test_bad_expression_rejected(self):
        self.eng.register_custom({
            "code": "CUSTOM_BOOM", "name": "坏表达式", "version": 1,
            "params": {"amount": "money"},
            "legs": [{"sub": "5602", "side": "D", "expr": "amount*"},
                     {"sub": "1002", "side": "C", "expr": "amount"}]})
        with self.assertRaises(TemplateError):
            self.eng.render("CUSTOM_BOOM", {"amount": "1.00"}, occurred_at="2026-01-01")

    def test_invariants_after_mixed_batch(self):
        codes_params = [
            ("BANK_RECEIPT", {"amount": "1000.00"}),
            ("PURCHASE_INVOICED", {"amount": "500.00", "tax_rate": "0.13"}),
            ("PAYROLL_ACCRUAL", {"amount": "8000.00", "employer_social": "900.00",
                                 "employee_social": "400.00"}),
            ("VAT_PAYMENT", {"amount": "123.45"}),
        ]
        for i, (code, extra) in enumerate(codes_params):
            params = {**sample_params(DEFS[code]["template"]), **extra}
            self.eng.post(code, params, occurred_at=f"2026-09-{i + 1:02d}")
        self.led.rebuild_balances()
        self.assertEqual(self.led.invariants(), [])


class EngineErrorBranchTests(FreshEngineCase):
    """补覆盖率：参数/差异/追溯/注册的错误分支。"""

    def test_rate_forms(self):
        for text in ("0.03", "3%", "3/100"):
            r = self.eng.render("SALE_INVOICED", {
                "date": "2026-01-05", "note": "x", "buyer": "甲", "invoice_no": "I",
                "amount": "1000.00", "tax_rate": text}, occurred_at="2026-01-05")
            self.assertEqual([l.minor for l in r.legs if l.bal][0], 3000, text)

    def test_qty_and_account_and_bool_coercion(self):
        r = self.eng.render("INVENTORY_OUT", {"date": "2026-01-05", "note": "x",
                                              "doc_no": "D", "qty": 5,
                                              "amount": "100.00"}, occurred_at="2026-01-05")
        self.assertEqual(r.total_minor, 20000)
        with self.assertRaises(TemplateError):
            self.eng.render("BANK_TRANSFER", {"date": "2026-01-05", "note": "x",
                                              "amount": "1.00",
                                              "amount_from": "9999", "amount_to": "1002"},
                            occurred_at="2026-01-05")
        r2 = self.eng.render("VAT_ACCRUAL", {"date": "2026-01-31", "period": "2026-01",
                                             "levy_rate": "0.03", "exempt": "是",
                                             "note": "x", "amount": "100.00"},
                             occurred_at="2026-01-31")
        self.assertEqual(r2.debit_total(), r2.credit_total())

    def test_lines_validation(self):
        with self.assertRaises(TemplateError):
            self.eng.render("ADJUSTMENT", {"lines": []})
        with self.assertRaises(TemplateError):
            self.eng.render("ADJUSTMENT", {"lines": [{"sub": "5602", "side": "D"}]})
        with self.assertRaises(TemplateError):
            self.eng.render("ADJUSTMENT", {"lines": [{"sub": "5602", "side": "D",
                                                      "amount": "1.00"},
                                                     {"sub": "9999", "side": "C",
                                                      "amount": "1.00"}]})

    def test_custom_param_kind_and_template_lookup(self):
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "C_BADKIND", "name": "x",
                                      "params": {"amount": "weird"},
                                      "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                                               {"sub": "1002", "side": "C", "expr": "amount"}]})
        with self.assertRaises(TemplateError):
            self.eng.template("NOPE")
        with self.assertRaises(TemplateError):
            self.eng.event_name("NOPE")
        self.assertEqual(self.eng.event_name("BANK_FEE"), "银行手续费")

    def test_difference_errors(self):
        with self.assertRaises(TemplateError):
            self.eng.add_difference("NOPE")
        with self.assertRaises(TemplateError):
            self.eng.add_difference("TAX", severity="LOUD")
        did = self.eng.add_difference("TAX", expected_minor=100, actual_minor=90)
        self.assertEqual(self.eng.open_differences("TAX")[0]["diff_id"], did)
        self.assertEqual(self.eng.open_differences("MATCH"), [])
        with self.assertRaises(TemplateError):
            self.eng.resolve_difference(did, "WHENEVER")
        with self.assertRaises(TemplateError):
            self.eng.resolve_difference("diff-nope")
        self.eng.resolve_difference(did, "IGNORED", {"by": "test"})
        self.assertEqual(self.eng.open_differences("TAX"), [])

    def test_occurred_at_required(self):
        with self.assertRaises(TemplateError):
            self.eng.post("BANK_FEE", {"date": "2026-01-05", "note": "x",
                                       "amount": "1.00"}, occurred_at="2026")

    def test_voucher_of_unknown(self):
        self.assertIsNone(self.eng.voucher_of("01M0000000000000000000000"))

    def test_custom_dynamic_render(self):
        self.eng.register_custom({"code": "CUSTOM_TAX", "name": "自定义含税", "version": 1,
                                  "params": {"amount": "money", "rate": "rate"},
                                  "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                                           {"sub": "2221", "side": "C", "expr": "amount*rate"}]})
        with self.assertRaises(TemplateError):
            self.eng.render("CUSTOM", {"template_id": "MISSING", "values": {}},
                            occurred_at="2026-01-01")
        self.eng.register_custom({"code": "CUSTOM_USE", "name": "自定义-用", "version": 1,
                                  "params": {"amount": "money"},
                                  "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                                           {"sub": "1002", "side": "C", "expr": "amount"}]})
        r = self.eng.render("CUSTOM", {"template_id": "CUSTOM_USE",
                                       "values": {"amount": "66.60"}},
                            occurred_at="2026-01-01")
        self.assertEqual(r.debit_total(), 6660)
        self.assertEqual(r.credit_total(), 6660)
        with self.assertRaises(TemplateError):
            self.eng.render("CUSTOM", {"template_id": "CUSTOM_USE", "values": {}},
                            occurred_at="2026-01-01")

    def test_zero_amount_event_rejected(self):
        with self.assertRaises(TemplateError):
            self.eng.render("BANK_FEE", {"date": "2026-01-05", "note": "x",
                                         "amount": "0.00"}, occurred_at="2026-01-05")

    def test_unknown_dynamic_kind(self):
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "CUSTOM_X", "name": "x", "version": 1,
                                      "params": {"template_id": "text", "lines": "lines"},
                                      "legs": []})
        # legs 为空 → 注册被拒；直接塞模板验证未知动态分支
        self.eng._custom["CUSTOM_Y"] = {"code": "CUSTOM_Y", "name": "y", "version": 1,
                                        "params": {"template_id": "text", "values": "json"},
                                        "dynamic": "mystery"}
        with self.assertRaises(TemplateError):
            self.eng.render("CUSTOM_Y", {"template_id": "CUSTOM_X", "values": {}},
                            occurred_at="2026-01-01")


if __name__ == "__main__":
    unittest.main()
