#!/usr/bin/env python3
"""M8 门禁：发布收口（版本 / 打包清单 / 升级 / 性能 / 文档 / 全绿）。

    ../.venv/bin/python tools/verify_m8.py            # 2000 事件性能基线
    ../.venv/bin/python tools/verify_m8.py --full     # 10000 事件性能基线

检查项
  1 版本统一 2.0.2（config.json / README / CHANGELOG）
  2 打包清单含 v2 资产（schema/ 与 event_types_builtin.json）
  3 打包清单逐项存在（解析 small_enterprise.spec 的 datas）
  4 发布自检脚本的必需文件都在（check_public_release.ps1）
  5 升级迁移三步（备份 → 迁移 → 校验）跑通（tools/_m8_check.py）
  6 性能基线（tools/perf_baseline.py，2000 或 10000 事件）
  7 黄金快照 0 差异
  8 全量测试 ≥ MIN_TESTS 且全绿
  9 非 GUI 覆盖率 ≥ MIN_COVERAGE
 10 v2 新模块覆盖率 ≥ MIN_V2
 11 Windows 打包说明 + 测试清单齐备且含关键条目
 12 文档齐备（docs/v2/00…11 + docs/reports/M0…M8）
 13 PATENTS 收口一致性（NOTICE 披露、脚本不再要求、文件已删）
 14 里程碑提交齐（git log 含 M0…M8）
 15 STATE.md：M0–M8 全 ✅
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from gate_utils import coverage_gates, format_coverage, suite_gate  # noqa: E402
PY = sys.executable

CONFIG = REPO / "config.json"
README = REPO / "README.md"
CHANGELOG = REPO / "CHANGELOG.md"
NOTICE = REPO / "NOTICE"
PATENTS = REPO / "PATENTS.md"
SPEC = REPO / "small_enterprise.spec"
PS1 = REPO / "scripts" / "check_public_release.ps1"
WINDOWS_DOC = REPO / "docs" / "v2" / "11-Windows打包与测试.md"
STATE = REPO / "docs" / "v2" / "STATE.md"
M8_REPORT = REPO / "docs" / "reports" / "M8-发布.md"

MIN_TESTS = 1043
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
VERSION = "2.0.2"

OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,v2_projection.py,"
              "reporting.py,tax_rules.py,event_entry.py,sync_pack.py,sync_server.py,"
              "policy_pack.py,policy_cloud.py,account_catalog.py,ledger_bridge.py,"
              "cloud_updates.py")

SPEC_REQUIRED = ("schema", "event_types_builtin.json", "config.json",
                 "vocab_library_small_enterprise.json",
                 "semantic_categories_small_enterprise.json",
                 "account_catalog_small_enterprise.json",
                 "models", "runtime",
                 "LICENSE", "NOTICE", "README.md")

WINDOWS_DOC_KEYS = ("Inno Setup", "pyinstaller", "94 类", "30 张",
                    "check_public_release", "upgrade.py", "schema/")

RESULTS: List[Tuple[bool, str, str]] = []


def run(args, timeout=2400):
    p = subprocess.run(
        args, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name, detail))
    return bool(ok)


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


def spec_datas() -> List[str]:
    """解析实际 datas 中的资源根与文件，不依赖完整 Python 求值。"""
    text = SPEC.read_text(encoding="utf-8") if SPEC.exists() else ""
    block = text.split("datas = [", 1)[-1].split("]", 1)[0]
    return re.findall(r'/\s*"([^"]+)"', block)


def ps1_required() -> List[str]:
    text = PS1.read_text(encoding="utf-8") if PS1.exists() else ""
    block = text.split("$requiredFiles", 1)[-1]
    block = block.split("@(", 1)[-1].split(")", 1)[0]
    return re.findall(r'"([^"]+)"', block)


def git_log() -> str:
    code, out, err = run(["git", "log", "--oneline", "-40"])
    return out if code == 0 else err


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="性能基线跑 10000 事件")
    args = ap.parse_args(argv)
    events = 10000 if args.full else 2000

    # ---------- 1 版本统一 ----------
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    app_version = str((cfg.get("app") or {}).get("version") or "")
    readme = README.read_text(encoding="utf-8") if README.exists() else ""
    changelog = CHANGELOG.read_text(encoding="utf-8") if CHANGELOG.exists() else ""
    check(f"版本统一 {VERSION}",
          app_version == VERSION and VERSION in readme
          and f"## [{VERSION}]" in changelog,
          f"config={app_version}；README 含 {VERSION}={VERSION in readme}；"
          f"CHANGELOG 有段落={f'## [{VERSION}]' in changelog}")

    # ---------- 2–3 打包清单 ----------
    datas = spec_datas()
    missing_required = [n for n in SPEC_REQUIRED if n not in datas]
    check("打包清单含 v2 资产（schema/ + 事件全集 + 词库三件套）",
          not missing_required, f"清单={len(datas)} 项；缺={missing_required or '无'}")
    # models/ 与 runtime/ 由 scripts/prepare_local_resources.ps1 在 Windows 侧生成，
    # Linux 开发机上本来就不存在 —— 只要求它们在清单里，不要求本机有。
    WINDOWS_PREPARED = {"models", "runtime"}
    absent = [n for n in datas if not (REPO / n).exists()
              and n not in WINDOWS_PREPARED]
    check("打包清单逐项在仓库里存在", not absent,
          f"缺文件={absent or '无'}；Windows 侧预置（本机可无）="
          f"{sorted(set(datas) & WINDOWS_PREPARED)}；共核 {len(datas)} 项")

    # ---------- 4 发布自检脚本 ----------
    required = ps1_required()
    ps1_missing = [n for n in required if not (REPO / n).exists()]
    check("check_public_release.ps1 必需文件都在",
          bool(required) and not ps1_missing,
          f"必需={len(required)} 项；缺={ps1_missing or '无'}")

    # ---------- 5 升级迁移 ----------
    code_u, out_u, err_u = run([PY, "tools/_m8_check.py"])
    summary = ""
    try:
        # _m8_check.py 会打两段 JSON（upgrade 报告 + 冒烟汇总），取最后一段
        rep = json.loads(out_u[out_u.rindex("\n{") + 1:])
        summary = (f"upgrade={rep['upgrade']} 事件={rep['counts']['events']} "
                   f"分录={rep['counts']['postings']} 追溯={rep['traced_legs']} "
                   f"违例={rep['violations']} 备份={len(rep['backups'])}")
    except ValueError:
        summary = last_line(out_u + err_u)
    check("升级迁移（备份 → 迁移 → 校验）跑通", code_u == 0, summary)

    # ---------- 6 性能基线 ----------
    gate_dir = REPO / "build" / "gate-m8"
    gate_dir.mkdir(parents=True, exist_ok=True)
    perf_output = gate_dir / "perf.json"
    code_p, out_p, err_p = run(
        [PY, "tools/perf_baseline.py", "--events", str(events),
         "--out", str(perf_output)], timeout=3600)
    perf: Dict[str, Any] = {}
    try:
        perf = json.loads(perf_output.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        pass
    timings = perf.get("timings") or {}
    check(f"性能基线 {events} 事件达标（无违例、无超阈值）",
          code_p == 0 and perf.get("ok") is True,
          f"录入={timings.get('event_append')}s 重放={timings.get('rebuild')}s "
          f"投影={timings.get('projection')}s 30表={timings.get('export30')}s "
          f"违例={(perf.get('counts') or {}).get('violations')} "
          f"超限={perf.get('over_threshold') or '无'}")

    # ---------- 7 黄金快照 ----------
    code_g, out_g, err_g = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（发布口径不破坏报表）", code_g == 0,
          last_line(out_g + err_g))

    # ---------- 8 全量测试 ----------
    artifact_dir = REPO / "build"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    ok_t, test_summary, _ = suite_gate(
        MIN_TESTS, artifact_dir / "m8-full-tests.log"
    )
    ran = int(test_summary.get("testsRun") or 0)
    check(f"结构化全量测试 {ran} 项全绿且 skipped=0（≥{MIN_TESTS}）",
          ok_t,
          f"testsRun={ran} failures={test_summary.get('failures')} "
          f"errors={test_summary.get('errors')} skipped={test_summary.get('skipped')} "
          f"expectedFailures={test_summary.get('expectedFailures')}")

    # ---------- 9–10 覆盖率 ----------
    cov_results = coverage_gates(MIN_TESTS, [
        {"label": "core", "omit": OMIT, "min_percent": MIN_COVERAGE},
        {"label": "v2", "include": V2_MODULES, "min_percent": MIN_V2},
    ])
    ok9, cov9 = cov_results["core"]
    ok10, cov10 = cov_results["v2"]
    check(f"核心模块综合覆盖率 ≥ {MIN_COVERAGE:.0f}%（coverage 运行成功）",
          ok9, format_coverage(cov9))
    check(f"v2 模块综合覆盖率 ≥ {MIN_V2:.0f}%（coverage 运行成功）",
          ok10, format_coverage(cov10))

    # ---------- 11 Windows 说明 ----------
    doc = WINDOWS_DOC.read_text(encoding="utf-8") if WINDOWS_DOC.exists() else ""
    missing_keys = [k for k in WINDOWS_DOC_KEYS if k not in doc]
    check("Windows 打包说明 + 测试清单齐备", WINDOWS_DOC.exists()
          and not missing_keys,
          f"文档={'有' if WINDOWS_DOC.exists() else '无'}；"
          f"缺关键条目={missing_keys or '无'}；{len(doc)} 字符")

    # ---------- 12 文档齐备 ----------
    v2_docs = sorted((REPO / "docs" / "v2").glob("[01][0-9]-*.md"))
    v2_numbers = {int(p.name[:2]) for p in v2_docs}
    reports = sorted((REPO / "docs" / "reports").glob("M[0-8]-*.md"))
    ms = set()
    for p in reports:
        hit = re.match(r"M(\d)", p.name)
        if hit:
            ms.add(int(hit.group(1)))
    check("文档齐备（规范 00–11 + 里程碑报告 M0–M8）",
          v2_numbers == set(range(12)) and M8_REPORT.exists() and ms == set(range(9)),
          f"规范={len(v2_docs)} 份；报告={len(reports)} 份"
          f"（规范缺 {sorted(set(range(12)) - v2_numbers) or '无'}；"
          f"报告缺 {sorted(set(range(9)) - ms) or '无'}）")

    # ---------- 13 PATENTS 收口 ----------
    notice = NOTICE.read_text(encoding="utf-8") if NOTICE.exists() else ""
    spec_text = SPEC.read_text(encoding="utf-8") if SPEC.exists() else ""
    ps1_text = PS1.read_text(encoding="utf-8") if PS1.exists() else ""
    check("PATENTS 收口（NOTICE 披露专利、脚本不要求、文件已删）",
          not PATENTS.exists() and "专利" in notice
          and "PATENTS" not in spec_text and "PATENTS" not in ps1_text,
          f"PATENTS.md={'在' if PATENTS.exists() else '已删'}；"
          f"NOTICE 披露专利={'专利' in notice}；"
          f"spec/ps1 残留={'PATENTS' in spec_text or 'PATENTS' in ps1_text}")

    # ---------- 14 里程碑提交 ----------
    log = git_log()
    committed = sorted({int(n) for n in re.findall(r"\bM([0-8])\b", log)})
    check("里程碑提交齐（M0–M8 各有 commit）", set(committed) >= set(range(9)),
          f"git log 命中 M={committed}；缺={sorted(set(range(9)) - set(committed)) or '无'}")

    # ---------- 15 STATE ----------
    state = STATE.read_text(encoding="utf-8") if STATE.exists() else ""
    rows = re.findall(r"^\|\s*M([0-8])\s*\|(.*)$", state, re.M)
    done = {int(n) for n, rest in rows if "✅" in rest}
    check("STATE.md：M0–M8 全 ✅", done >= set(range(9)),
          f"已标完成={sorted(done)}；缺={sorted(set(range(9)) - done) or '无'}")

    # ---------- 汇总 ----------
    passed = sum(1 for ok, _, _ in RESULTS if ok)
    for ok, name, detail in RESULTS:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    print(f"\n{passed}/{len(RESULTS)} PASS")
    if timings:
        print(json.dumps({"timings": timings, "counts": perf.get("counts")},
                         ensure_ascii=False))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
