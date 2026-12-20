"""test_policy_pack.py — 政策包（M4）：校验 / 候选 / 确认 / 生效 / 回滚 / 回放 / 审计链。

对应规范 §7 验收用例：pack_schema、apply_rollback、replay_history、
candidate_validation（≥15 负向）、offline_pack_import、two_device_same_pack。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ledger import Ledger                                    # noqa: E402
from policy_pack import (PACK_KINDS, PackError,             # noqa: E402
                         PolicyPackStore, canonical_json, pack_sha256,
                         main as policy_main)
from tax_rules import RULE_ID_BY_KIND, seed_builtin_rules, tax_rates   # noqa: E402

SETTINGS = {
    "company": {"name": "政策包测试公司"},
    "tax": {"vat_rate": 0.03, "surcharge_rate": 0.06, "cit_rate": 0.05,
            "vat_monthly_exemption_threshold": 100000.0,
            "vat_quarterly_exemption_threshold": 300000.0,
            "vat_filing_frequency": "按季", "cit_filing_frequency": "按季",
            "stamp_duty_filing_frequency": "按季", "cit_taxable_threshold": 3000000.0},
    "accounting": {"opening_date": "2026-01-01", "standard": "小企业会计准则"},
}


def make_pack(vat="1/100", surtax="6/100", pack_id="pack-2027-q1", version="2027.1",
              effective_from="2027-01-01", doc_no="财政部 税务总局公告2023年第19号",
              basis_date="2023-08-02"):
    return {
        "pack_id": pack_id, "version": version, "issued_at": "2026-12-01",
        "effective_from": effective_from,
        "basis": [{"doc_no": doc_no, "title": "小规模纳税人减免增值税",
                   "date": basis_date, "expires": "2027-12-31",
                   "url": "https://www.chinatax.gov.cn/"}],
        "rules": [
            {"rule_id": RULE_ID_BY_KIND["vat"], "kind": "TAX_RATE",
             "effective_from": effective_from,
             "body": {"rate": vat, "note": "3% 减按 1%"}},
            {"rule_id": RULE_ID_BY_KIND["surtax"], "kind": "TAX_RATE",
             "effective_from": effective_from, "body": {"rate": surtax}},
        ],
    }


class PackStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.led = Ledger(self.root / "policy.db", device="policy")
        seed_builtin_rules(self.led, SETTINGS)
        self.store = PolicyPackStore(self.led)

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ 入库
    def test_import_pack_stores_basis_and_rules(self):
        pack = make_pack()
        pack_id = self.store.import_pack(pack)
        row = self.store.get_pack(pack_id)
        self.assertEqual(row["status"], "IMPORTED")
        self.assertEqual(row["sha256"], pack_sha256(pack))
        self.assertEqual(row["version"], "2027.1")
        self.assertEqual(json.loads(row["basis_json"])[0]["doc_no"],
                         "财政部 税务总局公告2023年第19号")
        self.assertEqual(len(json.loads(row["rules_json"])), 2)

    def test_import_is_idempotent_for_same_sha(self):
        pack = make_pack()
        self.store.import_pack(pack)
        before = self.store.get_pack(pack["pack_id"])
        self.store.import_pack(make_pack())
        self.assertEqual(self.store.get_pack(pack["pack_id"])["sha256"], before["sha256"])
        self.assertEqual(len(self.store.packs()), 1)

    def test_same_version_different_content_rejected(self):
        self.store.import_pack(make_pack(vat="1/100"))
        with self.assertRaises(PackError):
            self.store.import_pack(make_pack(vat="2/100"))

    def test_different_pack_id_same_version_ok(self):
        self.store.import_pack(make_pack(pack_id="pack-a", version="2027.1"))
        self.store.import_pack(make_pack(pack_id="pack-b", version="2027.1"))
        self.assertEqual(len(self.store.packs()), 2)

    def test_export_roundtrip(self):
        pack = make_pack()
        self.store.import_pack(pack)
        out = self.store.export_pack(pack["pack_id"])
        self.assertEqual(out["rules"][0]["body"]["rate"], "1/100")
        self.assertEqual(out["basis"][0]["date"], "2023-08-02")
        self.assertEqual(out["sha256"], pack_sha256(pack))

    def test_export_unknown_raises(self):
        with self.assertRaises(PackError):
            self.store.export_pack("nope")

    def test_sha256_is_canonical_and_stable(self):
        pack = make_pack()
        shuffled = {k: pack[k] for k in reversed(list(pack))}
        shuffled["rules"] = list(reversed(pack["rules"]))
        self.assertEqual(pack_sha256(pack), pack_sha256(shuffled))
        self.assertEqual(len(pack_sha256(pack)), 64)

    # ------------------------------------------------------------------ 校验
    def test_valid_pack_passes(self):
        res = self.store.validate(make_pack())
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.errors, [])

    def test_validate_rejects_non_object_pack_rules_and_basis_entries(self):
        res = self.store.validate(["not-an-object"])
        self.assertFalse(res.ok)
        self.assertTrue(any("政策包必须是对象" in err for err in res.errors))

        pack = make_pack()
        pack["rules"] = [None]
        res = self.store.validate(pack)
        self.assertFalse(res.ok)
        self.assertTrue(any("rules[0] 不是对象" in err for err in res.errors))

        pack = make_pack()
        pack["basis"] = [None]
        res = self.store.validate(pack)
        self.assertFalse(res.ok)
        self.assertTrue(any("basis[0] 不是对象" in err for err in res.errors))

    def _bad(self, mutate) -> list:
        pack = make_pack()
        mutate(pack)
        return self.store.validate(pack).errors

    def test_missing_fields(self):
        self.assertTrue(self._bad(lambda p: p.pop("pack_id")))
        self.assertTrue(self._bad(lambda p: p.pop("version")))
        self.assertTrue(self._bad(lambda p: p.pop("effective_from")))

    def test_empty_rules(self):
        self.assertTrue(self._bad(lambda p: p.update(rules=[])))

    def test_rule_missing_id_or_kind_or_body(self):
        self.assertTrue(self._bad(
            lambda p: p["rules"][0].pop("rule_id")))
        self.assertTrue(self._bad(
            lambda p: p["rules"][0].update(kind="NOPE")))
        self.assertTrue(self._bad(
            lambda p: p["rules"][0].pop("body")))

    def test_basis_problems(self):
        self.assertTrue(self._bad(lambda p: p.update(basis=[])))
        self.assertTrue(self._bad(lambda p: p["basis"][0].pop("doc_no")))
        self.assertTrue(self._bad(lambda p: p["basis"][0].pop("date")))
        self.assertTrue(self._bad(lambda p: p["basis"][0].update(date="2028-01-01")))

    def test_rate_range_and_parse(self):
        self.assertTrue(self._bad(lambda p: p["rules"][0]["body"].update(rate="abc")))
        self.assertTrue(self._bad(lambda p: p["rules"][0]["body"].update(rate="5/2")))

    def test_threshold_must_be_integer_minor(self):
        pack = make_pack()
        pack["rules"].append({"rule_id": "threshold-monthly", "kind": "THRESHOLD",
                              "body": {"monthly": 10000000}})
        self.assertTrue(self.store.validate(pack).ok)
        pack["rules"][-1]["body"]["monthly"] = -1
        self.assertTrue(self._bad(lambda p: p["rules"].append(
            {"rule_id": "t2", "kind": "THRESHOLD", "body": {"monthly": -5}})))

    def test_subject_map_unknown_account(self):
        pack = make_pack()
        pack["rules"].append({"rule_id": "map-x", "kind": "SUBJECT_MAP",
                              "body": {"sub": "9999"}})
        errors = self._bad(lambda p: p["rules"].append(
            {"rule_id": "map-y", "kind": "SUBJECT_MAP", "body": {"sub": "9999"}}))
        self.assertTrue(any("9999" in e for e in errors), errors)

    def test_duplicate_version_conflict_detected(self):
        self.store.import_pack(make_pack(vat="1/100"))
        errors = self._bad(lambda p: p["rules"][0]["body"].update(rate="2/100"))
        self.assertTrue(any("sha256" in e for e in errors), errors)

    def test_all_kinds_accepted(self):
        pack = make_pack()
        pack["rules"] = [
            {"rule_id": "r1", "kind": "TAX_RATE", "body": {"rate": "1/100"}},
            {"rule_id": "r2", "kind": "THRESHOLD", "body": {"monthly": 10000000}},
            {"rule_id": "r3", "kind": "QUALIFICATION", "body": {"asset": "5000000"}},
            {"rule_id": "r4", "kind": "ALLOCATION_RULE", "body": {"method": "largest"}},
            {"rule_id": "r5", "kind": "REPORT_FORMULA", "body": {"form": "会小企02"}},
            {"rule_id": "r6", "kind": "SUBJECT_MAP", "body": {"sub": "1002"}},
            {"rule_id": "r7", "kind": "POLICY_WINDOW", "body": {"expires": "2027-12-31"}},
        ]
        res = self.store.validate(pack)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(len(PACK_KINDS), 7)

    def test_rule_kind_binding_rejects_rate_leak_and_non_executable_combination(self):
        pack = make_pack()
        pack["rules"] = [{
            "rule_id": "vat-levy", "kind": "THRESHOLD",
            "body": {"threshold": 100000, "unit": "元", "rate": "2/100"},
        }]
        res = self.store.validate(pack)
        self.assertFalse(res.ok)
        self.assertTrue(any("不允许携带税率字段" in e for e in res.errors))

        pack = make_pack(pack_id="pack-formula")
        pack["rules"] = [{
            "rule_id": "vat-levy", "kind": "REPORT_FORMULA",
            "body": {"form": "会小企02"},
        }]
        res = self.store.validate(pack)
        self.assertFalse(res.ok)
        self.assertTrue(any("不兼容" in e for e in res.errors))

    def test_warning_when_differs_from_current_rule(self):
        res = self.store.validate(make_pack(vat="2/100"))
        self.assertTrue(res.ok, res.errors)
        self.assertTrue(any("vat-levy" in w for w in res.warnings), res.warnings)

    # ------------------------------------------------------------------ 候选
    def test_propose_valid_is_confirmable(self):
        out = self.store.propose(make_pack())
        self.assertEqual(out["state"], "PENDING")
        self.assertTrue(out["valid"])
        cands = self.store.candidates("PENDING")
        self.assertEqual(len(cands), 1)
        self.assertTrue(cands[0]["confirmable"])
        self.assertEqual(cands[0]["errors"], [])

    def test_propose_invalid_stays_pending_but_not_confirmable(self):
        pack = make_pack()
        pack["basis"] = []
        out = self.store.propose(pack)
        self.assertEqual(out["state"], "PENDING")
        self.assertFalse(out["valid"])
        self.assertTrue(out["errors"])
        self.assertFalse(self.store.candidates("PENDING")[0]["confirmable"])

    def test_confirm_invalid_raises(self):
        pack = make_pack()
        pack.pop("version")
        out = self.store.propose(pack)
        with self.assertRaises(PackError):
            self.store.confirm(out["id"], by="王秉钦")

    def test_confirm_applies_pack_and_rules(self):
        out = self.store.propose(make_pack(vat="1/100"))
        result = self.store.confirm(out["id"], by="王秉钦", signature="sig-1")
        self.assertTrue(result["applied"])
        row = self.store.get_pack("pack-2027-q1")
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(row["applied_by"], "王秉钦")
        self.assertEqual(row["signature"], "sig-1")
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-2027-q1")
        self.assertEqual(self.store.candidates("APPLIED")[0]["id"], out["id"])
        # 规则真的换了
        self.assertEqual(tax_rates(self.led, "2027-06-01")["vat_rate"], 0.01)
        self.assertEqual(tax_rates(self.led, "2026-06-01")["vat_rate"], 0.03)

    def test_vat_rate_only_update_preserves_exemption_thresholds(self):
        out = self.store.propose(make_pack(vat="1/100"))
        self.store.confirm(out["id"])
        rates = tax_rates(self.led, "2027-06-01")
        self.assertEqual(rates["vat_rate"], 0.01)
        self.assertEqual(rates["vat_monthly_exemption"], 100000.0)
        self.assertEqual(rates["vat_quarterly_exemption"], 300000.0)
        self.assertEqual(rates["vat_frequency"], "按季")

    def test_threshold_policy_contract_executes_end_to_end(self):
        pack = make_pack(pack_id="pack-cit-threshold", version="2027.2")
        pack["rules"] = [{
            "rule_id": "cit-small-micro", "kind": "THRESHOLD",
            "effective_from": "2027-01-01",
            "body": {"threshold": 4000000, "unit": "元"},
        }]
        out = self.store.propose(pack)
        self.assertTrue(out["valid"], out["errors"])
        self.store.confirm(out["id"])
        self.assertEqual(
            tax_rates(self.led, "2027-06-01")["cit_taxable_threshold"],
            4000000.0,
        )

    def test_rule_level_effective_window_is_respected(self):
        pack = make_pack(pack_id="pack-window", version="2027.3")
        pack["rules"] = [{
            "rule_id": "vat-levy", "kind": "TAX_RATE",
            "effective_from": "2027-07-01", "effective_to": "2028-01-01",
            "body": {"rate": "1/100"},
        }]
        out = self.store.propose(pack)
        self.store.confirm(out["id"])
        self.assertEqual(
            self.store.rule_for("2027-03-01", "vat-levy")["version"], 1
        )
        self.assertEqual(
            self.store.rule_for("2027-08-01", "vat-levy")["version"], 2
        )
        self.assertIsNone(self.store.rule_for("2028-02-01", "vat-levy"))

    def test_confirm_is_all_or_nothing_when_second_rule_fails(self):
        out = self.store.propose(make_pack())
        with patch(
            "policy_pack.activate_rule",
            side_effect=[{"ok": 1}, RuntimeError("second rule failed")],
        ):
            with self.assertRaisesRegex(RuntimeError, "second rule failed"):
                self.store.confirm(out["id"])
        self.assertEqual(self.store.get_pack("pack-2027-q1"), None)
        self.assertEqual(self.store.candidates("APPLIED"), [])
        self.assertEqual(
            self.store.candidates("PENDING")[0]["id"], out["id"]
        )
        self.assertEqual(self.store.active_pack(), None)

    def test_same_pack_id_cannot_be_reused_for_different_version(self):
        self.store.import_pack(make_pack(pack_id="pack-same", version="1"))
        with self.assertRaisesRegex(PackError, "新的 pack_id"):
            self.store.import_pack(make_pack(pack_id="pack-same", version="2"))

    def test_confirm_twice_raises(self):
        out = self.store.propose(make_pack())
        self.store.confirm(out["id"])
        with self.assertRaises(PackError):
            self.store.confirm(out["id"])

    def test_reject(self):
        out = self.store.propose(make_pack())
        result = self.store.reject(out["id"], by="王秉钦", reason="文号对不上")
        self.assertEqual(result["state"], "REJECTED")
        self.assertEqual(self.store.candidates("REJECTED")[0]["reason"], "文号对不上")
        self.assertIsNone(self.store.active_pack())
        self.assertEqual(self.store.audit(limit=10)[0]["action"]
                         if self.store.audit(limit=10) else "", "PROPOSE")

    def test_reject_non_pending_raises(self):
        out = self.store.propose(make_pack())
        self.store.confirm(out["id"])
        with self.assertRaises(PackError):
            self.store.reject(out["id"])

    def test_unknown_candidate(self):
        with self.assertRaises(PackError):
            self.store.confirm("PC-nope")
        with self.assertRaises(PackError):
            self.store.reject("PC-nope")

    # ------------------------------------------------------------------ 生效/回滚
    def test_apply_rolls_previous_pack(self):
        first = self.store.propose(make_pack(pack_id="pack-a", version="2027.1",
                                             vat="1/100"))
        self.store.confirm(first["id"])
        second = self.store.propose(make_pack(pack_id="pack-b", version="2027.2",
                                              vat="2/100", effective_from="2027-07-01"))
        self.store.confirm(second["id"])
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-b")
        self.assertEqual(self.store.get_pack("pack-a")["status"], "RETIRED")
        self.assertEqual(self.store.get_pack("pack-a")["effective_to"], "2027-07-01")

    def test_rollback_restores_previous_values(self):
        first = self.store.propose(make_pack(pack_id="pack-a", vat="1/100"))
        self.store.confirm(first["id"])
        second = self.store.propose(make_pack(pack_id="pack-b", vat="2/100",
                                              effective_from="2027-07-01"))
        self.store.confirm(second["id"])
        result = self.store.rollback("pack-a", by="王秉钦")
        self.assertEqual(result["rolled_back_to"], "pack-a")
        self.assertEqual(result["previous"], "pack-b")
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-a")
        self.assertEqual(self.store.get_pack("pack-b")["status"], "ROLLED_BACK")
        self.assertEqual(tax_rates(self.led, "2027-07-01")["vat_rate"], 0.01)
        actions = [a["action"] for a in self.store.audit(limit=50)]
        self.assertIn("APPLY", actions)
        self.assertIn("ROLLBACK", actions)

    def test_apply_missing_effective_from(self):
        self.store.import_pack({"pack_id": "p", "version": "1", "rules": [],
                                "basis": [{"doc_no": "x", "date": "2026-01-01"}]})
        with self.assertRaises(PackError):
            self.store.apply("p")

    def test_apply_unknown_pack(self):
        with self.assertRaises(PackError):
            self.store.apply("nope")

    # ------------------------------------------------------------------ 回放
    def test_replay_by_event_date(self):
        first = self.store.propose(make_pack(pack_id="pack-a", vat="1/100"))
        self.store.confirm(first["id"])
        second = self.store.propose(make_pack(pack_id="pack-b", vat="2/100",
                                              effective_from="2027-07-01"))
        self.store.confirm(second["id"])
        old = self.store.rule_for("2027-03-01", RULE_ID_BY_KIND["vat"])
        new = self.store.rule_for("2027-09-01", RULE_ID_BY_KIND["vat"])
        # rules 表存归一化小数（税率出口直接用）；包体里仍是分数串
        self.assertEqual(old["body"]["rate"], 0.01)
        self.assertEqual(new["body"]["rate"], 0.02)
        self.assertEqual(self.store.export_pack("pack-a")["rules"][0]["body"]["rate"], "1/100")
        self.assertEqual(old["pack_id"], "pack-a")
        self.assertEqual(new["pack_id"], "pack-b")

    def test_rule_history_ordering(self):
        for vat, eff, pid in (("1/100", "2027-01-01", "pack-a"),
                              ("2/100", "2027-07-01", "pack-b")):
            cand = self.store.propose(make_pack(pack_id=pid, vat=vat, effective_from=eff))
            self.store.confirm(cand["id"])
        history = self.store.rule_history(RULE_ID_BY_KIND["vat"])
        self.assertEqual([h["version"] for h in history], sorted(h["version"] for h in history))
        self.assertGreaterEqual(len(history), 3)     # 内置 + 两个包

    def test_rule_for_unknown(self):
        self.assertIsNone(self.store.rule_for("2027-01-01", "no-such-rule"))

    # ------------------------------------------------------------------ 影响面
    def test_impact_computes_deltas(self):
        event_id = self.led.append_event("BANK_RECEIPT", "2026-12-05",
                                         {"amount": "10000.00"})
        self.led.add_voucher("V-1", "2026-12-05", source="t", status="POSTED")
        self.led.add_posting("V-1", 1, "5001", "C", 1000000, event_id)
        res = self.store.validate(make_pack(vat="1/100"))
        impact = res.impact
        self.assertEqual(impact["tax_base"], 10000.0)
        self.assertIn("vat", impact["deltas"])
        self.assertEqual(impact["deltas"]["vat"]["rate"]["delta"], -0.02)
        self.assertEqual(impact["deltas"]["vat"]["rate"]["amount_delta"], -200.0)
        self.assertIn("增值税测算", impact["affected_reports"])

    def test_impact_empty_ledger(self):
        impact = self.store.validate(make_pack()).impact
        self.assertEqual(impact["tax_base"], 0.0)
        # 无账时只报税率变动，金额变动为 0
        self.assertEqual(impact["deltas"]["vat"]["rate"]["delta"], -0.02)
        self.assertAlmostEqual(impact["deltas"]["vat"]["rate"]["amount_delta"], 0.0)
        self.assertEqual(impact["deltas"]["surtax"]["rate"]["delta"], 0.0)

    # ------------------------------------------------------------------ 审计链
    def test_audit_chain_complete(self):
        cand = self.store.propose(make_pack())
        self.store.confirm(cand["id"], by="王秉钦")
        rows = self.store.audit(limit=50)
        actions = [r["action"] for r in rows]
        self.assertIn("PROPOSE", actions)
        self.assertIn("APPLY", actions)
        self.assertIn("IMPORT", actions)
        self.assertEqual(self.store.verify_chain(), [])

    def test_audit_chain_break_detected(self):
        cand = self.store.propose(make_pack())
        self.store.confirm(cand["id"])
        self.led.db.execute("UPDATE policy_audit SET hash='deadbeef' WHERE action='PROPOSE'")
        self.assertTrue(self.store.verify_chain())

    def test_audit_records_actor_and_detail(self):
        cand = self.store.propose(make_pack(), refs=["公告2023年第19号"])
        row = [r for r in self.store.audit(limit=50) if r["action"] == "PROPOSE"][0]
        self.assertEqual(row["actor"], "cloud-model")
        self.assertTrue(row["detail"]["valid"])
        self.assertEqual(len(row["detail"]["sha256"]), 64)

    # ------------------------------------------------------------------ 政策依据 / 离线 / 双设备
    def test_basis_rows(self):
        cand = self.store.propose(make_pack())
        self.store.confirm(cand["id"])
        rows = self.store.basis_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["doc_no"], "财政部 税务总局公告2023年第19号")
        self.assertEqual(rows[0]["status"], "ACTIVE")
        self.assertEqual(rows[0]["pack_id"], "pack-2027-q1")

    def test_offline_import_equals_cloud(self):
        pack = make_pack(pack_id="pack-offline")
        path = self.root / "pack-offline.json"
        path.write_text(json.dumps(pack, ensure_ascii=False), encoding="utf-8")
        pack_id = self.store.import_pack_file(path)
        self.assertEqual(pack_id, "pack-offline")
        self.assertEqual(self.store.export_pack(pack_id)["sha256"], pack_sha256(pack))
        cand = self.store.propose(pack)
        self.store.confirm(cand["id"])
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-offline")

    def test_two_devices_same_pack(self):
        other = Ledger(self.root / "other.db", device="dev2")
        try:
            seed_builtin_rules(other, SETTINGS)
            other_store = PolicyPackStore(other)
            pack = make_pack()
            self.store.import_pack(pack)
            other_store.import_pack(pack)
            self.assertEqual(self.store.get_pack(pack["pack_id"])["sha256"],
                             other_store.get_pack(pack["pack_id"])["sha256"])
            self.assertEqual(canonical_json(self.store.export_pack(pack["pack_id"])["basis"]),
                             canonical_json(other_store.export_pack(pack["pack_id"])["basis"]))
        finally:
            other.close()

    def test_import_then_apply_rechecks_rule_type_fields_and_dates(self):
        smuggled = make_pack(pack_id="pack-smuggled")
        smuggled["rules"] = [{
            "rule_id": "vat-levy", "kind": "TAX_RATE",
            "body": {"rate": "1/100", "threshold": 0, "unit": "元"},
            "effective_from": "2027-01-01",
        }]
        self.store.import_pack(smuggled)
        with self.assertRaisesRegex(PackError, "未授权字段|不得携带字段"):
            self.store.apply("pack-smuggled")
        self.assertEqual(self.store.get_pack("pack-smuggled")["status"], "IMPORTED")
        self.assertAlmostEqual(tax_rates(self.led, "2027-08-01")["vat_rate"], 0.03)

        incompatible = make_pack(pack_id="pack-incompatible")
        incompatible["rules"] = [{
            "rule_id": "vat-levy", "kind": "POLICY_WINDOW",
            "body": {"expires": "2027-12-31"},
        }]
        self.store.import_pack(incompatible)
        with self.assertRaisesRegex(PackError, "可执行前复核失败|不兼容"):
            self.store.apply("pack-incompatible")

        early = make_pack(pack_id="pack-early", effective_from="2027-07-01")
        early["rules"] = [{
            "rule_id": "vat-levy", "kind": "TAX_RATE",
            "effective_from": "2027-01-01", "body": {"rate": "1/100"},
        }]
        out = self.store.propose(early)
        self.assertTrue(out["valid"], out["errors"])
        self.store.confirm(out["id"])
        self.assertEqual(
            self.store.rule_for("2027-08-01", "vat-levy")["effective_from"],
            "2027-07-01",
        )

        empty = make_pack(pack_id="pack-empty-window")
        empty["effective_to"] = "2027-04-01"
        empty["rules"] = [{
            "rule_id": "vat-levy", "kind": "TAX_RATE",
            "effective_from": "2027-07-01", "body": {"rate": "1/100"},
        }]
        self.assertFalse(self.store.validate(empty).ok)

    def test_exact_reverse_binds_current_pack_and_rejects_later_rule_version(self):
        first = self.store.propose(make_pack(pack_id="pack-a", vat="1/100"))
        self.store.confirm(first["id"])
        second = self.store.propose(
            make_pack(pack_id="pack-b", vat="2/100",
                      effective_from="2027-07-01")
        )
        self.store.confirm(second["id"])
        with self.assertRaisesRegex(PackError, "精确逆转目标不一致"):
            self.store.reverse_application("pack-a")
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-b")
        version = self.store.reverse_application("pack-b")["rules"]
        self.assertTrue(version)
        self.assertEqual(self.store.active_pack()["pack_id"], "pack-a")
        self.assertTrue(
            self.led.db.execute(
                "SELECT value FROM schema_meta "
                "WHERE key='policy_settings_sync_pending'"
            ).fetchone()[0]
        )

        third = self.store.propose(
            make_pack(pack_id="pack-c", vat="3/100",
                      effective_from="2027-08-01")
        )
        self.store.confirm(third["id"])
        self.led.db.execute(
            "INSERT INTO rules(rule_id,version,kind,effective_from,"
            "effective_to,status,body_json,pack_id) VALUES"
            "('vat-levy',99,'vat','2027-09-01',NULL,'ACTIVE','{}','manual')"
        )
        self.led.db.commit()
        with self.assertRaisesRegex(PackError, "后续独立版本"):
            self.store.reverse_application("pack-c")

    # ------------------------------------------------------------------ CLI
    def test_cli(self):
        path = self.root / "pack.json"
        path.write_text(json.dumps(make_pack(), ensure_ascii=False), encoding="utf-8")
        out = json.loads(_run(policy_main, [str(self.root / "policy.db"),
                                            "--propose", str(path)]))
        self.assertTrue(out["valid"])
        db2 = self.root / "cli.db"
        led = Ledger(db2, device="cli")
        seed_builtin_rules(led, SETTINGS)
        led.close()
        self.assertEqual(policy_main([str(db2), "--list"]), 0)
        cand = _run(policy_main, [str(db2), "--propose", str(path)])
        cand_id = json.loads(cand)["id"]
        self.assertEqual(policy_main([str(db2), "--confirm", cand_id, "--by", "王先生"]), 0)
        self.assertEqual(policy_main([str(db2), "--audit"]), 0)
        self.assertEqual(policy_main([str(db2), "--verify"]), 0)
        self.assertEqual(policy_main([str(db2), "--basis"]), 0)
        self.assertEqual(policy_main([str(db2), "--rule-for", "2027-06-01",
                                      RULE_ID_BY_KIND["vat"]]), 0)
        self.assertEqual(policy_main([str(db2), "--candidates"]), 0)
        self.assertEqual(policy_main([str(db2), "--rollback", "pack-2027-q1"]), 0)
        self.assertEqual(policy_main([str(db2)]), 0)


def _run(fn, args):
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        fn(args)
    return buf.getvalue()


if __name__ == "__main__":
    unittest.main()
