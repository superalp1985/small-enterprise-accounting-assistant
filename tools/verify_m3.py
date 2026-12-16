#!/usr/bin/env python3
"""M3 门禁：报表与税务（30 表接 v2 账本 + 取数追溯闭环）。全 PASS 才算完成。

    ../.venv/bin/python tools/verify_m3.py

检查项
  1 规范与注册表：09 文档 + event_types_builtin.json（94 类 / 66 科目 / 机器模板）
  2 全量测试 ≥ MIN_TESTS 且全绿
  3 黄金快照 0 差异 —— **由 v2 账本产出**（golden.py --check --via-v2）
  4 报表往返：v1 → v2 → v1' → 30 表与黄金快照 0 差异（tests.test_projection）
  5 事件覆盖断言：94 类 × 66 科目（tests.test_event_coverage）
  6 追溯闭环冒烟 + 税规则播种：分录 → 事件 → 凭证 → 分摊 → 单据；4 类税规则 ACTIVE
  7 非 GUI 覆盖率 ≥ MIN_COVERAGE
  8 v2 新模块（events/ledger/money/migrate/v2_projection/reporting）≥ MIN_V2
  9 事件引擎冒烟：94 类全部渲染 + 过账
 10 事件中心已接入主界面：event_entry.py + modules/event_center_module.py + main.py 挂载
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
MIN_TESTS = 516
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,"
              "v2_projection.py,reporting.py,tax_rules.py,event_entry.py")

RESULTS: list[tuple[bool, str, str]] = []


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
    # 1 规范与注册表
    doc = REPO / "docs/v2/09-事件类型全集.md"
    reg = REPO / "event_types_builtin.json"
    specs = {p.name for p in (REPO / "docs/v2").glob("0*.md")}
    need = {"01-数据模型.md", "02-金额与舍入.md", "03-事件与分摊.md", "04-追溯.md",
            "05-政策包规范.md", "06-迁移包与同步.md", "07-词库规范.md", "08-测试与验收.md",
            "09-事件类型全集.md"}
    items = json.loads(reg.read_text(encoding="utf-8")) if reg.exists() else []
    with_template = [d for d in items if (d.get("template") or {}).get("legs")
                     or (d.get("template") or {}).get("dynamic")]
    check("规范与注册表齐备", need <= specs and len(items) == 94 and len(with_template) == 94,
          f"docs={len(need & specs)}/{len(need)} events={len(items)} 有模板={len(with_template)}")

    # 2 全量测试
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests", out + err)
    n = int(m.group(1)) if m else 0
    check(f"全量测试 {n} 用例全绿（≥{MIN_TESTS}）", code == 0 and n >= MIN_TESTS,
          last_line(out + err))

    # 3 黄金快照（v2 产出）
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（v2 账本产出）", code_g == 0, last_line(out_g + err_g))

    # 4 报表往返
    code_p, out_p, err_p = run([PY, "-m", "unittest", "tests.test_projection", "-v"])
    check("报表往返 0 差异（v1→v2→v1'→30 表）", code_p == 0, last_line(out_p + err_p))

    # 5 事件覆盖断言
    code_c, out_c, err_c = run([PY, "-m", "unittest", "tests.test_event_coverage", "-v"])
    check("事件覆盖断言（94 类 × 66 科目）", code_c == 0, last_line(out_c + err_c))

    # 6 追溯闭环冒烟
    code_t, out_t, err_t = run([PY, "tools/_m3_trace_check.py"])
    check("追溯闭环冒烟（分录→事件→凭证→分摊→单据）", code_t == 0, last_line(out_t + err_t))

    # 7 覆盖率
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest", "discover", "-s", "tests"])
    _, out5, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    m2 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out5)
    cov = float(m2.group(1)) if m2 else 0.0
    check(f"非 GUI 覆盖率 {cov:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov >= MIN_COVERAGE)

    _, out6, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    m3 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out6)
    cov2 = float(m3.group(1)) if m3 else 0.0
    check(f"v2 新模块覆盖率 {cov2:.0f}% ≥ {MIN_V2:.0f}%", cov2 >= MIN_V2)

    # 9 事件引擎冒烟
    code_s, out_s, err_s = run([PY, "tools/_m2_smoke.py"])
    check("事件引擎冒烟 94 类全过账", code_s == 0, last_line(out_s + err_s))

    # 10 事件中心接入主界面（录入面板 + 追溯面板）
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from event_entry import EventEntryController
    from ledger import Ledger as _Ledger
    main_src = (REPO / "main.py").read_text(encoding="utf-8")
    panel = REPO / "modules/event_center_module.py"
    wired = ("event_center_module" in main_src and "self.b_event" in main_src
             and '"event": self.b_event' in main_src and panel.exists())
    detail = ""
    if wired:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            led = _Ledger(Path(tmp) / "gui_gate.db", device="gate")
            try:
                ctl = EventEntryController(led)
                n_types = len(ctl.catalog())
                n_groups = len(ctl.groups())
                n_fields = len(ctl.field_specs("BANK_RECEIPT"))
                detail = f"类型={n_types} 分组={n_groups} 表单字段={n_fields}"
                wired = (n_types == 94 and n_groups == 17 and n_fields == 4)
            finally:
                led.close()
    check("事件中心已接入主界面", wired, detail or "缺 main.py 挂载或面板文件")

    width = max(len(name) for _ok, name, _d in RESULTS)
    for ok, name, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  — {detail}")
    passed = sum(1 for ok, _n, _d in RESULTS if ok)
    print(f"\n===== M3 验收：{passed}/{len(RESULTS)} PASS =====")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
