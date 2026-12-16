#!/usr/bin/env python3
"""M2 门禁：事件中心 + 强追溯。全 PASS 才算里程碑完成。

    ../.venv/bin/python tools/verify_m2.py

检查项
  1 规范与注册表：09 文档 + event_types_builtin.json（94 类 / 66 科目 / 机器模板）
  2 全量测试 ≥ MIN_TESTS 且全绿
  3 黄金快照 0 差异（30 表逐单元格）
  4 事件覆盖断言：tests/test_event_coverage.py 单独跑通
  5 非 GUI 覆盖率 ≥ MIN_COVERAGE（OCR / LLM 适配器在 M8 Windows 实测）
  6 v2 新模块（events/ledger/money/migrate）≥ MIN_V2
  7 事件引擎冒烟：94 类全部渲染 + 过账，不变量 0 违例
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
MIN_TESTS = 424
MIN_SCENARIOS = 25
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = "events.py,ledger.py,money.py,migrate_v1_v2.py"

RESULTS: list[tuple[bool, str, str]] = []


def run(args, timeout=900):
    p = subprocess.run(
        args, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((ok, name, detail))
    return ok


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
          f"docs={sorted(need & specs)}/{len(need)} events={len(items)} 有模板={len(with_template)}")

    # 2 全量测试
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests", out + err)
    n = int(m.group(1)) if m else 0
    check(f"全量测试 {n} 用例全绿（≥{MIN_TESTS}）", code == 0 and n >= MIN_TESTS,
          (out + err).strip().splitlines()[-1] if (out + err).strip() else "")

    # 3 黄金快照
    code_a, out_a, err_a = run([PY, "main.py", "--full-cycle-test"], timeout=1200)
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check"], timeout=600)
    report = json.loads((Path("/tmp/fc-report.json")).read_text(encoding="utf-8")) \
        if Path("/tmp/fc-report.json").exists() else {}
    check("黄金快照 0 差异（30 表）", code_g == 0 and report.get("ok") is True,
          f"全周期：ok={report.get('ok')} months={report.get('months_processed')} | "
          f"快照：{(out_g + err_g).strip().splitlines()[-1] if (out_g + err_g).strip() else ''}")

    # 4 事件覆盖断言
    code_c, out_c, err_c = run([PY, "-m", "unittest", "tests.test_event_coverage", "-v"])
    check("事件覆盖断言（94 类 × 66 科目）", code_c == 0,
          (out_c + err_c).strip().splitlines()[-1] if (out_c + err_c).strip() else "")

    # 5 覆盖率
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest", "discover", "-s", "tests"])
    _, out5, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    m2 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out5)
    cov = float(m2.group(1)) if m2 else 0.0
    check(f"非 GUI 覆盖率 {cov:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov >= MIN_COVERAGE)

    _, out6, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    m3 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out6)
    cov2 = float(m3.group(1)) if m3 else 0.0
    check(f"v2 新模块覆盖率 {cov2:.0f}% ≥ {MIN_V2:.0f}%", cov2 >= MIN_V2)

    # 6b 端到端场景（≥25 条业务流 + 100 凭证追溯抽检）
    code_e, out_e, err_e = run([PY, "-m", "unittest", "tests.test_e2e_scenarios", "-v"])
    n_scen = (out_e + err_e).count("... ok")
    has_100 = "test_100_vouchers_traceable" in (out_e + err_e)
    check(f"端到端场景 {n_scen} 条（≥{MIN_SCENARIOS}）+ 100 凭证追溯",
          code_e == 0 and n_scen >= MIN_SCENARIOS and has_100,
          (out_e + err_e).strip().splitlines()[-1] if (out_e + err_e).strip() else "")

    # 7 事件引擎冒烟：94 类全部渲染 + 过账
    smoke = REPO / "tools/_m2_smoke.py"
    code_s, out_s, err_s = run([PY, str(smoke)], timeout=600)
    check("事件引擎冒烟 94 类全过账", code_s == 0, (out_s + err_s).strip().splitlines()[-1]
          if (out_s + err_s).strip() else "")

    width = max(len(name) for _ok, name, _d in RESULTS)
    for ok, name, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  — {detail}")
    passed = sum(1 for ok, _n, _d in RESULTS if ok)
    print(f"\n===== M2 验收：{passed}/{len(RESULTS)} PASS =====")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
