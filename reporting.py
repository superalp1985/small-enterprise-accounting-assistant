"""reporting.py — 报表取数追溯层（M3.2）。

报表上的每一个数都必须能点开：

    报表行 → 科目/期间 → 分录（postings） → 事件（events） → 单据（documents） → 原件（artifacts）

`finance_exporter` 负责**排版**，本模块负责**追因**：把科目余额表/底稿里的
每一行拆成分录与事件，落成可复核的工作簿与 API。两边共用同一套 v2 账本，
所以"报表说 1002 期末 210 万"与"点开看到哪 312 条分录构成它"必然自洽。

    python reporting.py <ledger.db> <out.xlsx> [period]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parent


@dataclass
class TraceRow:
    """一条分录的追溯行（报表 → 分录 → 事件）。"""
    account_code: str
    period: str
    voucher_no: str
    line_no: int
    posting_id: str
    side: str
    amount_minor: int
    event_id: str
    event_type: str
    occurred_at: str
    memo: str
    alloc_id: Optional[str]
    subject_label: Optional[str]
    doc_id: Optional[str] = None
    artifact_sha256: Optional[str] = None


class ReportTracer:
    """从 v2 账本追因。所有方法只读。"""

    def __init__(self, ledger):
        self.ledger = ledger
        self.db: sqlite3.Connection = ledger.db

    # ---------- 追溯 ----------
    def account_trace(self, account_code: str, period: str) -> Dict[str, Any]:
        """某科目某期间的完整取数链：期初 + 逐条分录 + 期末。"""
        bal = self.ledger.balance(account_code, period)
        rows = self.db.execute(
            """SELECT p.posting_id, p.voucher_no, p.line_no, p.side, p.amount_minor,
                      p.event_id, p.alloc_id, p.memo, p.subject_label,
                      e.type AS event_type, e.occurred_at, e.source_doc_id,
                      v.period, v.status
                 FROM postings p
                 JOIN vouchers v ON v.voucher_no = p.voucher_no
                 JOIN events e ON e.event_id = p.event_id
                WHERE p.account_code = ? AND v.period = ? AND v.status = 'POSTED'
                ORDER BY p.voucher_no, p.line_no""",
            (account_code, period)).fetchall()
        movements = [dict(r) for r in rows]
        debit = sum(r["amount_minor"] for r in movements if r["side"] == "D")
        credit = sum(r["amount_minor"] for r in movements if r["side"] == "C")
        return {
            "account_code": account_code,
            "period": period,
            "opening_minor": int(bal.get("opening_minor") or 0),
            "debit_minor": debit,
            "credit_minor": credit,
            "closing_minor": int(bal.get("closing_minor") or 0),
            "movements": movements,
            "event_ids": sorted({r["event_id"] for r in movements}),
        }

    def active_accounts(self, period: Optional[str] = None) -> List[str]:
        """有发生额或有期末余额的科目（报表取数的实际范围）。"""
        sql = ("SELECT DISTINCT p.account_code AS code FROM postings p "
               "JOIN vouchers v ON v.voucher_no = p.voucher_no "
               "WHERE v.status='POSTED'")
        args: List[Any] = []
        if period:
            sql += " AND v.period = ?"
            args.append(period)
        sql += " ORDER BY p.account_code"
        codes = [r["code"] for r in self.db.execute(sql, args).fetchall()]
        if period:
            seen = set(codes)
            for r in self.db.execute(
                    "SELECT account_code AS code FROM balances WHERE period=? "
                    "AND (opening_minor<>0 OR debit_minor<>0 OR credit_minor<>0 "
                    "     OR closing_minor<>0) ORDER BY account_code", (period,)):
                if r["code"] not in seen:
                    codes.append(r["code"])
            codes.sort()
        return codes

    def trace_rows(self, period: Optional[str] = None) -> List[TraceRow]:
        """全部取数追溯行（= 底稿的"分录级"明细）。"""
        sql = ("""SELECT p.account_code, p.voucher_no, p.line_no, p.posting_id,
                         p.side, p.amount_minor, p.event_id, p.alloc_id, p.memo,
                         p.subject_label, e.type AS event_type, e.occurred_at,
                         e.source_doc_id, v.period
                    FROM postings p
                    JOIN vouchers v ON v.voucher_no = p.voucher_no
                    JOIN events e ON e.event_id = p.event_id
                   WHERE v.status='POSTED'""")
        args: List[Any] = []
        if period:
            sql += " AND v.period = ?"
            args.append(period)
        sql += " ORDER BY v.period, p.account_code, p.voucher_no, p.line_no"
        docs = {r["doc_id"]: r for r in self.db.execute(
            "SELECT doc_id, artifact_sha256 FROM documents").fetchall()}
        out: List[TraceRow] = []
        for r in self.db.execute(sql, args).fetchall():
            doc = docs.get(r["source_doc_id"]) if r["source_doc_id"] else None
            out.append(TraceRow(
                account_code=r["account_code"], period=r["period"],
                voucher_no=r["voucher_no"], line_no=int(r["line_no"]),
                posting_id=r["posting_id"], side=r["side"],
                amount_minor=int(r["amount_minor"]), event_id=r["event_id"],
                event_type=r["event_type"], occurred_at=r["occurred_at"],
                memo=r["memo"] or "", alloc_id=r["alloc_id"],
                subject_label=r["subject_label"],
                doc_id=r["source_doc_id"],
                artifact_sha256=doc["artifact_sha256"] if doc else None))
        return out

    def trace_event(self, event_id: str) -> Dict[str, Any]:
        """一个事件的全链路：事件 → 凭证 → 分录 → 分摊 → 单据 → 原件。"""
        ev = self.db.execute("SELECT * FROM events WHERE event_id=?",
                             (event_id,)).fetchone()
        if ev is None:
            raise KeyError(f"事件不存在：{event_id}")
        postings = self.db.execute(
            """SELECT p.*, v.period, v.status AS voucher_status
                 FROM postings p JOIN vouchers v ON v.voucher_no = p.voucher_no
                WHERE p.event_id = ? ORDER BY p.voucher_no, p.line_no""",
            (event_id,)).fetchall()
        allocs = self.db.execute(
            "SELECT * FROM allocations WHERE event_id=?", (event_id,)).fetchall()
        links = self.db.execute(
            "SELECT * FROM event_links WHERE from_event=? OR to_event=?",
            (event_id, event_id)).fetchall()
        docs: List[Dict[str, Any]] = []
        artifacts: List[Dict[str, Any]] = []
        doc_row = self.db.execute(
            "SELECT * FROM documents WHERE doc_id=?", (ev["source_doc_id"],)).fetchone() \
            if ev["source_doc_id"] else None
        if doc_row:
            docs.append(dict(doc_row))
            if doc_row["artifact_sha256"]:
                art = self.db.execute(
                    "SELECT * FROM artifacts WHERE sha256=?",
                    (doc_row["artifact_sha256"],)).fetchone()
                if art:
                    artifacts.append(dict(art))
        return {
            "event": dict(ev),
            "voucher_nos": sorted({p["voucher_no"] for p in postings}),
            "postings": [dict(p) for p in postings],
            "allocations": [dict(a) for a in allocs],
            "links": [dict(l) for l in links],
            "documents": docs,
            "artifacts": artifacts,
            "debit_minor": sum(p["amount_minor"] for p in postings if p["side"] == "D"),
            "credit_minor": sum(p["amount_minor"] for p in postings if p["side"] == "C"),
        }

    def one_cent_trace(self, voucher_no: str, line_no: int) -> Dict[str, Any]:
        """一分钱：从某条分录出发，看它属于哪个事件、哪张凭证、哪些分摊。"""
        p = self.db.execute(
            """SELECT p.*, v.period, v.voucher_date, v.source, v.status AS vstatus,
                      e.type AS event_type, e.occurred_at, e.payload_json, e.hash
                 FROM postings p
                 JOIN vouchers v ON v.voucher_no = p.voucher_no
                 JOIN events e ON e.event_id = p.event_id
                WHERE p.voucher_no = ? AND p.line_no = ?""",
            (voucher_no, line_no)).fetchone()
        if p is None:
            raise KeyError(f"分录不存在：{voucher_no}#{line_no}")
        return {
            "posting": dict(p),
            "chain": ["报表行", f"{p['account_code']} {p['period']}",
                      f"凭证 {p['voucher_no']} 分录 {p['line_no']}",
                      f"事件 {p['event_id']}（{p['event_type']}）"],
        }


# ---------- 导出 ----------
TRACE_HEADERS = ["科目编码", "科目名称", "期间", "凭证号", "分录号", "方向", "金额（元）",
                 "事件 ID", "事件类型", "业务日期", "摘要", "分摊 ID", "单据 ID", "原件 SHA256"]
EVENT_HEADERS = ["事件 ID", "类型", "业务日期", "状态", "凭证号", "借方合计（元）",
                 "贷方合计（元）", "分录数", "分摊数", "载荷 SHA256", "链哈希"]


def _yuan(minor: int) -> float:
    return round(minor / 100.0, 2)


def export_trace_workbook(ledger, path: Path, period: Optional[str] = None,
                          catalog: Optional[Dict[str, str]] = None) -> Path:
    """导出追溯工作簿（两张表：取数追溯 + 事件索引）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    tracer = ReportTracer(ledger)
    rows = tracer.trace_rows(period)
    if catalog is None:
        from v2_projection import load_catalog
        catalog = load_catalog()

    wb = Workbook()
    ws = wb.active
    ws.title = "取数追溯"
    thin = Side(style="thin", color="D0D0D0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="4472C4")

    ws.append([f"报表取数追溯底稿 | 期间：{period or '全部'} | 分录 {len(rows)} 条"])
    ws.append(TRACE_HEADERS)
    for r in rows:
        ws.append([r.account_code,
                   catalog.get(r.account_code, r.subject_label or r.account_code),
                   r.period, r.voucher_no, r.line_no,
                   "借" if r.side == "D" else "贷", _yuan(r.amount_minor),
                   r.event_id, r.event_type, r.occurred_at, r.memo,
                   r.alloc_id or "", r.doc_id or "", r.artifact_sha256 or ""])
    for cell in ws[2]:
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center")
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=len(TRACE_HEADERS)):
        for cell in row:
            cell.border = border
    widths = [10, 22, 9, 14, 7, 6, 13, 28, 20, 12, 30, 12, 16, 34]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A3"

    ws2 = wb.create_sheet("事件索引")
    ws2.append([f"事件索引 | 期间：{period or '全部'}"])
    ws2.append(EVENT_HEADERS)
    sql = ("SELECT e.event_id, e.type, e.occurred_at, e.status, e.payload_sha256, e.hash, "
           "GROUP_CONCAT(DISTINCT v.voucher_no) AS voucher_nos, "
           "COUNT(p.posting_id) AS n_postings, "
           "SUM(CASE WHEN p.side='D' THEN p.amount_minor ELSE 0 END) AS d, "
           "SUM(CASE WHEN p.side='C' THEN p.amount_minor ELSE 0 END) AS c "
           "FROM events e LEFT JOIN postings p ON p.event_id=e.event_id "
           "LEFT JOIN vouchers v ON v.voucher_no=p.voucher_no")
    args: List[Any] = []
    if period:
        sql += " WHERE v.period = ?"
        args.append(period)
    sql += " GROUP BY e.event_id ORDER BY e.occurred_at, e.event_id"
    for r in tracer.db.execute(sql, args).fetchall():
        ws2.append([r["event_id"], r["type"], r["occurred_at"], r["status"],
                    r["voucher_nos"] or "", _yuan(int(r["d"] or 0)),
                    _yuan(int(r["c"] or 0)), int(r["n_postings"] or 0),
                    tracer.db.execute("SELECT COUNT(*) FROM allocations a "
                                      "WHERE a.event_id=?", (r["event_id"],)).fetchone()[0],
                    r["payload_sha256"], r["hash"]])
    for cell in ws2[2]:
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center")
    for i, w in enumerate([28, 22, 12, 10, 16, 14, 14, 8, 8, 34, 34], start=1):
        ws2.column_dimensions[ws2.cell(row=1, column=i).column_letter].width = w
    ws2.freeze_panes = "A3"

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger_db")
    ap.add_argument("out_xlsx")
    ap.add_argument("period", nargs="?", default=None)
    args = ap.parse_args(argv)
    from ledger import Ledger
    led = Ledger(Path(args.ledger_db), device="reporting")
    try:
        path = export_trace_workbook(led, Path(args.out_xlsx), args.period)
        n = len(ReportTracer(led).trace_rows(args.period))
    finally:
        led.close()
    print(json.dumps({"xlsx": str(path), "trace_rows": n, "period": args.period},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
