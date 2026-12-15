#!/usr/bin/env python3
"""M3 冒烟：报表取数追溯闭环（真实全周期账套）。

    ../.venv/bin/python tools/_m3_trace_check.py

断言
  1 每条已过账分录都出现在追溯行里，且 posting_id 不重复
  2 每条追溯行的事件都存在（报表 → 分录 → 事件不断链）
  3 逐科目逐期间的借/贷/期末合计 == balances 表
  4 随机抽 100 条分录，one_cent_trace 能还原"一分钱从哪到哪"
  5 追溯工作簿两张表，行数与追溯行一致
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ledger import Ledger                                  # noqa: E402
from migrate_v1_v2 import migrate                          # noqa: E402
from reporting import ReportTracer, export_trace_workbook  # noqa: E402


def main() -> int:
    from lifecycle_acceptance import run_full_cycle_acceptance
    root = Path(tempfile.mkdtemp(prefix="m3-trace-"))
    run_full_cycle_acceptance(root, version="m3-trace")
    v1_dir = next(p for p in sorted(root.rglob("small_enterprise")) if p.is_dir())
    db_path = root / "v2.db"
    stats = migrate(v1_dir, db_path, device="m3-trace")
    led = Ledger(db_path, device="m3-trace")
    failures: list[str] = []
    try:
        tracer = ReportTracer(led)
        rows = tracer.trace_rows()
        posted = led.db.execute(
            "SELECT COUNT(*) c FROM postings p JOIN vouchers v "
            "ON v.voucher_no=p.voucher_no WHERE v.status='POSTED'").fetchone()["c"]
        if len(rows) != posted:
            failures.append(f"追溯行 {len(rows)} ≠ 已过账分录 {posted}")
        if len({r.posting_id for r in rows}) != len(rows):
            failures.append("posting_id 重复")

        event_ids = {r.event_id for r in rows}
        found = {r["event_id"] for r in led.db.execute(
            "SELECT event_id FROM events").fetchall()}
        missing = event_ids - found
        if missing:
            failures.append(f"{len(missing)} 条追溯行找不到事件，例：{sorted(missing)[:3]}")

        pairs = {(r.account_code, r.period) for r in rows}
        for code, period in sorted(pairs):
            trace = tracer.account_trace(code, period)
            bal = led.balance(code, period)
            if not bal:
                continue
            for key in ("opening_minor", "debit_minor", "credit_minor", "closing_minor"):
                if trace[key] != bal[key]:
                    failures.append(f"{code} {period} {key}: {trace[key]} ≠ {bal[key]}")

        random.seed(7)
        sample = random.sample(rows, min(100, len(rows)))
        for r in sample:
            info = tracer.one_cent_trace(r.voucher_no, r.line_no)
            if info["posting"]["posting_id"] != r.posting_id:
                failures.append(f"一分钱追溯错位：{r.voucher_no}#{r.line_no}")
            if len(info["chain"]) != 4:
                failures.append(f"追溯链长度异常：{r.voucher_no}#{r.line_no}")

        path = export_trace_workbook(led, root / "trace.xlsx", "2026-12")
        from openpyxl import load_workbook
        wb = load_workbook(path)
        if wb.sheetnames != ["取数追溯", "事件索引"]:
            failures.append(f"工作簿表名异常：{wb.sheetnames}")
        expected = len(tracer.trace_rows("2026-12"))
        actual = wb["取数追溯"].max_row - 2
        if actual != expected:
            failures.append(f"追溯表行数 {actual} ≠ {expected}")
        indexed = {row[0].value for row in wb["事件索引"].iter_rows(min_row=3)
                   if row[0].value}
        period_events = {r["event_id"] for r in led.db.execute(
            "SELECT DISTINCT p.event_id FROM postings p JOIN vouchers v "
            "ON v.voucher_no=p.voucher_no WHERE v.period='2026-12'").fetchall()}
        if not period_events <= indexed:
            failures.append(f"事件索引缺 {len(period_events - indexed)} 个事件")

        rules = led.db.execute(
            "SELECT kind, COUNT(*) n FROM rules WHERE status='ACTIVE' GROUP BY kind"
        ).fetchall()
        rule_kinds = {r["kind"]: r["n"] for r in rules}
        if set(rule_kinds) != {"vat", "surtax", "cit", "stamp_duty"}:
            failures.append(f"税规则未齐备：{rule_kinds}")

        result = {
            "rules": rule_kinds,
            "trace_rows": len(rows), "posted_postings": posted,
            "accounts_periods": len(pairs), "events": len(event_ids),
            "one_cent_samples": len(sample),
            "migration_violations": stats["violations"],
            "failures": failures,
        }
        print(json.dumps(result, ensure_ascii=False, indent=1))
    finally:
        led.close()
    ok = not failures and not stats["violations"]
    print("TRACE PASS" if ok else "TRACE FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
