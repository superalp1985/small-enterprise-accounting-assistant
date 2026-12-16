#!/usr/bin/env python3
"""M6 门禁：在线模式（同步中枢 + 断网降级 + 云端政策候选 + 面板接线）。

    ../.venv/bin/python tools/verify_m6.py

检查项
  1 规范落地：sync_server.py + policy_cloud.py + modules/sync_module.py + main.py 接线
  2 全量测试 ≥ MIN_TESTS 且全绿
  3 端到端冒烟：两设备推送 → 拉取合并 → 冲突裁决 → 候选确认（M6 PASS）
  4 中枢路由齐备 + 错误语义（未知路由 404 / 坏 JSON 400 / 缺 device 400）
  5 云端候选强校验器负向 ≥ MIN_NEGATIVE（缺文号 / 超范围 / 幻觉字段必须被拒）
  6 断网降级两条路径（推包 + 拉包）都通
  7 政策候选人工确认链：propose → confirm → apply → ACTIVE + 审计链无断裂
  8 报表未被破坏：黄金快照（v2 产出）0 差异
  9 非 GUI 覆盖率 ≥ MIN_COVERAGE
 10 v2 新模块（含 sync_server / policy_cloud）≥ MIN_V2
 11 同步面板逻辑覆盖（modules/sync_module.py）≥ MIN_PANEL
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
MIN_TESTS = 718
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
MIN_PANEL = 30.0
MIN_NEGATIVE = 15
OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,v2_projection.py,"
              "reporting.py,tax_rules.py,event_entry.py,policy_pack.py,sync_pack.py,"
              "sync_server.py,policy_cloud.py")
PANEL_FUNCS = ("ledger_path", "open_ledger", "summary", "export", "import_back",
               "hub_status", "push_to_hub", "pull_from_hub", "propose_candidate",
               "decide_candidate", "conflicts", "resolve", "pending_candidates",
               "to_text")
PANEL_MODULE = "modules/sync_module.py"


def _missing_lines(report_text: str) -> set:
    """解析 coverage report --show-missing 的 Missing 列。"""
    out = set()
    for line in report_text.splitlines():
        if not line.startswith(PANEL_MODULE):
            continue
        idx = line.rfind("  ")
        cells = line[idx:].strip().split()
        if len(cells) < 4:
            continue
        for part in " ".join(cells[3:]).split(","):
            if "-" in part:
                a, b = part.split("-", 1)
                out.update(range(int(a), int(b) + 1))
            elif part.isdigit():
                out.add(int(part))
    return out


def _func_range(lines: list, name: str):
    start = None
    for i, line in enumerate(lines):
        if line.startswith(f"def {name}("):
            start = i + 1
            indent = len(line) - len(line.lstrip())
            for j in range(i + 1, len(lines)):
                nxt = lines[j]
                if (nxt.strip() and not nxt.lstrip().startswith(("#", '\"\"\"'))
                        and (len(nxt) - len(nxt.lstrip())) <= indent):
                    return start, j
            return start, len(lines)
    return None, None


ROUTES = ("/health", "/sync", "/events", "/packs", "/conflicts",
          "/conflicts/resolve", "/bundle/export", "/bundle/import",
          "/policy/candidate", "/docs")

RESULTS: list = []


def run(args, timeout=2400):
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


def pct(text: str) -> float:
    for line in text.splitlines():
        if line.strip().startswith("TOTAL"):
            m = re.search(r"(\d+)%", line)
            if m:
                return float(m.group(1))
    m = re.search(r"(\d+)%", text)
    return float(m.group(1)) if m else 0.0


def main() -> int:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    if str(REPO / "tests") not in sys.path:
        sys.path.insert(0, str(REPO / "tests"))

    # ---------- 1 规范落地 ----------
    import sync_server as ss
    import policy_cloud as pc
    from modules import sync_module as sm
    main_src = (REPO / "main.py").read_text(encoding="utf-8")
    wired = ("import sync_module" in main_src and "self.b_sync" in main_src
             and 'module_name == "sync"' in main_src
             and '"sync": self.b_sync' in main_src)
    missing_funcs = [f for f in ("export", "import_back", "push_to_hub",
                                 "pull_from_hub", "propose_candidate",
                                 "decide_candidate", "resolve", "summary")
                     if not hasattr(sm, f)]
    check("规范落地：中枢 + 云端候选 + 面板 + main.py 接线",
          (REPO / "sync_server.py").exists() and (REPO / "policy_cloud.py").exists()
          and wired and not missing_funcs,
          f"接线={wired}；面板缺函数={missing_funcs or '无'}；路由={len(ROUTES)}")

    # ---------- 2 全量测试 ----------
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests", out + err)
    n = int(m.group(1)) if m else 0
    check(f"全量测试 {n} 用例全绿（≥{MIN_TESTS}）", code == 0 and n >= MIN_TESTS,
          last_line(out + err))

    # ---------- 3–7 冒烟与中枢 ----------
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    hub = server = thread = None
    led_a = led_b = None
    try:
        hub = ss.HubStore(root / "hub.db")
        server = ss.serve(hub, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        from ledger import Ledger
        import types
        from events import EventEngine
        import sync_pack as sp
        from test_sync_pack import build_v1

        v1 = build_v1(root)
        led_a, _ = sm.open_ledger(types.SimpleNamespace(data_dir=str(v1)),
                                  device="DEV-A")
        led_b = Ledger(root / "b.db", device="DEV-B")
        client_a = ss.SyncClient(led_a, base)
        client_b = ss.SyncClient(led_b, base)

        # 4 路由与错误语义
        docs = client_a.get("/docs")
        health = client_a.health()
        s404, b404, _ = client_a._request("GET", "/nope")
        s400, b400, _ = client_a._request("POST", "/sync", body=None, raw=b"{bad")
        s400b, b400b, _ = client_a._request("POST", "/sync", body={"events": []})
        check("中枢路由齐备 + 错误语义",
              all(r in docs["routes"] for r in ROUTES) and health["ok"]
              and s404 == 404 and s400 == 400 and s400b == 400,
              f"路由={len(docs['routes'])}；404={s404}；坏 JSON={s400}；缺 device={s400b}")

        # 3 两设备推送 → 拉取合并
        res_a = client_a.push()
        EventEngine(led_b).post("BANK_RECEIPT",
                                {"date": "2026-02-03", "amount": "1000.00",
                                 "counterparty": "丙方", "note": "门禁"},
                                occurred_at="2026-02-03")
        res_b = client_b.push()
        merged = client_a.pull_and_merge()
        check("两设备推送 + 客户端拉取合并",
              res_a["added"] >= 1 and res_b["added"] >= 1
              and merged["merged"]["added"] >= 1 and merged["violations"] == []
              and hub.ledger.invariants() == [],
              f"push={res_a['added']}/{res_b['added']} "
              f"pull={merged['merged']['added']} 中枢违例={hub.ledger.invariants()}")

        # 迁移包（HTTP）
        dest = root / "hub.zip"
        exported = client_a.export_bundle(dest)
        imported = client_b.import_bundle_remote(dest)
        check("中枢导出/导入迁移包（幂等）",
              not sp.verify_bundle(dest) and imported["merged"]["added"] == 0,
              f"事件={exported['events']} 校验={sp.verify_bundle(dest)}")

        # 冲突裁决
        rows = sp.event_rows(led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps(
            {"template": "BANK_RECEIPT",
             "params": {"date": "2026-03-01", "amount": "66.66", "note": "远端",
                        "counterparty": "戊方"},
             "legs": [], "occurred_at": "2026-03-01"}, ensure_ascii=False)
        target["payload_sha256"] = "9" * 64
        sp.merge_events(hub.ledger, [target], replay=False)
        items = client_a.conflicts()
        resolved = []
        for item in items:
            resolved.append(client_a.resolve(item["conflict_id"], "REMOTE",
                                             by="王秉钦"))
        check("冲突路由 + 人工裁决后清零",
              len(items) >= 1 and client_a.conflicts() == []
              and all(r.get("replayed") for r in resolved)
              and hub.ledger.invariants() == [],
              f"冲突={len(items)} 裁决={len(resolved)} 残留={len(client_a.conflicts())}")

        # 6 断网降级
        dead = ss.SyncClient(led_b, "http://127.0.0.1:1", timeout=1.0)
        off_push = dead.push_or_bundle(root / "off.zip")
        off_pull = dead.pull_or_bundle(root / "off.zip")
        check("断网降级：推包 + 拉包",
              off_push["mode"] == "offline-bundle"
              and off_pull["mode"] == "offline-bundle"
              and (root / "off.zip").is_file()
              and not sp.verify_bundle(root / "off.zip"),
              f"{off_push['mode']} / {off_pull['mode']}")

        # 5 负向用例
        from _m6_check import negative_cases
        neg, neg_total = negative_cases()
        check(f"云端候选强校验器负向 {neg}/{neg_total}（≥{MIN_NEGATIVE}）",
              neg >= MIN_NEGATIVE, f"拒例={neg}，用例={neg_total}")

        # 7 候选确认链 + 审计
        from _m6_check import POLICY_TEXT
        cand = sm.propose_candidate(led_a, POLICY_TEXT, use_llm=False)
        decided = sm.decide_candidate(led_a, cand["candidate_id"], "CONFIRM",
                                      by="王秉钦")
        from policy_pack import PolicyPackStore
        store = PolicyPackStore(led_a)
        breaks = store.verify_chain()
        active = [r["pack_id"] for r in led_a.db.execute(
            "SELECT pack_id FROM policy_packs WHERE status='ACTIVE'")]
        check("政策候选：propose → 人确认 → 生效 + 审计链",
              bool(cand["candidate_id"]) and bool(active) and not breaks,
              f"候选={cand['candidate_id']} 生效={active} 审计断链={breaks}")

        # 3 端到端冒烟脚本
        code_s, out_s, err_s = run([PY, "tools/_m6_check.py"])
        check("端到端冒烟 M6 PASS", code_s == 0 and '"failures": []' in out_s,
              last_line(out_s) if code_s else (err_s.strip().splitlines() or [""])[-1])
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        for led in (hub.ledger if hub else None, led_a, led_b):
            try:
                if led:
                    led.close()
            except Exception:
                pass
        shutil.rmtree(tmp.name, ignore_errors=True)

    # ---------- 8 黄金快照 ----------
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（在线模式不破坏报表）", code_g == 0,
          last_line(out_g + err_g))

    # ---------- 9–10 覆盖率 ----------
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest",
         "discover", "-s", "tests"])
    _, out9, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    cov9 = pct(out9)
    check(f"非 GUI 覆盖率 {cov9:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov9 >= MIN_COVERAGE,
          last_line(out9))

    _, out10, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    cov10 = pct(out10)
    check(f"v2 新模块覆盖率 {cov10:.0f}% ≥ {MIN_V2:.0f}%", cov10 >= MIN_V2,
          last_line(out10))

    # ---------- 11 面板逻辑函数逐行覆盖 ----------
    run([PY, "-m", "coverage", "run", "--include=modules/sync_module.py",
         "-m", "unittest", "discover", "-s", "tests", "-p", "test_sync_module.py"])
    _, out11, _ = run([PY, "-m", "coverage", "report",
                       "--include=modules/sync_module.py", "--show-missing"])
    cov11 = pct(out11)
    panel_src = (REPO / "modules" / "sync_module.py").read_text(encoding="utf-8")
    missing = _missing_lines(out11)
    holes = []
    for fname in PANEL_FUNCS:
        start, end = _func_range(panel_src.splitlines(), fname)
        if start is None:
            holes.append(f"{fname} 找不到")
            continue
        bad = [n for n in missing if start <= n <= end]
        if bad:
            holes.append(f"{fname} 未覆盖 {bad}")
    check(f"同步面板逻辑函数全绿（总覆盖 {cov11:.0f}% ≥ {MIN_PANEL:.0f}%，"
          f"GUI 构建占大头）",
          not holes and cov11 >= MIN_PANEL,
          "; ".join(holes) or f"逻辑函数={len(PANEL_FUNCS)} 全覆盖")

    passed = sum(1 for ok, _n, _d in RESULTS if ok)
    for ok, name, detail in RESULTS:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    print(f"\n{passed}/{len(RESULTS)} PASS")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
