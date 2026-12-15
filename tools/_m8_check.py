#!/usr/bin/env python3
"""M8 冒烟：合成一个 v1 账套 → tools/upgrade.py 三步（备份 → 迁移 → 校验）。

verify_m8.py 与人工排查都用它；不依赖 GUI，不联网。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import upgrade as upgrade_tool           # noqa: E402

FAILURES: List[str] = []


def build_v1_dir(root: Path) -> Path:
    """造一个借贷平衡、带期初与发票的最小 v1 账套目录。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "ledger.json").write_text(json.dumps([
        {"id": "L1", "voucher_no": "V-2026-0001", "date": "2026-01-05",
         "period": "2026-01", "source": "销售开票", "description": "销售 A 商品",
         "line_no": 1, "subject_code": "1122", "subject": "应收账款",
         "debit": 1130.0, "credit": 0.0, "status": "POSTED"},
        {"id": "L2", "voucher_no": "V-2026-0001", "date": "2026-01-05",
         "period": "2026-01", "source": "销售开票", "description": "销售 A 商品",
         "line_no": 2, "subject_code": "6001", "subject": "主营业务收入",
         "debit": 0.0, "credit": 1000.0, "status": "POSTED"},
        {"id": "L3", "voucher_no": "V-2026-0001", "date": "2026-01-05",
         "period": "2026-01", "source": "销售开票", "description": "销项税",
         "line_no": 3, "subject_code": "2221", "subject": "应交税费",
         "debit": 0.0, "credit": 130.0, "status": "POSTED"},
        {"id": "L4", "voucher_no": "V-2026-0002", "date": "2026-02-10",
         "period": "2026-02", "source": "费用报销", "description": "办公费",
         "line_no": 1, "subject_code": "5602", "subject": "管理费用",
         "debit": 300.0, "credit": 0.0, "status": "POSTED"},
        {"id": "L5", "voucher_no": "V-2026-0002", "date": "2026-02-10",
         "period": "2026-02", "source": "费用报销", "description": "办公费",
         "line_no": 2, "subject_code": "1002", "subject": "银行存款",
         "debit": 0.0, "credit": 300.0, "status": "POSTED"},
    ], ensure_ascii=False), encoding="utf-8")
    (root / "opening_balances.json").write_text(json.dumps([
        {"subject_code": "1001", "subject": "库存现金",
         "debit_balance": 5000.0, "credit_balance": 0.0, "period": "2026-01"},
        {"subject_code": "1002", "subject": "银行存款",
         "debit_balance": 45000.0, "credit_balance": 0.0, "period": "2026-01"},
        {"subject_code": "3001", "subject": "实收资本",
         "debit_balance": 0.0, "credit_balance": 50000.0, "period": "2026-01"},
    ], ensure_ascii=False), encoding="utf-8")
    (root / "invoices.json").write_text(json.dumps([
        {"id": "INV-001", "invoice_no": "INV-001", "invoice_date": "2026-01-05",
         "counterparty": "客户甲", "amount": 1000.0, "tax": 130.0,
         "total": 1130.0, "status": "已开出"},
    ], ensure_ascii=False), encoding="utf-8")
    return root


def check_upgrade(work: Path) -> Dict[str, Any]:
    v1_dir = build_v1_dir(work / "v1")
    ledger = work / "v2_ledger.db"
    report_path = work / "_upgrade_report.json"
    code = upgrade_tool.main([str(v1_dir), "--ledger", str(ledger),
                              "--json", str(report_path)])
    report = (json.loads(report_path.read_text(encoding="utf-8"))
              if report_path.exists() else {})
    return {"exit_code": code, "ledger": str(ledger), "report": report}


def main() -> int:
    work = Path("/tmp/erp-m8-check")
    if work.exists():
        shutil.rmtree(work)
    out = check_upgrade(work)
    ledger_path = Path(out["ledger"])
    problems: List[str] = []
    if out["exit_code"] != 0:
        problems.append(f"upgrade 退出码 {out['exit_code']}")

    sys.path.insert(0, str(REPO))
    from ledger import Ledger
    probe = Ledger(ledger_path, device="check")
    try:
        counts = {t: probe.db.execute(
            f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("events", "postings", "documents", "rules")}
        violations = probe.invariants()
        schema = probe.db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()["value"]
        # 追溯：任取一条 POSTED 事件，必须能追到凭证腿
        row = probe.db.execute(
            "SELECT event_id FROM events WHERE status='POSTED' LIMIT 1").fetchone()
        traced = probe.db.execute(
            "SELECT COUNT(*) FROM postings WHERE event_id=?",
            (row["event_id"],)).fetchone()[0] if row else 0
    finally:
        probe.close()
    if violations:
        problems.append(f"不变量违例 {len(violations)}")
    if str(schema) != "2.0.0":
        problems.append(f"schema_version={schema}")
    if counts["events"] <= 0 or counts["postings"] <= 0:
        problems.append(f"事件/分录为空 {counts}")
    if traced <= 0:
        problems.append("POSTED 事件追不到凭证腿")
    backups = sorted((work / "v1" / "backups").glob("v1-*")) \
        if (work / "v1" / "backups").exists() else []
    if not backups:
        problems.append("没有生成备份目录")

    print(json.dumps({"upgrade": out["exit_code"], "counts": counts,
                      "violations": len(violations), "schema": str(schema),
                      "traced_legs": traced,
                      "backups": [b.name for b in backups],
                      "problems": problems},
                     ensure_ascii=False, indent=1))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())