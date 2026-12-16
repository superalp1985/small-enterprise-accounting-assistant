#!/usr/bin/env python3
"""M8.5 性能基线：1 万事件录入 → 重放派生 → 30 表导出。

    ../.venv/bin/python tools/perf_baseline.py [--events 10000] [--json OUT]

量四段墙钟耗时：
  1 event_append   —— 真实入口 EventEntryController.submit（校验 + 自动填充 + 落库）
  2 rebuild        —— 余额重算 + 不变量校验
  3 projection     —— v2 事件投影回 v1 数据目录
  4 export30       —— tools/golden.py --check --via-v2（全周期 30 表验收）

阈值在 THRESHOLDS，超阈值非零退出。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
PY = sys.executable

# 阈值随事件数缩放：录入/重放/投影都是 O(n)，30 表导出与数据量无关。
# (每事件秒数上限, 固定开销上限)
PER_EVENT = {
    "event_append": (0.020, 5.0),     # 含校验 + 自动填充 + 落库
    "rebuild": (0.002, 2.0),          # 余额重算 + 不变量
    "projection": (0.002, 5.0),       # 投影回 v1 数据目录
}
FIXED = {"export30": 300.0}           # 30 表全周期验收


def thresholds_for(events: int) -> Dict[str, float]:
    out = {k: round(per * events + fixed, 1)
           for k, (per, fixed) in PER_EVENT.items()}
    out.update(FIXED)
    return out


def pick_types(controller, limit: int = 12) -> List[str]:
    """挑**试提交能过**的事件类型（覆盖面尽量广）。

    先各试一笔再入选：CUSTOM 要先注册自定义模板、REVERSAL/ADJUSTMENT
    要先有一张原凭证 —— 光看 `validate()` 会放它们进来，然后在 1 万笔
    里反复报同一个错，把基线时间花在错误处理上。
    """
    picked: List[str] = []
    probe_dir = Path("/tmp/erp-perf-probe")
    probe_dir.mkdir(parents=True, exist_ok=True)
    probe_db = probe_dir / "probe.db"
    if probe_db.exists():
        probe_db.unlink()
    from ledger import Ledger as _Ledger
    from events import EventEngine as _EventEngine
    from event_entry import EventEntryController as _Controller
    probe_ledger = _Ledger(probe_db, device="perf-probe")
    probe = _Controller(probe_ledger, _EventEngine(probe_ledger))
    for row in controller.catalog():
        code = str(row.get("code") or "")
        if not code:
            continue
        try:
            probe.submit(code, vary_params(probe, code, 0, "2026-01-15"),
                         occurred_at="2026-01-15", preview_first=False)
        except Exception:
            continue
        picked.append(code)
        if len(picked) >= limit:
            break
    probe_ledger.close()
    return picked


def vary_params(controller, code: str, index: int, day: str) -> Dict[str, Any]:
    """按参数类型造一组互不相同的合法参数。"""
    info = controller.type_info(code)
    params: Dict[str, Any] = {}
    amount = f"{(index % 97) + 1}.00"
    for name, kind in info["param_kinds"].items():
        if kind == "money":
            params[name] = amount
        elif kind == "qty":
            params[name] = str((index % 13) + 1)
        elif kind == "rate":
            params[name] = "0.03"
        elif kind == "date":
            params[name] = day
        elif kind == "account":
            params[name] = "1002"
        elif kind == "bool":
            params[name] = False
        elif kind == "lines":
            params[name] = [
                {"sub": "1002", "side": "D", "amount": amount},
                {"sub": "3001", "side": "C", "amount": amount}]
        elif kind == "json":
            params[name] = "{}"
        elif name in ("note", "purpose", "reason", "item"):
            params[name] = f"{info.get('name', code)}#{index}"
        elif name == "period":
            params[name] = day[:7]
        else:
            params[name] = f"{code}-{index}"
    return params


def run(events: int, out_dir: Path) -> Dict[str, Any]:
    from event_entry import EventEntryController
    from events import EventEngine
    from ledger import Ledger
    from v2_projection import build_store

    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / "perf_ledger.db"
    if ledger_path.exists():
        ledger_path.unlink()

    ledger = Ledger(ledger_path, device="perf")
    engine = EventEngine(ledger)
    controller = EventEntryController(ledger, engine)
    codes = pick_types(controller)
    if not codes:
        raise SystemExit("找不到可提交的事件类型")

    timings: Dict[str, float] = {}
    counts: Dict[str, Any] = {"event_types": len(codes), "events": 0, "errors": 0}

    start = time.perf_counter()
    opening_params = dict(controller.defaults("OPENING_BALANCE"))
    opening_params["lines"] = [
        {"sub": "1001", "side": "D", "amount": "100000.00"},
        {"sub": "3001", "side": "C", "amount": "100000.00"}]
    controller.submit("OPENING_BALANCE", opening_params,
                      occurred_at="2026-01-01", preview_first=False)
    timings["opening"] = round(time.perf_counter() - start, 3)

    start = time.perf_counter()
    for i in range(events):
        code = codes[i % len(codes)]
        day = f"2026-{1 + (i % 12):02d}-{1 + (i % 28):02d}"
        try:
            controller.submit(code, vary_params(controller, code, i, day),
                              occurred_at=day, preview_first=False)
            counts["events"] += 1
        except Exception as exc:                       # 记下来，不中断基线
            counts["errors"] += 1
            if counts["errors"] <= 3:
                counts["first_error"] = f"{code}: {exc}"
    timings["event_append"] = round(time.perf_counter() - start, 3)
    counts["seconds_per_event"] = round(
        timings["event_append"] / max(counts["events"], 1), 5)

    start = time.perf_counter()
    ledger.rebuild_balances()
    violations = ledger.invariants()
    timings["rebuild"] = round(time.perf_counter() - start, 3)
    counts["violations"] = len(violations or [])

    start = time.perf_counter()
    build_store(ledger, out_dir / "v1data")
    timings["projection"] = round(time.perf_counter() - start, 3)
    ledger.close()

    start = time.perf_counter()
    proc = subprocess.run(
        [PY, "tools/golden.py", "--check", "--via-v2"],
        cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    timings["export30"] = round(time.perf_counter() - start, 3)
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    counts["export30_rc"] = proc.returncode
    counts["export30_tail"] = tail[-1] if tail else ""

    limits = thresholds_for(events)
    over = {k: timings.get(k, 0.0) > limit for k, limit in limits.items()}
    return {"events_requested": events, "timings": timings,
            "thresholds": limits, "counts": counts,
            "over_threshold": sorted(k for k, v in over.items() if v),
            "ok": (not any(over.values()) and counts["violations"] == 0
                   and counts["errors"] == 0 and counts["events"] >= events)}


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="性能基线")
    ap.add_argument("--events", type=int, default=10000)
    ap.add_argument("--out", default="")
    ap.add_argument("--dir", default="/tmp/erp-perf")
    args = ap.parse_args(argv)

    report = run(args.events, Path(args.dir))
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
