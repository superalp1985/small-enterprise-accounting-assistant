#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""黄金快照：全周期验收产出的 30 表逐单元格快照。

用法：
    tools/golden.py --save     # 重新生成 docs/v2/golden/full-cycle-30表.json
    tools/golden.py --check    # 与已存快照比对，0 差异才算过

比对规则：数值按原值比较（不做容差），文本按字面，公式按规范化文本，
时间戳与运行目录等易变量替换成占位符。
"""
import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GOLDEN = REPO / "docs/v2/golden/full-cycle-30表.json"
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}")
VOLATILE_SHEETS = set()                 # 30 表全部纳入；仅跳过明确标记的易变行
VOLATILE_ROW_HINTS = ("生成时间", "导出时间", "报告生成")
EXPECTED_SHEETS = {
    "个税测算", "会小企01资产负债表", "会小企02利润表", "会小企03现金流量表",
    "使用说明", "利润表辅助", "印花税准备", "发票台账", "固定资产", "增值税测算",
    "工资社保", "年度汇算准备", "总分类账", "所得税测算", "所得税预缴", "折旧明细",
    "报表取数底稿", "政策依据", "明细分类账", "月度总览", "期初余额",
    "现金银行日记账", "申报校验", "科目余额表", "科目目录", "税务期间",
    "纳税调整", "记账凭证", "资产负债辅助", "银行对账",
}


def _norm_cell(value, formula):
    import datetime as _dt
    if isinstance(value, (_dt.datetime, _dt.date)):
        value = value.isoformat()
    if value is None and not formula:
        return None
    if isinstance(value, float):
        from decimal import Decimal
        return format(Decimal(str(value)), "f")
    if isinstance(value, str):
        v = TS_RE.sub("<TS>", value)
        return v
    return value


def snapshot_workbook(path: Path) -> dict:
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=False)
    snap = {}
    for ws in wb.worksheets:
        if ws.title in VOLATILE_SHEETS:
            continue
        rows = []
        for row in ws.iter_rows():
            cells = []
            skip_row = False
            for c in row:
                formula = c.value if isinstance(c.value, str) and c.value.startswith("=") else None
                val = _norm_cell(c.value, formula)
                if formula:
                    cells.append({"ref": c.coordinate, "v": formula.strip()})
                elif val is not None:
                    cells.append({"ref": c.coordinate, "v": val})
                else:
                    cells.append(None)
            # 去掉尾部 None，减少噪音
            while cells and cells[-1] is None:
                cells.pop()
            if not cells:
                continue
            if any(h in str(row[0].value or "") for h in VOLATILE_ROW_HINTS):
                skip_row = True
            rows.append({"row": row[0].row, "skip": skip_row, "cells": cells})
        snap[ws.title] = rows
    return snap


def run_acceptance() -> tuple[Path, dict]:
    """跑一次全周期验收，返回 (workbook, report)。"""
    from lifecycle_acceptance import run_full_cycle_acceptance
    root = Path(tempfile.mkdtemp(prefix="golden-"))
    report = run_full_cycle_acceptance(root, version="golden")
    wb_path = next((p for p in sorted(root.rglob("*.xlsx"))), None)
    if wb_path is None:
        raise RuntimeError("全周期验收没有产出 xlsx")
    return wb_path, report


def run_acceptance_v2() -> tuple[Path, dict]:
    """全周期 → v2 账本 → 投影 → 30 表。

    M3 起快照的**权威产出路径**是 v2：事件 → 凭证 → 分录 → 余额 → 投影 → 报表。
    v1 全周期只负责造账套数据，快照本身由 v2 账本算出。
    """
    from lifecycle_acceptance import run_full_cycle_acceptance
    from ledger import Ledger
    from migrate_v1_v2 import migrate
    from finance_exporter import export_finance_workbook
    from v2_projection import build_store

    root = Path(tempfile.mkdtemp(prefix="golden-v2-"))
    report = run_full_cycle_acceptance(root, version="golden-v2")
    v1_dir = next((p for p in sorted(root.rglob("small_enterprise")) if p.is_dir()), None)
    if v1_dir is None:
        raise RuntimeError("全周期验收没有产出 v1 数据目录")
    db = root / "v2.db"
    stats = migrate(v1_dir, db, device="golden-v2")
    led = Ledger(db, device="golden-v2")
    try:
        store = build_store(led, root / "projected")
        wb_path = root / "v2-30表.xlsx"
        export_finance_workbook(store, wb_path, "2026-12")
    finally:
        led.close()
    report["v2"] = {
        "migration": {k: v for k, v in stats.items() if k != "violations"},
        "violations": stats["violations"],
    }
    return wb_path, report


def diff_snap(a: dict, b: dict, limit: int = 40):
    diffs = []
    for sheet in sorted(set(a) | set(b)):
        if sheet not in a:
            diffs.append(f"[{sheet}] 快照缺失该表")
            continue
        if sheet not in b:
            diffs.append(f"[{sheet}] 新表不在快照中")
            continue
        ra = [row for row in a[sheet] if not row.get("skip")]
        rb = [row for row in b[sheet] if not row.get("skip")]
        if len(ra) != len(rb):
            diffs.append(f"[{sheet}] 行数不同 {len(ra)} → {len(rb)}")
        for x, y in zip(ra, rb):
            if x["row"] != y["row"] or x["cells"] != y["cells"]:
                diffs.append(f"[{sheet}] 行 {x['row']} 不同：{json.dumps(x['cells'][:6], ensure_ascii=False)} ≠ {json.dumps(y['cells'][:6], ensure_ascii=False)}")
                if len(diffs) >= limit:
                    return diffs, True
    return diffs, False


def validate_acceptance(report: dict, snap: dict) -> list[str]:
    errors = []
    if report.get("ok") is not True:
        errors.append(f"全周期验收未通过：ok={report.get('ok')}")
    if int(report.get("months_processed") or 0) != 12:
        errors.append(f"验收月份不是12：{report.get('months_processed')}")
    covered = int(report.get("covered_account_count") or 0)
    catalog_size = int(report.get("account_catalog_count") or 66)
    if covered != 66 or catalog_size != 66:
        errors.append(f"科目覆盖不是66/66：{covered}/{catalog_size}")
    v2 = report.get("v2") or {}
    violations = v2.get("violations")
    if violations:
        errors.append(f"v2 迁移存在违例：{len(violations)}")
    if set(snap) != EXPECTED_SHEETS or len(snap) != 30:
        errors.append(
            f"工作表集合不符：实际{len(snap)}，缺={sorted(EXPECTED_SHEETS-set(snap))}，"
            f"多={sorted(set(snap)-EXPECTED_SHEETS)}"
        )
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--save", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--report", action="store_true", help="只打印验收报告统计")
    ap.add_argument("--via-v2", action="store_true",
                    help="快照由 v2 账本产出（M3 起的权威路径）")
    args = ap.parse_args()
    if not (args.save or args.check or args.report):
        ap.print_help()
        return 2

    sys.path.insert(0, str(REPO))
    runner = run_acceptance_v2 if args.via_v2 else run_acceptance
    wb_path, report = runner()
    v2 = report.get("v2") or {}
    print(f"全周期验收：ok={report.get('ok')} months={report.get('months_processed')} "
          f"covered_accounts={report.get('covered_account_count')}/{report.get('account_catalog_count')} "
          f"sheets={len(snapshot_workbook(wb_path))}"
          + (f" | v2 路径：violations={len(v2.get('violations') or [])} "
             f"postings={v2.get('migration', {}).get('postings')}" if v2 else ""))
    snap = snapshot_workbook(wb_path)
    validation_errors = validate_acceptance(report, snap)
    if validation_errors:
        print("FAIL 全周期验收前置条件未满足：" + "；".join(validation_errors))
        return 4
    if args.report:
        print(json.dumps({k: report[k] for k in ("ok", "months_processed", "bank_match_counts",
                                                  "tax_accrual_periods", "archived_periods") if k in report},
                         ensure_ascii=False, indent=1))
        return 0
    if args.save:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        print(f"已写入 {GOLDEN}（{GOLDEN.stat().st_size // 1024} KiB）")
        return 0
    if not GOLDEN.exists():
        print(f"FAIL 快照不存在：{GOLDEN}")
        return 1
    old = json.loads(GOLDEN.read_text(encoding="utf-8"))
    diffs, truncated = diff_snap(old, snap)
    if not diffs:
        print("黄金快照：0 差异 PASS")
        return 0
    print(f"黄金快照：{len(diffs)} 处差异{'（已截断）' if truncated else ''}")
    for d in diffs[:20]:
        print("  " + d)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
