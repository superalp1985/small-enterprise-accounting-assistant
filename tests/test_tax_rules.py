"""test_tax_rules.py — 三税规则化（M3.3）。

规则表是税率的唯一来源：可版本化、可挂政策包、可按生效日取值；
云端候选 → 人确认 → ACTIVE，旧版自动 SUPERSEDED。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from finance_store import FinanceDataStore       # noqa: E402
from ledger import Ledger                        # noqa: E402
from tax_rules import (                          # noqa: E402
    BUILTIN_PACK, RULE_ID_BY_KIND, RULE_KINDS, STATUS_ACTIVE, STATUS_PENDING,
    STATUS_SUPERSEDED, activate_rule, active_rules, pending_rules, reject_rule,
    resolve, seed_builtin_rules, tax_preview, tax_rates,
    main as tax_rules_main, propose_rule,
)

SETTINGS = {
    "company": {"name": "规则测试公司"},
    "tax": {
        "vat_rate": 0.01,
        "vat_monthly_exemption_threshold": 100000.0,
        "vat_quarterly_exemption_threshold": 300000.0,
        "vat_filing_frequency": "按季",
        "surcharge_rate": 0.06,
        "cit_filing_frequency": "按季",
        "stamp_duty_filing_frequency": "按季",
        "cit_rate": 0.05,
        "cit_taxable_threshold": 3000000.0,
    },
    "accounting": {"opening_date": "2026-01-01", "standard": "小企业会计准则"},
}


class RuleStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.led = Ledger(self.root / "rules.db", device="rules")

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def rows(self, rule_id=None):
        sql = "SELECT * FROM rules"
        args = ()
        if rule_id:
            sql += " WHERE rule_id=?"
            args = (rule_id,)
        return [dict(r) for r in self.led.db.execute(sql + " ORDER BY rule_id, version", args)]

    # ---------- 播种 ----------
    def test_seed_writes_four_active_rules(self):
        out = seed_builtin_rules(self.led, SETTINGS)
        self.assertEqual(set(out), set(RULE_KINDS))
        rows = self.rows()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r["status"] == STATUS_ACTIVE for r in rows))
        self.assertTrue(all(r["pack_id"] == BUILTIN_PACK for r in rows))
        self.assertEqual({r["rule_id"] for r in rows}, set(RULE_ID_BY_KIND.values()))

    def test_seed_uses_opening_date(self):
        seed_builtin_rules(self.led, SETTINGS)
        self.assertTrue(all(r["effective_from"] == "2026-01-01" for r in self.rows()))

    def test_seed_is_idempotent(self):
        seed_builtin_rules(self.led, SETTINGS)
        first = self.rows()
        out = seed_builtin_rules(self.led, SETTINGS)
        self.assertTrue(all(v["skipped"] for v in out.values()))
        self.assertEqual(self.rows(), first)

    def test_seed_bumps_version_on_change(self):
        seed_builtin_rules(self.led, SETTINGS)
        changed = json.loads(json.dumps(SETTINGS))
        changed["tax"]["vat_rate"] = 0.03
        out = seed_builtin_rules(self.led, changed)
        self.assertEqual(out["vat"]["version"], 2)
        self.assertFalse(out["vat"]["skipped"])
        self.assertEqual(out["surtax"]["skipped"], True)
        vat = [r for r in self.rows(RULE_ID_BY_KIND["vat"])]
        self.assertEqual(len(vat), 2)
        self.assertEqual(json.loads(vat[-1]["body_json"])["rate"], 0.03)

    def test_seed_with_empty_settings(self):
        out = seed_builtin_rules(self.led, {})
        self.assertEqual(len(out), 4)
        self.assertTrue(all(r["status"] == STATUS_ACTIVE for r in self.rows()))

    # ---------- 版本与确认 ----------
    def test_propose_then_activate_supersedes(self):
        seed_builtin_rules(self.led, SETTINGS)
        version = propose_rule(self.led, "vat", {"rate": 0.03, "note": "新政"},
                               "2026-07-01", pack_id="pack-2026H2")
        self.assertEqual(version, 2)
        pending = pending_rules(self.led)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], STATUS_PENDING)
        self.assertEqual(pending[0]["body"]["rate"], 0.03)
        # 确认前仍用旧税率
        self.assertEqual(resolve(self.led, "vat", "2026-08-01")["rate"], 0.01)
        activate_rule(self.led, RULE_ID_BY_KIND["vat"], version, on="2026-07-01")
        self.assertEqual(resolve(self.led, "vat", "2026-08-01")["rate"], 0.03)
        self.assertEqual(pending_rules(self.led), [])
        by_version = {r["version"]: r for r in self.rows(RULE_ID_BY_KIND["vat"])}
        self.assertEqual(by_version[1]["status"], STATUS_ACTIVE)
        self.assertEqual(by_version[1]["effective_to"], "2026-07-01")   # 旧版关窗口
        self.assertEqual(by_version[2]["status"], STATUS_ACTIVE)
        self.assertIsNone(by_version[2]["effective_to"])
        # 生效日之前的账期仍按旧税率
        self.assertEqual(resolve(self.led, "vat", "2026-06-30")["rate"], 0.01)

    def test_activate_missing_rule_raises(self):
        with self.assertRaises(KeyError):
            activate_rule(self.led, "nope", 1)

    def test_reject_rule(self):
        seed_builtin_rules(self.led, SETTINGS)
        version = propose_rule(self.led, "cit", {"rate": 0.1}, "2026-06-01")
        reject_rule(self.led, RULE_ID_BY_KIND["cit"], version)
        row = [r for r in self.rows(RULE_ID_BY_KIND["cit"]) if r["version"] == version][0]
        self.assertEqual(row["status"], "REJECTED")
        self.assertEqual(resolve(self.led, "cit", "2026-12-01")["rate"], 0.05)

    def test_active_rules_date_window(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2026-01-01")
        v2 = propose_rule(self.led, "surtax", {"rate": 0.12}, "2026-07-01")
        activate_rule(self.led, RULE_ID_BY_KIND["surtax"], v2, on="2026-07-01")
        # 旧版 effective_to 被置为 2026-07-01
        before = active_rules(self.led, "surtax", on="2026-06-01")
        after = active_rules(self.led, "surtax", on="2026-08-01")
        self.assertEqual(before[0]["body"]["rate"], 0.06)
        self.assertEqual(after[0]["body"]["rate"], 0.12)
        self.assertEqual(len(after), 1)

    def test_active_rules_before_any_effective_date(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2026-06-01")
        self.assertEqual(active_rules(self.led, on="2026-01-15"), [])
        self.assertEqual(resolve(self.led, "vat", "2026-01-15"), {})
        self.assertTrue(active_rules(self.led, on="2026-06-01"))

    def test_resolve_unknown_kind(self):
        seed_builtin_rules(self.led, SETTINGS)
        self.assertEqual(resolve(self.led, "property_tax"), {})

    # ---------- 税率出口 ----------
    def test_tax_rates_from_rules(self):
        seed_builtin_rules(self.led, SETTINGS)
        rates = tax_rates(self.led, "2026-06-01")
        self.assertEqual(rates["vat_rate"], 0.01)
        self.assertEqual(rates["surtax_rate"], 0.06)
        self.assertEqual(rates["cit_rate"], 0.05)
        self.assertEqual(rates["vat_quarterly_exemption"], 300000.0)
        self.assertEqual(rates["vat_frequency"], "按季")
        self.assertTrue(rates["sourced_from_rules"])
        self.assertTrue(rates["cit_small_micro"])

    def test_tax_rates_fallback_without_rules(self):
        rates = tax_rates(self.led, "2026-06-01",
                          fallback={"vat_rate": 0.03, "surcharge_rate": 0.12,
                                    "cit_rate": 0.05})
        self.assertEqual(rates["vat_rate"], 0.03)
        self.assertEqual(rates["surtax_rate"], 0.12)
        self.assertFalse(rates["sourced_from_rules"])

    def test_tax_rates_after_policy_change(self):
        seed_builtin_rules(self.led, SETTINGS)
        v = propose_rule(self.led, "vat", {"rate": 0.015}, "2026-07-01",
                         pack_id="pack-2026H2")
        activate_rule(self.led, RULE_ID_BY_KIND["vat"], v, on="2026-07-01")
        self.assertEqual(tax_rates(self.led, "2026-06-30")["vat_rate"], 0.01)
        self.assertEqual(tax_rates(self.led, "2026-07-01")["vat_rate"], 0.015)
        self.assertEqual(
            tax_rates(self.led, "2026-07-01")["vat_quarterly_exemption"],
            300000.0,
        )

    def test_backward_overlap_with_scheduled_policy_is_rejected(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2026-01-01")
        future = propose_rule(
            self.led, "vat", {"rate": 0.02}, "2027-07-01",
        )
        activate_rule(
            self.led, RULE_ID_BY_KIND["vat"], future, on="2027-07-01"
        )
        non_overlapping = propose_rule(
            self.led, "vat", {"rate": 0.01}, "2027-01-01",
            effective_to="2027-04-01",
        )
        activate_rule(
            self.led, RULE_ID_BY_KIND["vat"], non_overlapping,
            on="2027-01-01",
        )
        self.assertEqual(
            tax_rates(self.led, "2027-08-01")["vat_rate"], 0.02
        )
        with self.assertRaisesRegex(ValueError, "继承字段不能越过来源规则失效日"):
            propose_rule(
                self.led, "vat", {"rate": 0.015}, "2027-01-01",
                effective_to="2027-08-01",
            )
        self.assertEqual(
            tax_rates(self.led, "2027-08-01")["vat_rate"], 0.02
        )

    # ---------- 三税试算 ----------
    def _store(self, sales=500000.0, tax_amount=5000.0, cost=300000.0):
        store = FinanceDataStore(self.root / "data", "enterprise", "小企业会计",
                                 "小企业会计准则")
        store.upsert_invoice({"invoice_no": "S-1", "doc_type": "INVOICE",
                              "issuer": "甲", "receiver": "乙",
                              "invoice_date": "2026-12-05", "amount": sales,
                              "tax_amount": tax_amount, "invoice_type": "销项"})
        store.add_voucher_lines(
            [{"subject": "1002 银行存款", "subject_code": "1002",
              "debit": sales + tax_amount, "credit": 0.0, "description": "收款",
              "source": "manual"},
             {"subject": "5001 主营业务收入", "subject_code": "5001",
              "debit": 0.0, "credit": sales, "description": "收入", "source": "manual"},
             {"subject": "2221 应交税费", "subject_code": "2221",
              "debit": 0.0, "credit": tax_amount, "description": "税", "source": "manual"}],
            voucher_no="202612-0001", voucher_date="2026-12-05")
        store.add_voucher_lines(
            [{"subject": "5601 销售费用", "subject_code": "5601",
              "debit": cost, "credit": 0.0, "description": "成本", "source": "manual"},
             {"subject": "1002 银行存款", "subject_code": "1002",
              "debit": 0.0, "credit": cost, "description": "付款", "source": "manual"}],
            voucher_no="202612-0002", voucher_date="2026-12-20")
        return store

    def test_tax_preview_agrees_with_engine(self):
        store = self._store()
        seed_builtin_rules(self.led, SETTINGS)
        preview = tax_preview(self.led, store, "2026-12")
        self.assertTrue(preview["agreement"]["vat_payable"], preview)
        self.assertTrue(preview["agreement"]["surtax"], preview)
        self.assertTrue(preview["agreement"]["cit_payable"], preview)
        self.assertFalse(preview["exempt"])
        self.assertGreater(preview["computed"]["vat_payable"], 0)
        self.assertGreater(preview["computed"]["cit_payable"], 0)
        store.close()

    def test_tax_preview_exemption(self):
        store = self._store(sales=10000.0, tax_amount=100.0, cost=1000.0)
        seed_builtin_rules(self.led, SETTINGS)
        preview = tax_preview(self.led, store, "2026-12")
        self.assertTrue(preview["exempt"])
        self.assertEqual(preview["computed"]["vat_payable"], 0.0)
        self.assertEqual(preview["computed"]["surtax"], 0.0)
        store.close()

    def test_tax_preview_reports_rates_used(self):
        store = self._store()
        seed_builtin_rules(self.led, SETTINGS)
        preview = tax_preview(self.led, store, "2026-12")
        self.assertEqual(preview["rates"]["vat_rate"], 0.01)
        self.assertEqual(preview["period"], "2026-12")
        self.assertIn("computed", preview)
        store.close()

    def test_tax_preview_uses_rule_threshold_for_cit_qualification(self):
        from policy_pack import PolicyPackStore

        store = self._store()
        seed_builtin_rules(self.led, SETTINGS, effective_from="2026-01-01")
        settings = store.get_settings()
        settings["tax"]["cit_taxable_income_limit"] = 100000
        store.save_settings(settings)
        pack = {
            "pack_id": "pack-cit-threshold-preview",
            "version": "2026.12",
            "issued_at": "2026-11-20",
            "effective_from": "2026-12-01",
            "basis": [{
                "doc_no": "财政部 税务总局公告2026年第99号",
                "title": "小型微利企业所得税资格测试",
                "date": "2026-11-20",
            }],
            "rules": [{
                "rule_id": "cit-small-micro", "kind": "THRESHOLD",
                "effective_from": "2026-12-01",
                "body": {"threshold": 100000, "unit": "元"},
            }],
        }
        store_pack = PolicyPackStore(self.led)
        out = store_pack.propose(pack)
        self.assertTrue(out["valid"], out["errors"])
        store_pack.confirm(out["id"])
        preview = tax_preview(self.led, store, "2026-12")
        self.assertEqual(preview["rates"]["cit_taxable_threshold"], 100000)
        self.assertFalse(preview["qualification"]["cit_small_micro"])
        self.assertIsNone(preview["computed"]["cit_payable"])
        self.assertFalse(preview["agreement"]["cit_payable"])
        store.close()

    def test_seed_preserves_false_qualification_and_income_limit_alias(self):
        settings = {
            "tax": {
                "vat_rate": 0.01,
                "surcharge_rate": 0.07,
                "cit_rate": 0.25,
                "small_low_profit": False,
                "cit_taxable_income_limit": 1234567,
                "vat_filing_frequency": "按月",
                "vat_monthly_exemption_threshold": 80000,
                "vat_quarterly_exemption_threshold": 250000,
            },
            "accounting": {"opening_date": "2026-01-01"},
        }
        seed_builtin_rules(self.led, settings)
        rates = tax_rates(self.led, "2026-06-01")
        self.assertFalse(rates["cit_small_micro"])
        self.assertEqual(rates["cit_taxable_threshold"], 1234567)
        self.assertEqual(rates["vat_frequency"], "按月")
        self.assertEqual(rates["vat_monthly_exemption"], 80000)

    def test_partial_rule_without_active_baseline_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "缺少完整有效基线字段"):
            propose_rule(self.led, "vat", {"rate": 0.01}, "2027-01-01")
        self.assertEqual(
            self.led.db.execute("SELECT COUNT(*) FROM rules").fetchone()[0],
            0,
        )

    # ---------- CLI ----------
    def test_cli_seed_and_report(self):
        data = self.root / "cli"
        data.mkdir(parents=True, exist_ok=True)
        (data / "settings.json").write_text(json.dumps(SETTINGS), encoding="utf-8")
        db = data / "cli.db"
        led = Ledger(db, device="cli")
        led.close()
        code = tax_rules_main([str(db), "--seed"])
        self.assertEqual(code, 0)
        code2 = tax_rules_main([str(db), "--period", "2026-12"])
        self.assertEqual(code2, 0)

    def test_cli_without_seed(self):
        db = self.root / "bare.db"
        self.assertEqual(tax_rules_main([str(db)]), 0)


if __name__ == "__main__":
    unittest.main()
