#!/usr/bin/env python3
"""M5 门禁：迁移包与双向同步（一键迁出 / 迁回 / 事件并集 / 冲突人工裁决）。

    ../.venv/bin/python tools/verify_m5.py

检查项
  1 规范落地：sync_pack.py + schema/m05_sync.sql + sync_conflicts 表 + 四个冲突种类
  2 全量测试 ≥ MIN_TESTS 且全绿
  3 端到端冒烟：导出 → 校验 → 导入 → 两设备并集 → 冲突裁决（SYNC PASS）
  4 篡改一字节即拒（manifest sha256 全量校验生效）
  5 导入两次幂等 + 不变量 0 违例
  6 两设备事件并集；增量包只带 since_seq 之后的新事件
  7 报表未被迁移包破坏：黄金快照（v2 产出）0 差异
  8 非 GUI 覆盖率 ≥ MIN_COVERAGE
  9 v2 新模块（含 sync_pack）≥ MIN_V2
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
MIN_TESTS = 595
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,v2_projection.py,"
              "reporting.py,tax_rules.py,event_entry.py,policy_pack.py,sync_pack.py")
REQUIRED_FUNCS = ("export_bundle", "verify_bundle", "import_bundle", "merge_events",
                  "replay_event", "sync_payload", "apply_sync", "conflicts",
                  "resolve_conflict", "migration_log", "event_rows")

RESULTS: list = []


def run(args, timeout=1800):
    p = subprocess.run(
        args, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((ok, name, detail))
    return ok


def pct(text: str) -> float:
    """取覆盖率 TOTAL 行的百分比（不是第一个模块行）。"""
    for line in text.splitlines():
        if line.strip().startswith("TOTAL"):
            m = re.search(r"(\d+)%", line)
            if m:
                return float(m.group(1))
    m = re.search(r"(\d+)%", text)
    return float(m.group(1)) if m else 0.0


def last_line(text: str) -> str:
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return lines[-1] if lines else ""


def main() -> int:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    if str(REPO / "tests") not in sys.path:
        sys.path.insert(0, str(REPO / "tests"))

    # ---------- 1 规范落地 ----------
    import sync_pack
    missing = [f for f in REQUIRED_FUNCS if not hasattr(sync_pack, f)]
    sql = (REPO / "schema" / "m05_sync.sql")
    kinds = {sync_pack.CONFLICT_PAYLOAD, sync_pack.CONFLICT_SEQ,
             sync_pack.CONFLICT_REPLAY, sync_pack.CONFLICT_PACK, sync_pack.CONFLICT_SCHEMA}
    check("规范落地：sync_pack.py + m05_sync.sql + 5 类冲突 + API 齐全",
          not missing and sql.exists() and len(kinds) == 5,
          f"缺函数={missing or '无'}；冲突种类={len(kinds)}")

    # ---------- 2 全量测试 ----------
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests", out + err)
    n = int(m.group(1)) if m else 0
    check(f"全量测试 {n} 用例全绿（≥{MIN_TESTS}）", code == 0 and n >= MIN_TESTS,
          last_line(out + err))

    # ---------- 3–6 冒烟 ----------
    import sync_pack as sp
    from events import EventEngine
    from ledger import Ledger
    from migrate_v1_v2 import migrate
    from test_sync_pack import build_v1

    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    led_a = led_b = None
    try:
        v1 = build_v1(root)
        led_a = Ledger(root / "a.db", device="DEV-A")
        migrate(v1, root / "a.db", device="DEV-A")
        led_b = Ledger(root / "b.db", device="DEV-B")
        bundle = root / "full.zip"
        manifest = sp.export_bundle(led_a, bundle, note="M5 门禁")
        errors = sp.verify_bundle(bundle)
        check("整包导出与校验（manifest 登记全部文件）",
              not errors and manifest["event_count"] > 0
              and {e["path"] for e in manifest["files"]} >= {sp.EVENTS_FILE, sp.SNAPSHOT},
              f"事件={manifest['event_count']} 文件={len(manifest['files'])} 错误={errors}")

        # 4 篡改
        with zipfile.ZipFile(bundle) as zf:
            names = zf.namelist()
            body = zf.read(sp.EVENTS_FILE)
        tampered = root / "tampered.zip"
        with zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                data = (body[:-1] + bytes([body[-1] ^ 0x01])) if name == sp.EVENTS_FILE \
                    else zipfile.ZipFile(bundle).read(name)
                zf.writestr(name, data)
        terr = sp.verify_bundle(tampered)
        check("篡改一字节即拒", any("sha256 不符" in e for e in terr), f"{terr[:2]}")

        # 5 导入 + 幂等 + 不变量
        out1 = sp.import_bundle(led_b, bundle)
        out2 = sp.import_bundle(led_b, bundle)
        check("导入两次幂等 + 不变量 0 违例",
              out1["merged"]["added"] == manifest["event_count"]
              and out2["merged"]["added"] == 0
              and out2["merged"]["skipped"] == manifest["event_count"]
              and out2["violations"] == [],
              f"added={out1['merged']['added']}/{out2['merged']['added']} "
              f"replayed={out1['merged']['replayed']} violations={out2['violations']}")

        # 6 两设备并集 + 增量
        EventEngine(led_b).post("BANK_RECEIPT",
                                {"date": "2026-02-03", "amount": "1000.00",
                                 "counterparty": "丙方", "note": "门禁"},
                                occurred_at="2026-02-03")
        res = sp.apply_sync(led_a, sp.sync_payload(led_b, device_id="DEV-B"))
        devices = sorted({r["device_id"] for r in sp.event_rows(led_a)})
        last = max(r["seq"] for r in sp.event_rows(led_a, device="DEV-A"))
        inc = sp.export_bundle(led_a, root / "inc.zip", since_seq=last)
        check("两设备事件并集 + 增量包只带新事件",
              res["added"] >= 1 and devices == ["DEV-A", "DEV-B"]
              and inc["kind"] == "incremental" and inc["event_count"] == 0
              and sp.verify_bundle(root / "inc.zip") == [],
              f"merged={res['added']} devices={devices} 增量事件={inc['event_count']}")

        # 冲突裁决（人工二选一）
        rows = sp.event_rows(led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps(
            {"template": "BANK_RECEIPT",
             "params": {"date": "2026-03-01", "amount": "66.66", "note": "远端",
                        "counterparty": "戊方"},
             "legs": [], "occurred_at": "2026-03-01"}, ensure_ascii=False)
        target["payload_sha256"] = "9" * 64
        sp.merge_events(led_a, [target], replay=False)
        open_c = sp.conflicts(led_a)
        for c in open_c:
            sp.resolve_conflict(led_a, c["conflict_id"], "REMOTE"
                                if c["kind"] == sp.CONFLICT_PAYLOAD else "LOCAL",
                                by="王秉钦")
        check("冲突落队列 + 人工二选一后清零",
              len(open_c) >= 1 and sp.conflicts(led_a) == [] and led_a.invariants() == [],
              f"冲突={len(open_c)} 处理={len(open_c)} 残留={len(sp.conflicts(led_a))}")

        # 3 端到端冒烟脚本
        code_s, out_s, err_s = run([PY, "tools/_m5_sync_check.py"])
        check("端到端冒烟 SYNC PASS", code_s == 0 and '"failures": []' in out_s,
              last_line(out_s) if code_s else (err_s.strip().splitlines() or [""])[-1])
    finally:
        for led in (led_a, led_b):
            try:
                if led:
                    led.close()
            except Exception:
                pass
        import shutil
        shutil.rmtree(tmp.name, ignore_errors=True)

    # ---------- 7 黄金快照 ----------
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（迁移包不破坏报表）", code_g == 0, last_line(out_g + err_g))

    # ---------- 8–9 覆盖率 ----------
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest",
         "discover", "-s", "tests"])
    _, out8, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    cov8 = pct(out8)
    check(f"非 GUI 覆盖率 {cov8:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov8 >= MIN_COVERAGE,
          last_line(out8))

    _, out9, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    cov9 = pct(out9)
    check(f"v2 新模块覆盖率 {cov9:.0f}% ≥ {MIN_V2:.0f}%", cov9 >= MIN_V2,
          last_line(out9))

    passed = sum(1 for ok, _n, _d in RESULTS if ok)
    for ok, name, detail in RESULTS:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    print(f"\n{passed}/{len(RESULTS)} PASS")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
