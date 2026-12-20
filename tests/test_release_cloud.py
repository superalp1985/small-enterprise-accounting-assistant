import json
import tempfile
import unittest
from pathlib import Path

from ledger import Ledger
from policy_cloud import parse_policy_text, rules_from_text
from tax_rules import seed_builtin_rules, propose_rule, activate_rule
from tests.test_tax_rules import SETTINGS


class FinalCloudAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.led = Ledger(Path(temp.name) / "ledger.db", device="audit")
        self.addCleanup(self.led.close)

    def test_unrelated_unmarked_rate_blocks_adjustment_selection(self):
        parsed = parse_policy_text(
            "财政部 税务总局公告2026年第19号 2026年1月1日发布："
            "增值税征收率调整为1%，其他政策按3%执行。"
        )
        rules = [r for r in rules_from_text(parsed) if r["rule_id"] == "vat-levy"]
        self.assertFalse(rules)
        self.assertTrue(any("未标记税率" in e for e in parsed["errors"]))

    def test_old_value_before_marker_remains_supported(self):
        parsed = parse_policy_text(
            "财政部 税务总局公告2023年第19号 2023年8月2日发布："
            "增值税小规模纳税人适用3%征收率的应税销售收入，减按1%征收率征收增值税；执行至2027年12月31日。"
        )
        rules = [r for r in rules_from_text(parsed) if r["rule_id"] == "vat-levy"]
        self.assertEqual(rules[0]["body"]["rate"], "1/100")

    def test_seed_cannot_bypass_existing_policy_with_long_term_rule(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2026-01-01")
        version = propose_rule(
            self.led, "vat", {"rate": 0.03}, "2026-07-01",
            pack_id="pack-real-policy",
        )
        activate_rule(self.led, "vat-levy", version)
        changed = json.loads(json.dumps(SETTINGS))
        changed["tax"]["vat_rate"] = 0.02
        with self.assertRaisesRegex(ValueError, "不能再由设置直接追加"):
            seed_builtin_rules(self.led, changed)

    def test_unrelated_updates_do_not_mutate_baseline_rule(self):
        seed_builtin_rules(self.led, SETTINGS, effective_from="2025-01-01")
        first = propose_rule(
            self.led, "vat", {"monthly_exemption_threshold": 60000},
            "2026-01-01",
        )
        second = propose_rule(
            self.led, "vat", {"rate": 0.02}, "2027-01-01",
        )
        activate_rule(self.led, "vat-levy", first)
        with self.assertRaisesRegex(ValueError, "基线规则已变化"):
            activate_rule(self.led, "vat-levy", second)


if __name__ == "__main__":
    unittest.main()
