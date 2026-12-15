"""M2 覆盖断言：94 类事件 × 66 科目，无遗漏。

这是「事件是否可以包括所有类型」的机器答案：

1. 注册表里 94 个内置事件码全部有**机器模板**（legs 或 dynamic 之一）。
2. 66 个科目每一个都至少能被一个事件触达（模板腿 ∪ accounts ∪ 全科目动态事件）。
3. 模板里出现的科目码必须存在于科目目录；平衡腿至多一条且与 `bal` 索引一致。
4. 自定义事件（CUSTOM）与内置同权：同一套校验器、同一套渲染路径。
5. 文档与注册表同源：`docs/v2/09-事件类型全集.md` 里的事件码数与注册表一致。
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from events import EventEngine, TemplateError
from ledger import Ledger

REPO = Path(__file__).resolve().parents[1]
REGISTRY = json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))
CATALOG = json.loads((REPO / "account_catalog_small_enterprise.json").read_text(encoding="utf-8"))
ACCOUNTS = {a["code"] for a in (CATALOG["accounts"] if isinstance(CATALOG, dict) else CATALOG)}
DEFS = {d["code"]: d for d in REGISTRY}


class RegistryShapeTests(unittest.TestCase):
    def test_94_builtin_events(self):
        self.assertEqual(len(REGISTRY), 94)
        self.assertEqual(len({d["code"] for d in REGISTRY}), 94)

    def test_every_event_has_machine_template(self):
        for d in REGISTRY:
            tmpl = d.get("template") or {}
            self.assertTrue(tmpl.get("legs") or tmpl.get("dynamic"), d["code"])
            self.assertTrue(tmpl.get("params"), d["code"])

    def test_template_legs_reference_known_accounts(self):
        for d in REGISTRY:
            tmpl = d["template"]
            for leg in tmpl.get("legs", []):
                self.assertIn(leg["sub"], ACCOUNTS | set(tmpl["params"]),
                              (d["code"], leg))
                self.assertIn(leg["side"], ("D", "C"))
                if leg.get("alt"):
                    self.assertIn(leg["alt"], ACCOUNTS, (d["code"], leg))

    def test_at_most_one_balancing_leg(self):
        for d in REGISTRY:
            tmpl = d["template"]
            flagged = [i for i, l in enumerate(tmpl.get("legs", [])) if l.get("bal")]
            self.assertLessEqual(len(flagged), 1, d["code"])
            if flagged:
                self.assertEqual(tmpl.get("bal"), flagged[0], d["code"])

    def test_param_kinds_known(self):
        kinds = {"money", "rate", "qty", "text", "date", "account", "bool", "lines", "json"}
        for d in REGISTRY:
            for name, kind in d["template"]["params"].items():
                self.assertIn(kind, kinds, (d["code"], name))

    def test_dynamic_kinds_known(self):
        known = {"lines", "period_close", "year_close", "reversal", "custom"}
        for d in REGISTRY:
            dyn = d["template"].get("dynamic")
            if dyn:
                self.assertIn(dyn, known, d["code"])

    def test_fallback_layer_present(self):
        for code in ("ADJUSTMENT", "REVERSAL", "CUSTOM"):
            self.assertIn(code, DEFS)
            self.assertEqual(DEFS[code]["group"], "兜底")


class AccountCoverageTests(unittest.TestCase):
    """66 科目逐科目可达性（与 09 文档的覆盖矩阵同源）。"""

    def setUp(self):
        self.reachable: dict[str, set] = {c: set() for c in ACCOUNTS}
        for d in REGISTRY:
            tmpl = d["template"]
            targets = set()
            for leg in tmpl.get("legs", []):
                targets.add(leg["sub"])
                if leg.get("alt"):
                    targets.add(leg["alt"])
            targets |= set(tmpl.get("accounts", []))
            if tmpl.get("dynamic") and tmpl.get("accounts") and \
                    len(tmpl["accounts"]) == len(ACCOUNTS):
                targets = set(ACCOUNTS)
            for t in targets:
                if t in self.reachable:
                    self.reachable[t].add(d["code"])

    def test_all_66_accounts_reachable(self):
        missing = sorted(c for c, evs in self.reachable.items() if not evs)
        self.assertEqual(missing, [], f"无事件可触达的科目：{missing}")

    def test_each_account_has_at_least_two_events(self):
        thin = {c: sorted(e) for c, e in self.reachable.items() if len(e) < 2}
        self.assertEqual(thin, {}, f"可触达事件过少的科目：{thin}")

    def test_every_event_touches_known_account(self):
        """腿科目要么是真科目，要么是 account 类型的参数名（如内部划转的转出/转入账户）。"""
        bad = []
        for d in REGISTRY:
            tmpl = d["template"]
            account_params = {k for k, v in tmpl["params"].items() if v == "account"}
            for leg in tmpl.get("legs", []):
                if leg["sub"] not in ACCOUNTS | account_params:
                    bad.append((d["code"], leg["sub"]))
        self.assertEqual(bad, [])

    def test_coverage_matrix_matches_registry(self):
        """09 文档的覆盖矩阵行数 = 66，且事件码都在注册表里。"""
        doc = (REPO / "docs/v2/09-事件类型全集.md").read_text(encoding="utf-8")
        rows = re.findall(r"^\| (\d{4}) \| .+ \| .+? \| (.+) \|$", doc, re.M)
        self.assertEqual(len(rows), 66)
        for code, cell in rows:
            for ev in re.findall(r"`([A-Z_]+)`", cell):
                self.assertIn(ev, DEFS, (code, ev))


class CustomEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.led = Ledger(Path(self.tmp.name) / "c.db", device="t-cov")
        self.addCleanup(self.led.close)
        self.eng = EventEngine(self.led)

    def test_custom_uses_same_validator(self):
        self.eng.register_custom({
            "code": "CUSTOM_GOOD", "name": "自定义-好的", "version": 1,
            "params": {"amount": "money"},
            "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                     {"sub": "1002", "side": "C", "expr": "amount"}]})
        r = self.eng.render("CUSTOM_GOOD", {"amount": "10.00"})
        self.assertEqual(r.debit_total(), r.credit_total())

    def test_custom_rejects_unknown_account_and_side(self):
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "C1", "name": "x", "params": {"amount": "money"},
                                      "legs": [{"sub": "1002", "side": "X", "expr": "amount"},
                                               {"sub": "5602", "side": "D", "expr": "amount"}]})
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "C2", "name": "x", "params": {"amount": "money"},
                                      "legs": [{"sub": "8888", "side": "D", "expr": "amount"},
                                               {"sub": "5602", "side": "C", "expr": "amount"}]})

    def test_custom_two_bal_legs_rejected(self):
        with self.assertRaises(TemplateError):
            self.eng.register_custom({"code": "C3", "name": "x", "params": {"amount": "money"},
                                      "legs": [{"sub": "5602", "side": "D", "expr": "amount", "bal": True},
                                               {"sub": "1002", "side": "C", "expr": "amount", "bal": True}]})

    def test_custom_persisted_and_reloadable(self):
        self.eng.register_custom({"code": "CUSTOM_P", "name": "持久化", "version": 2,
                                  "params": {"amount": "money"},
                                  "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                                           {"sub": "1002", "side": "C", "expr": "amount"}]})
        row = self.led.db.execute(
            "SELECT code, builtin, version FROM event_type_defs WHERE code='CUSTOM_P'").fetchone()
        self.assertEqual((row["code"], row["builtin"], row["version"]), ("CUSTOM_P", 0, 2))
        led2 = Ledger(self.led.path, device="t-cov")
        eng2 = EventEngine(led2)
        self.assertIn("CUSTOM_P", eng2.custom_codes())
        self.assertEqual(eng2.template("CUSTOM_P")["params"], {"amount": "money"})
        led2.close()

    def test_engine_counts(self):
        self.assertEqual(len(self.eng.builtin_codes()), 94)
        self.assertEqual(len(self.eng.accounts), 66)
        self.assertEqual(self.eng.all_codes(), self.eng.builtin_codes())


if __name__ == "__main__":
    unittest.main()
