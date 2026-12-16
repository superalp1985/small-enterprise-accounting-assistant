#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""里程碑验收脚本：输出 PASS/FAIL 摘要，35B 只需读摘要。

用法：
    tools/verify_m0.py           # M0：规范齐 + 基线测试 + 全周期验收 + 黄金快照
    tools/verify_m1.py …         # 后续里程碑同构
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = str(Path(sys.executable).parent / "python")
if not Path(PY).exists():
    PY = sys.executable

REQUIRED_DOCS = [
    "docs/v2/00-实施计划.md", "docs/v2/STATE.md",
    "docs/v2/01-数据模型.md", "docs/v2/02-金额与舍入.md",
    "docs/v2/03-事件与分摊.md", "docs/v2/04-追溯.md",
    "docs/v2/05-政策包规范.md", "docs/v2/06-迁移包与同步.md",
    "docs/v2/07-词库规范.md", "docs/v2/08-测试与验收.md",
    "docs/v2/09-事件类型全集.md",
]


def run(cmd, timeout=1800):
    p = subprocess.run(
        cmd, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))
    return ok


def main():
    results = []

    # 1 规范文档齐备
    missing = [d for d in REQUIRED_DOCS if not (REPO / d).exists()]
    results.append(check(f"规范文档 {len(REQUIRED_DOCS)} 份齐备", not missing,
                         "缺：" + "、".join(missing) if missing else ""))

    # 2 事件目录机器可读
    try:
        ev = json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))
        cat = json.loads((REPO / "account_catalog_small_enterprise.json").read_text(encoding="utf-8"))
        ok = len(ev) >= 94 and len(cat["accounts"]) == 66
        results.append(check(f"事件注册表 {len(ev)} 类 / 科目 {len(cat['accounts'])} 个", ok))
    except Exception as exc:
        results.append(check("事件注册表可读", False, str(exc)))

    # 3 全量测试
    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests? in ([\d.]+)s", out + err)
    n = int(m.group(1)) if m else 0
    secs = float(m.group(2)) if m else 0.0
    results.append(check(f"全量测试 {n} 用例 {secs:.1f}s", code == 0 and n >= 80,
                         "" if code == 0 else (err or out)[-300:]))

    # 4 全周期验收 + 黄金快照
    code2, out2, err2 = run([PY, "tools/golden.py", "--check"])
    line = [l for l in out2.splitlines() if "黄金快照" in l or "全周期验收" in l]
    results.append(check("全周期验收 + 黄金快照 0 差异", code2 == 0,
                         " | ".join(line) or (err2 or out2)[-300:]))

    failed = sum(1 for r in results if not r)
    print(f"\n===== M0 验收：{len(results) - failed}/{len(results)} PASS =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
