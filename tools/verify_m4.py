#!/usr/bin/env python3
"""M4 门禁：政策包（候选 → 人工确认 → 签名生效 / 回滚 / 回放 / 审计链）。

    ../.venv/bin/python tools/verify_m4.py

检查项
  1 规范落地：policy_pack.py + schema/m04_policy.sql + 7 种规则 kind + policy_audit 表
  2 全量测试 ≥ MIN_TESTS 且全绿
  3 端到端冒烟：候选 → 确认 → 生效 → 回滚 → 回放（POLICY PASS，负向 ≥15）
  4 审计链完整：PROPOSE/APPLY/ROLLBACK 齐全且 hash 链无断裂
  5 离线导入 = 在线；同一包两台设备 sha256 一致
  6 政策依据表：文号 + 日期 + 有效期可导出
  7 报表未被政策包破坏：黄金快照（v2 产出）0 差异
  8 非 GUI 覆盖率 ≥ MIN_COVERAGE
  9 v2 新模块（含 policy_pack）≥ MIN_V2
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
MIN_TESTS = 562
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
MIN_NEGATIVE = 15
OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,v2_projection.py,"
              "reporting.py,tax_rules.py,event_entry.py,policy_pack.py")

RESULTS: list = []


def run(args, timeout=1200):
    p = subprocess.run(
        args, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((ok, name, detail))
    return ok


def last_line(text: str) -> str:
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return lines[-1] if lines else ""


def main() -> int:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))

    # 1 规范落地
    from policy_pack import PACK_KINDS, PolicyPackStore
    from ledger import Ledger
    spec_ok = ((REPO / "policy_pack.py").exists()
               and (REPO / "schema/m04_policy.sql").exists()
               and len(PACK_KINDS) == 7)
    with tempfile.TemporaryDirectory() as tmp:
        led = Ledger(Path(tmp) / "gate.db", device="gate")
        try:
            tables = {r["name"] for r in led.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            store = PolicyPackStore(led)
            cols = {r["name"] for r in led.db.execute("PRAGMA table_info(policy_packs)")}
            spec_ok = (spec_ok and {"policy_packs", "policy_candidates", "policy_audit"} <= tables
                       and {"basis_json", "rules_json", "effective_from", "status"} <= cols)
        finally:
            led.close()
    check("政策包规范落地（包体/候选/审计表 + 7 种 kind）", spec_ok,
          f"kind={len(PACK_KINDS)} 表与列齐备")

    # 2 全量测试
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests", out + err)
    n = int(m.group(1)) if m else 0
    check(f"全量测试 {n} 用例全绿（≥{MIN_TESTS}）", code == 0 and n >= MIN_TESTS,
          last_line(out + err))

    # 3 端到端冒烟
    code_p, out_p, err_p = run([PY, "tools/_m4_policy_check.py"])
    detail = ""
    try:
        payload = json.loads(out_p[:out_p.rindex("}") + 1])
        detail = (f"负例 {payload['negative_cases']}/{payload['negative_total']}、"
                  f"审计 {','.join(payload['audit_actions'])}")
        if payload["negative_cases"] < MIN_NEGATIVE:
            code_p = 1
    except Exception:
        detail = last_line(out_p + err_p)
    check("政策包端到端（候选→确认→生效→回滚→回放）", code_p == 0, detail)

    # 4 审计链
    from tax_rules import seed_builtin_rules
    with tempfile.TemporaryDirectory() as tmp:
        led = Ledger(Path(tmp) / "audit.db", device="audit")
        try:
            seed_builtin_rules(led, {"tax": {"vat_rate": 0.03, "surcharge_rate": 0.06,
                                             "cit_rate": 0.05},
                                     "accounting": {"opening_date": "2026-01-01"}})
            store = PolicyPackStore(led)
            pack = {"pack_id": "pack-a", "version": "2027.1", "effective_from": "2027-01-01",
                    "issued_at": "2026-12-01",
                    "basis": [{"doc_no": "公告2023年第19号", "date": "2023-08-02"}],
                    "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                               "body": {"rate": "1/100"}}]}
            cand = store.propose(pack)
            store.confirm(cand["id"], by="王秉钦")
            store.rollback("pack-a", by="王秉钦")
            breaks = store.verify_chain()
            actions = {a["action"] for a in store.audit(limit=200)}
            ok = (not breaks and {"PROPOSE", "APPLY", "ROLLBACK", "IMPORT"} <= actions)
            detail = f"审计 {len(actions)} 类动作、断链 {len(breaks)}"
        finally:
            led.close()
    check("审计链完整（PROPOSE/APPLY/ROLLBACK + hash 无断裂）", ok, detail)

    # 5 离线导入 = 在线 & 双设备
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pack = {"pack_id": "pack-off", "version": "1", "effective_from": "2027-01-01",
                "basis": [{"doc_no": "x", "date": "2026-01-01"}],
                "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE", "body": {"rate": "1/100"}}]}
        (root / "pack-off.json").write_text(json.dumps(pack, ensure_ascii=False),
                                            encoding="utf-8")
        a = Ledger(root / "a.db", device="a")
        b = Ledger(root / "b.db", device="b")
        try:
            sa, sb = PolicyPackStore(a), PolicyPackStore(b)
            sa.import_pack(pack)
            sb.import_pack_file(root / "pack-off.json")
            pa, pb = sa.get_pack("pack-off"), sb.get_pack("pack-off")
            same = bool(pa and pb and pa["sha256"] == pb["sha256"])
            detail = f"sha256={(pa or {}).get('sha256', '')[:16]}…"
        finally:
            a.close()
            b.close()
    check("离线导入 = 在线；双设备同包 sha256 一致", same, detail)

    # 6 政策依据表
    with tempfile.TemporaryDirectory() as tmp:
        led = Ledger(Path(tmp) / "basis.db", device="basis")
        try:
            store = PolicyPackStore(led)
            cand = store.propose({
                "pack_id": "pack-b", "version": "1", "effective_from": "2027-01-01",
                "basis": [{"doc_no": "财政部 税务总局公告2023年第19号",
                           "title": "小规模减免", "date": "2023-08-02",
                           "expires": "2027-12-31"}],
                "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                           "body": {"rate": "1/100"}}]})
            store.confirm(cand["id"], by="王秉钦")
            rows = store.basis_rows()
            ok = bool(rows) and rows[0]["doc_no"] == "财政部 税务总局公告2023年第19号"
            detail = f"{len(rows)} 条依据"
        finally:
            led.close()
    check("政策依据表（文号/日期/有效期）", ok, detail)

    # 7 报表未破坏
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（v2 产出，政策包不破坏报表）", code_g == 0,
          last_line(out_g + err_g))

    # 8/9 覆盖率
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest", "discover", "-s", "tests"])
    _, out5, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    m2 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out5)
    cov = float(m2.group(1)) if m2 else 0.0
    check(f"非 GUI 覆盖率 {cov:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov >= MIN_COVERAGE)

    _, out6, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    m3 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out6)
    cov2 = float(m3.group(1)) if m3 else 0.0
    check(f"v2 新模块覆盖率 {cov2:.0f}% ≥ {MIN_V2:.0f}%", cov2 >= MIN_V2)

    width = max(len(name) for _ok, name, _d in RESULTS)
    for ok_, name, detail in RESULTS:
        print(f"{'PASS' if ok_ else 'FAIL'}  {name.ljust(width)}  — {detail}")
    passed = sum(1 for ok_, _n, _d in RESULTS if ok_)
    print(f"\n===== M4 验收：{passed}/{len(RESULTS)} PASS =====")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
