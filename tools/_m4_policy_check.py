#!/usr/bin/env python3
"""M4 政策包端到端冒烟：候选 → 人工确认 → 生效 → 回滚 → 回放 → 审计链。

    ../.venv/bin/python tools/_m4_policy_check.py

输出 JSON + `POLICY PASS` / `POLICY FAIL`。任何断言失败都进 failures。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ledger import Ledger                       # noqa: E402
from policy_pack import PACK_KINDS, PolicyPackStore, pack_sha256   # noqa: E402
from tax_rules import RULE_ID_BY_KIND, seed_builtin_rules, tax_rates  # noqa: E402

SETTINGS = {
    "company": {"name": "政策包冒烟公司"},
    "tax": {"vat_rate": 0.03, "surcharge_rate": 0.06, "cit_rate": 0.05,
            "vat_monthly_exemption_threshold": 100000.0,
            "vat_quarterly_exemption_threshold": 300000.0,
            "vat_filing_frequency": "按季", "cit_filing_frequency": "按季",
            "stamp_duty_filing_frequency": "按季", "cit_taxable_threshold": 3000000.0},
    "accounting": {"opening_date": "2026-01-01", "standard": "小企业会计准则"},
}


def pack(vat="1/100", pack_id="pack-2027-q1", version="2027.1", eff="2027-01-01"):
    return {
        "pack_id": pack_id, "version": version, "issued_at": "2026-12-01",
        "effective_from": eff,
        "basis": [{"doc_no": "财政部 税务总局公告2023年第19号",
                   "title": "小规模纳税人减免增值税", "date": "2023-08-02",
                   "expires": "2027-12-31"}],
        "rules": [
            {"rule_id": RULE_ID_BY_KIND["vat"], "kind": "TAX_RATE",
             "effective_from": eff, "body": {"rate": vat, "note": "3% 减按 1%"}},
            {"rule_id": RULE_ID_BY_KIND["surtax"], "kind": "TAX_RATE",
             "effective_from": eff, "body": {"rate": "6/100"}},
        ],
    }


# 规范 §4 的负向用例（≥15）：每一项都必须被校验器拒收
NEGATIVE = {
    "缺 pack_id": lambda p: p.pop("pack_id"),
    "缺 version": lambda p: p.pop("version"),
    "缺 effective_from": lambda p: p.pop("effective_from"),
    "空 rules": lambda p: p.update(rules=[]),
    "rule 缺 rule_id": lambda p: p["rules"][0].pop("rule_id"),
    "rule kind 非法": lambda p: p["rules"][0].update(kind="VIBES"),
    "rule 缺 body": lambda p: p["rules"][0].pop("body"),
    "空 basis": lambda p: p.update(basis=[]),
    "basis 缺文号": lambda p: p["basis"][0].pop("doc_no"),
    "basis 缺日期": lambda p: p["basis"][0].pop("date"),
    "basis 日期晚于生效日": lambda p: p["basis"][0].update(date="2028-05-01"),
    "税率不是比率": lambda p: p["rules"][0]["body"].update(rate="很多"),
    "税率超 1": lambda p: p["rules"][0]["body"].update(rate="5/2"),
    "阈值为负": lambda p: p["rules"].append(
        {"rule_id": "t", "kind": "THRESHOLD", "body": {"monthly": -1}}),
    "阈值非整数": lambda p: p["rules"].append(
        {"rule_id": "t", "kind": "THRESHOLD", "body": {"monthly": 1.5}}),
    "科目映射不存在": lambda p: p["rules"].append(
        {"rule_id": "m", "kind": "SUBJECT_MAP", "body": {"sub": "9999"}}),
    "同版本不同内容": None,        # 需要预置同 pack_id/version 的包
}


def main() -> int:
    failures: list = []
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    led = Ledger(root / "policy.db", device="m4")
    seed_builtin_rules(led, SETTINGS)
    store = PolicyPackStore(led)

    # 1 校验器：正例通过 + 17 个负例全部拒收
    if not store.validate(pack()).ok:
        failures.append("合法包被拒")
    negative_ok = 0
    for label, mutate in NEGATIVE.items():
        candidate = pack()
        if mutate is None:
            store.import_pack(pack(vat="1/100"))
            candidate = pack(vat="2/100")
        else:
            mutate(candidate)
        if not store.validate(candidate).ok:
            negative_ok += 1
        else:
            failures.append(f"负例未被拒：{label}")

    # 2 候选 → 确认 → 生效
    bad = pack(pack_id="pack-bad")
    bad["basis"] = []
    bad_cand = store.propose(bad)
    if bad_cand["valid"]:
        failures.append("缺文号的候选竟通过校验")
    cand = store.propose(pack())
    if not cand["valid"]:
        failures.append(f"合法候选未通过：{cand['errors']}")
    result = store.confirm(cand["id"], by="王秉钦", signature="sig-m4")
    if not result["applied"]:
        failures.append("确认未生效")
    if tax_rates(led, "2027-06-01")["vat_rate"] != 0.01:
        failures.append("生效后税率未变")
    if tax_rates(led, "2026-06-01")["vat_rate"] != 0.03:
        failures.append("生效日前税率被改写")

    # 3 第二个包生效
    second = store.propose(pack(vat="2/100", pack_id="pack-2027-q3",
                                version="2027.3", eff="2027-07-01"))
    store.confirm(second["id"], by="王秉钦")
    if store.active_pack()["pack_id"] != "pack-2027-q3":
        failures.append("第二个包未生效")
    if store.get_pack("pack-2027-q1")["status"] != "RETIRED":
        failures.append("旧包未退休")

    # 4 回放：按事件日期取当时生效版本（回滚前，两个包的窗口都在）
    old_rule = store.rule_for("2027-03-01", RULE_ID_BY_KIND["vat"])
    new_rule = store.rule_for("2027-09-01", RULE_ID_BY_KIND["vat"])
    if not old_rule or not new_rule:
        failures.append("回放取不到规则")
    elif old_rule["body"]["rate"] == new_rule["body"]["rate"]:
        failures.append(f"回放未按日期区分：{old_rule} / {new_rule}")
    replay = {"2027-03": (old_rule or {}).get("body", {}).get("rate"),
              "2027-09": (new_rule or {}).get("body", {}).get("rate")}

    # 5 回滚
    back = store.rollback("pack-2027-q1", by="王秉钦")
    if back["rolled_back_to"] != "pack-2027-q1":
        failures.append("回滚未回到旧包")
    if tax_rates(led, "2027-09-01")["vat_rate"] != 0.01:
        failures.append("回滚后税率未还原")

    # 6 审计链
    actions = [a["action"] for a in store.audit(limit=200)]
    for needed in ("PROPOSE", "APPLY", "ROLLBACK", "IMPORT"):
        if needed not in actions:
            failures.append(f"审计缺 {needed}")
    breaks = store.verify_chain()
    if breaks:
        failures.append(f"审计链断裂：{breaks[:3]}")

    # 7 离线导入 = 在线；双设备同包 sha 一致
    pack_file = root / "pack-2027-q1.json"
    pack_file.write_text(json.dumps(pack(), ensure_ascii=False), encoding="utf-8")
    offline_id = store.import_pack_file(pack_file)
    if offline_id != "pack-2027-q1":
        failures.append("离线导入 pack_id 不符")
    other = Ledger(root / "other.db", device="dev2")
    try:
        seed_builtin_rules(other, SETTINGS)
        other_store = PolicyPackStore(other)
        other_store.import_pack(pack())
        if (other_store.get_pack("pack-2027-q1")["sha256"]
                != store.get_pack("pack-2027-q1")["sha256"]):
            failures.append("双设备 sha256 不一致")
    finally:
        other.close()

    # 8 政策依据表
    basis = store.basis_rows()
    if not basis or basis[0]["doc_no"] != "财政部 税务总局公告2023年第19号":
        failures.append("政策依据表异常")

    led.close()
    tmp.cleanup()

    out = {"pack_kinds": len(PACK_KINDS), "negative_cases": negative_ok,
           "negative_total": len(NEGATIVE), "replay_rates": replay,
           "audit_actions": sorted(set(actions)),
           "basis_rows": len(basis),
           "sha256": pack_sha256(pack())[:16],
           "failures": failures}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    print("POLICY PASS" if not failures else "POLICY FAIL")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
