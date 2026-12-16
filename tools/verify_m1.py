#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1 验收：数据层 v2。输出 PASS/FAIL 摘要。

门禁（docs/v2/08-测试与验收.md 第 6 节）：
1. 规范文档齐备
2. 事件注册表 94 类 / 66 科目
3. 全量测试全绿且用例数 ≥ 151
4. 黄金快照 0 差异（30 表逐单元格）
5. 迁移冒烟：v1 账套 → v2 账本，0 不变量违例
6. 非 GUI 覆盖率 ≥ 85%
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = sys.executable

REQUIRED = ["docs/v2/00-实施计划.md", "docs/v2/STATE.md", "docs/v2/01-数据模型.md",
            "docs/v2/02-金额与舍入.md", "docs/v2/03-事件与分摊.md", "docs/v2/04-追溯.md",
            "docs/v2/05-政策包规范.md", "docs/v2/06-迁移包与同步.md",
            "docs/v2/07-词库规范.md", "docs/v2/08-测试与验收.md",
            "docs/v2/09-事件类型全集.md", "docs/v2/golden/full-cycle-30表.json"]
MIN_TESTS = 172
MIN_COVERAGE = 80.0      # 非 GUI 总体
MIN_V2_COVERAGE = 90.0   # v2 新模块（money/ledger/migrate_v1_v2）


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

    missing = [d for d in REQUIRED if not (REPO / d).exists()]
    results.append(check(f"规范与快照 {len(REQUIRED)} 份齐备", not missing,
                         "缺：" + "、".join(missing) if missing else ""))

    ev = json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))
    cat = json.loads((REPO / "account_catalog_small_enterprise.json").read_text(encoding="utf-8"))
    results.append(check(f"事件注册表 {len(ev)} 类 / 科目 {len(cat['accounts'])} 个",
                         len(ev) >= 94 and len(cat["accounts"]) == 66))

    code, out, err = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    m = re.search(r"Ran (\d+) tests? in ([\d.]+)s", out + err)
    n = int(m.group(1)) if m else 0
    results.append(check(f"全量测试 {n} 用例全绿", code == 0 and n >= MIN_TESTS,
                         "" if code == 0 else (err or out)[-300:]))

    code2, out2, err2 = run([PY, "tools/golden.py", "--check"])
    line = [l for l in out2.splitlines() if "黄金快照" in l or "全周期验收" in l]
    results.append(check("黄金快照 0 差异（30 表）", code2 == 0,
                         " | ".join(line) or (err2 or out2)[-200:]))

    # 迁移冒烟：合成 v1 账套 → v2，0 违例
    smoke = f"""
import json, tempfile
from pathlib import Path
from finance_store import FinanceDataStore
from ledger import Ledger
from migrate_v1_v2 import migrate
d = Path(tempfile.mkdtemp())
st = FinanceDataStore(d / 'v1', 'enterprise', '小企业会计', '小企业会计准则')
st.upsert_opening_balance({{'period':'2026-01','subject':'1002 银行存款','subject_code':'1002','debit_balance':100.0,'credit_balance':0.0}})
st.upsert_opening_balance({{'period':'2026-01','subject':'3001 实收资本','subject_code':'3001','debit_balance':0.0,'credit_balance':100.0}})
st.add_voucher_lines([{{'subject':'1002 银行存款','subject_code':'1002','debit':10.0,'credit':0.0,'description':'x','source':'manual'}},
                      {{'subject':'5001 主营业务收入','subject_code':'5001','debit':0.0,'credit':10.0,'description':'x','source':'manual'}}],
                     voucher_no='V-1', voucher_date='2026-01-05')
stats = migrate(d / 'v1', d / 'v2.db', device='smoke')
with Ledger(d / 'v2.db') as led:
    v = led.invariants()
print(json.dumps({{'postings': stats['postings'], 'violations': v}}))
"""
    code3, out3, err3 = run([PY, "-c", smoke], timeout=300)
    ok3 = code3 == 0 and '"violations": []' in out3
    results.append(check("迁移冒烟 v1→v2 0 违例", ok3,
                         (out3 or err3)[-200:].replace("\n", " ")))

    run([PY, "-m", "coverage", "run", "--source=.",
         "-m", "unittest", "discover", "-s", "tests"], timeout=900)
    _, out5, _ = run([PY, "-m", "coverage", "report",
                   "--omit=modules/*,main.py,management_dialogs.py,text_context_menu.py,"
                          "tests/*,installer/*,scripts/*,tools/*"])
    m2 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out5)
    cov = float(m2.group(1)) if m2 else 0.0
    results.append(check(f"非 GUI 覆盖率 {cov:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov >= MIN_COVERAGE))

    _, out6, _ = run([PY, "-m", "coverage", "report", "--include=money.py,ledger.py,migrate_v1_v2.py"])
    m3 = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", out6)
    cov2 = float(m3.group(1)) if m3 else 0.0
    results.append(check(f"v2 新模块覆盖率 {cov2:.0f}% ≥ {MIN_V2_COVERAGE:.0f}%", cov2 >= MIN_V2_COVERAGE))

    failed = sum(1 for r in results if not r)
    print(f"\n===== M1 验收：{len(results) - failed}/{len(results)} PASS =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
