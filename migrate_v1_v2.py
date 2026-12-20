#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrate_v1_v2.py — 把 v1 账套（JSON 文档 + float 金额）迁到 v2 账本。

用法：
    python migrate_v1_v2.py <v1_data_dir> <ledger.db> [--device DEV]

映射：
- v1 凭证行 → v2 事件 + 凭证 + 分录（金额 float → 整数分，精确转换）
- v1 期初余额 → OPENING_BALANCE 事件 + 分录
- v1 发票 → documents（doc_key = 发票号）
- v1 来源 → 事件类型：manual→ADJUSTMENT、payroll→PAYROLL_ACCRUAL、
  period_close→PERIOD_CLOSE、depreciation→FA_DEPRECIATION、tax_accrual→VAT_ACCRUAL、
  invoice→SALE_INVOICED / PURCHASE_INVOICED、bank→BANK_RECEIPT / BANK_PAYMENT，
  其余→ADJUSTMENT（迁移记录里写 v1 原 source）
- v1「已反过账」→ 事件与凭证 status=DRAFT（不入余额）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ledger import Ledger, LedgerError, ulid

REPO = Path(__file__).resolve().parent
EVENT_TYPES = REPO / "event_types_builtin.json"
UNPOSTED = "已反过账"
_SOURCE_SNAPSHOT = threading.local()

SOURCE_MAP = {
    "manual": "ADJUSTMENT",
    "payroll": "PAYROLL_ACCRUAL",
    "period_close": "PERIOD_CLOSE",
    "depreciation": "FA_DEPRECIATION",
    "tax_accrual": "VAT_ACCRUAL",
    "invoice": "SALE_INVOICED",
    "bank": "BANK_RECEIPT",
}


_MONEY_PATTERN = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")


def money_minor(value: Any) -> int:
    """v1 float/str → 整数分（精确；除不尽 2 位小数即报错）。"""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise LedgerError(f"布尔不是金额：{value!r}")
    if isinstance(value, int):
        return value * 100
    raw = str(value).strip()
    if not _MONEY_PATTERN.fullmatch(raw):
        raise LedgerError(f"金额格式不正确：{value!r}")
    d = value if isinstance(value, Decimal) else Decimal(raw.replace(",", ""))
    scaled = d.scaleb(2)
    if scaled != scaled.to_integral_value():
        raise LedgerError(f"金额除不尽 2 位小数：{value!r}")
    return int(scaled)


def _read_json(path: Path) -> Any:
    snapshot_vault = getattr(_SOURCE_SNAPSHOT, "path", None)
    vault = Path(snapshot_vault) if snapshot_vault else (path.parent / "accounting.db")
    if vault.exists():
        try:
            connection = sqlite3.connect(str(vault), timeout=5)
            try:
                row = connection.execute(
                    "SELECT payload, checksum FROM documents WHERE name=?",
                    (path.name,),
                ).fetchone()
            finally:
                connection.close()
            if row:
                payload_text, checksum = row
                if hashlib.sha256(payload_text.encode("utf-8")).hexdigest() != checksum:
                    raise LedgerError(f"V1账套数据库文档校验失败：{path.name}")
                return json.loads(payload_text)
            if snapshot_vault:
                return {} if path.name in {
                    "settings.json", "tax_periods.json"
                } else []
        except sqlite3.Error as exc:
            raise LedgerError(f"读取V1 SQLite权威文档失败：{exc}") from exc
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _stable_invoice_doc_key(row: dict, fallback_index: int = 0) -> str:
    stable_id = str(row.get("id") or "").strip()
    code = str(row.get("invoice_code") or "").strip()
    number = str(row.get("invoice_no") or "").strip()
    if stable_id:
        return f"id:{stable_id}|{code}|{number}"
    if number:
        return f"invoice:{code}|{number}"
    canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
    return "content:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _doc_id(doc_type: str, doc_key: str) -> str:
    digest = hashlib.sha256(
        f"{doc_type}|{doc_key}".encode("utf-8")
    ).hexdigest()[:20]
    return f"migdoc-{digest}"


def event_type_for(v1_source: str, lines: list[dict],
                   accounting_standard: str | None = None) -> str:
    normalized_source = str(v1_source or "").strip().lower()
    fixed_source = {
        "manual": "ADJUSTMENT",
        "payroll": "PAYROLL_ACCRUAL",
        "period_close": "PERIOD_CLOSE",
        "depreciation": "FA_DEPRECIATION",
        "tax_accrual": "VAT_ACCRUAL",
    }
    if normalized_source in fixed_source:
        return fixed_source[normalized_source]
    valid_lines = [line for line in (lines or []) if isinstance(line, dict)]
    codes = {str(line.get("subject_code") or "").strip() for line in valid_lines}
    enterprise_standard = (
        str(accounting_standard or "") == "企业会计准则"
        or (
            not accounting_standard
            and bool(codes & {
                "6001", "6051", "6111", "6301", "6401", "6402", "6403",
                "6601", "6602", "6603", "6701", "6711", "6801", "6901",
                "4103",
            })
        )
    )
    if enterprise_standard:
        operating_revenue_codes = {"6001", "6051"}
        revenue_codes = {"6001", "6051", "6111", "6301"}
        expense_codes = {
            "6401", "6402", "6403", "6601", "6602", "6603", "6701", "6711",
            "6801", "6901",
        }
        cost_codes = {"6401", "6402"}
        production_codes = {"5001", "5101"}
    else:
        operating_revenue_codes = {"5001", "5051"}
        revenue_codes = {"5001", "5051", "5111", "5301"}
        expense_codes = {
            "5401", "5402", "5403", "5601", "5602", "5603", "5711", "5801",
        }
        cost_codes = {"5401", "5402"}
        production_codes = {"4001", "4101"}
    inventory_codes = {"1401", "1402", "1403", "1405", "1407", "1408", "1411"}
    purchase_content_codes = inventory_codes | expense_codes | {
        "1601", "1604", "1701", "1801",
    }
    if not enterprise_standard:
        purchase_content_codes |= {"4301", "4401", "4403"}
    profit_codes = {"3103", "3104", "4103", "4104"}
    settlement_codes = {
        "1001", "1002", "1012", "1101", "1121", "1122", "1123",
        "2201", "2202", "2203", "2241",
    }
    debits = {
        str(line.get("subject_code") or "").strip()
        for line in valid_lines if float(line.get("debit") or 0) > 0
    }
    credits = {
        str(line.get("subject_code") or "").strip()
        for line in valid_lines if float(line.get("credit") or 0) > 0
    }
    descriptions = " ".join(
        str(line.get("description") or "") for line in valid_lines
    )
    if (
        (debits & revenue_codes and credits & profit_codes)
        or (debits & profit_codes and credits & expense_codes)
    ):
        return "PERIOD_CLOSE"
    if debits & inventory_codes and credits & production_codes:
        return "PRODUCTION_COMPLETE"
    if debits & cost_codes and credits & inventory_codes:
        return "CUSTOM"
    if debits & production_codes and credits & inventory_codes:
        return "PRODUCTION_ISSUE"
    if debits & revenue_codes and not credits & revenue_codes:
        return_evidence = bool(re.search(
            r"(?<![非不无])(退货|退回|退款|红字|红票|冲红)", descriptions
        ))
        return "SALE_RETURN" if return_evidence else "CUSTOM"
    if normalized_source == "bank":
        if debits & {"1001", "1002", "1012"}:
            return "BANK_RECEIPT"
        if credits & {"1001", "1002", "1012"}:
            return "BANK_PAYMENT"
        return "ADJUSTMENT"
    if (
        normalized_source in {"natural_language", "batch", "batch_platform"}
        and debits & expense_codes
        and not debits & inventory_codes
    ):
        return "EXPENSE"
    if debits & operating_revenue_codes and credits & settlement_codes:
        return "SALE_INVOICED"
    if debits & purchase_content_codes and credits & settlement_codes:
        return "PURCHASE_INVOICED"
    if credits & operating_revenue_codes and not debits & operating_revenue_codes:
        return "SALE_UNINVOICED" if "未开票" in descriptions else "SALE_INVOICED"
    if debits & expense_codes:
        return "EXPENSE"
    if debits & inventory_codes:
        return "PURCHASE_INVOICED"
    if normalized_source == "invoice" and not valid_lines:
        return "SALE_INVOICED"
    if normalized_source in {"natural_language", "batch", "batch_platform"}:
        return "CUSTOM"
    if not debits and not credits and codes & operating_revenue_codes:
        return "SALE_INVOICED"
    return "ADJUSTMENT"


def migrate(v1_dir: Path, ledger_path: Path, device: str | None = None,
            version: str = "1.7.7") -> dict:
    v1_root = Path(v1_dir)
    temp_snapshot = None
    snapshot_path = None
    if (v1_root / "accounting.db").exists():
        temp_snapshot = tempfile.TemporaryDirectory(prefix="v1-migration-snapshot-")
        snapshot_path = Path(temp_snapshot.name) / "accounting.db"
        source = sqlite3.connect(str(v1_root / "accounting.db"), timeout=30)
        target = sqlite3.connect(str(snapshot_path))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        _SOURCE_SNAPSHOT.path = snapshot_path
    try:
        preview_opening = _read_json(v1_root / "opening_balances.json")
        opening_periods = {
            str(row.get("period") or "").strip()[:7]
            for row in preview_opening
            if isinstance(row, dict) and str(row.get("period") or "").strip()
        }
        if len(opening_periods) > 1:
            raise LedgerError(
                "V1账套存在多期期初快照（"
                + "、".join(sorted(opening_periods))
                + "），V2暂不支持自动合并；请先确定要迁移的单一期初期间"
            )
        ledger = Ledger(ledger_path, device=device)
        try:
            return _migrate_with_ledger(
                v1_root, ledger, version=version
            )
        finally:
            ledger.close()
    finally:
        if hasattr(_SOURCE_SNAPSHOT, "path"):
            delattr(_SOURCE_SNAPSHOT, "path")
        if temp_snapshot is not None:
            temp_snapshot.cleanup()


def _migrate_with_ledger(v1_dir: Path, ledger: Ledger, *,
                         version: str) -> dict:
    if EVENT_TYPES.exists():
        ledger.register_event_types(json.loads(EVENT_TYPES.read_text(encoding="utf-8")))

    lines = _read_json(v1_dir / "ledger.json")
    opening = _read_json(v1_dir / "opening_balances.json")
    invoices = _read_json(v1_dir / "invoices.json")
    v1_settings = _read_json(v1_dir / "settings.json")
    accounting_standard = str(
        (v1_settings.get("accounting") or {}).get("standard") or ""
    ) if isinstance(v1_settings, dict) else ""
    if accounting_standard:
        ledger.db.execute(
            "INSERT OR REPLACE INTO schema_meta(key,value) "
            "VALUES('accounting_standard',?)",
            (accounting_standard,),
        )
        ledger.db.commit()

    stats = {"voucher_lines": len(lines), "events": 0, "vouchers": 0, "postings": 0,
             "opening_events": 0, "documents": 0, "side_documents": 0,
        "rules_seeded": 0, "skipped_unposted": 0,
             "amount_minor_total": 0, "source_types": {}}
    now = datetime.now().isoformat(timespec="seconds")

    # 1 期初余额 → OPENING_BALANCE 事件
    if opening:
        payload_lines = []
        for rec in opening:
            code = str(rec.get("subject_code") or "")
            if not code:
                continue
            d = money_minor(rec.get("debit_balance"))
            c = money_minor(rec.get("credit_balance"))
            payload_lines.append({"account_code": code, "debit_minor": d, "credit_minor": c,
                                  "subject": rec.get("subject", "")})
        period = str(opening[0].get("period") or "")[:7] or "0000-01"
        vno = f"OPENING-{period}"
        existing = ledger.db.execute(
            "SELECT event_id FROM postings WHERE voucher_no=? LIMIT 1",
            (vno,),
        ).fetchone()
        if existing:
            existing_event = ledger.db.execute(
                "SELECT payload_json FROM events WHERE event_id=?",
                (str(existing["event_id"]),),
            ).fetchone()
            try:
                existing_payload = json.loads(
                    existing_event["payload_json"] or "{}"
                )
            except (TypeError, json.JSONDecodeError):
                existing_payload = {}
            def opening_signature(items):
                return sorted(
                    (
                        str(item.get("account_code") or ""),
                        int(item.get("debit_minor") or 0),
                        int(item.get("credit_minor") or 0),
                        str(item.get("subject") or ""),
                    )
                    for item in items
                    if isinstance(item, dict)
                )
            if opening_signature(
                existing_payload.get("opening") or []
            ) != opening_signature(payload_lines):
                raise LedgerError(
                    f"V2目标库已存在内容不一致的期初凭证 {vno}，"
                    "拒绝把缺行或不同余额当作迁移完成"
                )
            expected_posting_count = sum(
                (1 if int(item["debit_minor"]) else 0)
                + (1 if int(item["credit_minor"]) else 0)
                for item in payload_lines
            )
            existing_posting_count = ledger.db.execute(
                "SELECT COUNT(*) FROM postings WHERE voucher_no=?",
                (vno,),
            ).fetchone()[0]
            if int(existing_posting_count) != expected_posting_count:
                raise LedgerError(
                    f"V2目标库期初凭证 {vno} 分录数量不完整，拒绝跳过迁移"
                )
            stats["opening_events"] = 1
            stats["events"] += 1
            stats["vouchers"] += 1
            stats["postings"] += ledger.db.execute(
                "SELECT COUNT(*) FROM postings WHERE voucher_no=?", (vno,)
            ).fetchone()[0]
        else:
            with ledger.db:
                eid = ledger.append_event(
                    "OPENING_BALANCE", f"{period}-01",
                    {"v1_total_minor": sum(abs(x["debit_minor"]) + abs(x["credit_minor"]) for x in payload_lines),
                     "opening": payload_lines, "v1_version": version,
                     "v1_voucher_no": vno,
                     "runtime_v1_group_id": f"{ledger.device}:{vno}"},
                    status="POSTED", occurred=period + "-01", commit=False)
                stats["opening_events"] = 1
                stats["events"] += 1
                ledger.add_voucher(vno, f"{period}-01", "OPENING_BALANCE",
                                   status="POSTED", commit=False)
                stats["vouchers"] += 1
                for i, rec in enumerate(payload_lines, start=1):
                    if rec["debit_minor"]:
                        ledger.add_posting(vno, i * 2 - 1, rec["account_code"], "D", rec["debit_minor"], eid,
                                           memo=f"期初余额-{rec['subject']}", commit=False)
                        stats["postings"] += 1
                    if rec["credit_minor"]:
                        ledger.add_posting(vno, i * 2, rec["account_code"], "C", rec["credit_minor"], eid,
                                           memo=f"期初余额-{rec['subject']}", commit=False)
                        stats["postings"] += 1
                ledger.post_event(eid, vno, commit=False)

    # 2 v1 凭证 → 事件 + 凭证 + 分录
    grouped: dict[str, list[dict]] = {}
    for rec in lines:
        grouped.setdefault(str(rec.get("voucher_no")), []).append(rec)

    for vno, recs in grouped.items():
        dates = {
            str(r.get("date") or "")[:10]
            for r in recs if str(r.get("date") or "").strip()
        }
        periods = {
            str(r.get("period") or "")[:7]
            for r in recs if str(r.get("period") or "").strip()
        }
        statuses = {str(r.get("status") or "") for r in recs}
        line_numbers = [
            int(r.get("line_no")) for r in recs
            if r.get("line_no") not in (None, "")
        ]
        if len(dates) > 1 or len(periods) > 1 or len(statuses) > 1:
            raise LedgerError(
                f"历史凭证 {vno} 组内日期、期间或状态不一致，"
                "拒绝静默合并，请先人工核对"
            )
        if len(line_numbers) != len(set(line_numbers)) or any(
            value <= 0 for value in line_numbers
        ):
            raise LedgerError(f"历史凭证 {vno} 行号重复或非法")
        for row in recs:
            code = str(row.get("subject_code") or "").strip()
            debit = money_minor(row.get("debit") or 0)
            credit = money_minor(row.get("credit") or 0)
            if not code.isdigit() or len(code) != 4:
                raise LedgerError(f"历史凭证 {vno} 存在非法科目编码：{code!r}")
            if (debit > 0) == (credit > 0):
                raise LedgerError(
                    f"历史凭证 {vno} 存在双边或零金额分录"
                )
        posted = any(str(r.get("status") or "") != UNPOSTED for r in recs)
        expected_rows = []
        for r in recs:
            amount = money_minor(r.get("debit") or r.get("credit"))
            side = "D" if (r.get("debit") or 0) else "C"
            expected_rows.append({
                "line_no": int(r.get("line_no") or 1),
                "account_code": str(r.get("subject_code") or ""),
                "side": side,
                "amount_minor": amount,
                "origin_id": str(r.get("id") or ""),
            })
        existing = ledger.db.execute(
            "SELECT DISTINCT event_id FROM postings WHERE voucher_no=?",
            (vno,),
        ).fetchall()
        if existing:
            existing_postings = [dict(row) for row in ledger.db.execute(
                """SELECT p.line_no, p.account_code, p.side, p.amount_minor,
                          p.origin_id, p.memo, p.tax_period_key, p.cf_category,
                          p.subject_label, v.voucher_date, v.status, e.payload_json
                     FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
                     JOIN events e ON e.event_id=p.event_id
                    WHERE p.voucher_no=? ORDER BY p.line_no""",
                (vno,),
            ).fetchall()]
            actual_signature = [
                (
                    (lambda payload: (
                        int(row["line_no"] or 0), str(row["account_code"] or ""),
                        str(row["side"] or ""), int(row["amount_minor"] or 0),
                        str(row.get("origin_id") or ""), str(row.get("memo") or ""),
                        str(row.get("tax_period_key") or ""),
                        str(row.get("cf_category") or ""),
                        str(row.get("subject_label") or ""),
                        str(row.get("voucher_date") or ""),
                        str(row.get("status") or ""),
                        str(payload.get("v1_source") or ""),
                        str(next(
                            (line.get("invoice_code") or "" for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            "",
                        )),
                        str(next(
                            (line.get("invoice_no") or "" for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            "",
                        )),
                        str(next(
                            (line.get("counterparty") or "" for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            "",
                        )),
                        int(next(
                            (line.get("tax_amount_minor") or 0 for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            0,
                        )),
                        str(next(
                            (line.get("attachment") or "" for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            "",
                        )),
                        str(next(
                            (line.get("posting_request_id") or "" for line in payload.get("lines") or []
                             if int(line.get("line_no") or 0) == int(row["line_no"] or 0)),
                            "",
                        )),
                    ))(json.loads(row.get("payload_json") or "{}"))
                )
                for row in existing_postings
            ]
            expected_signature = [
                (row["line_no"], row["account_code"], row["side"],
                 row["amount_minor"], row["origin_id"],
                 str(next(
                     (r.get("description") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]),
                     "",
                 )),
                 str(next(
                     (r.get("tax_period_key") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]),
                     "",
                 )),
                 str(next(
                     (r.get("cash_flow_category") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]),
                     "",
                 )),
                 str(next(
                     (r.get("subject") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]),
                     "",
                 )),
                 str(recs[0].get("date") or "")[:10],
                 "POSTED" if posted else "DRAFT",
                 str(recs[0].get("source") or ""),
                 str(next(
                     (r.get("invoice_code") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), "",
                 )),
                 str(next(
                     (r.get("invoice_no") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), "",
                 )),
                 str(next(
                     (r.get("counterparty") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), "",
                 )),
                 money_minor(next(
                     (r.get("tax_amount") or 0 for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), 0,
                 )),
                 str(next(
                     (r.get("attachment") or r.get("file_path") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), "",
                 )),
                 str(next(
                     (r.get("posting_request_id") or "" for r in recs
                      if int(r.get("line_no") or 1) == row["line_no"]), "",
                 )),
                )
                for row in sorted(expected_rows, key=lambda item: item["line_no"])
            ]
            if actual_signature != expected_signature:
                raise LedgerError(
                    f"V2目标库已存在不完整或冲突的凭证 {vno}，"
                    "拒绝增量跳过；请清理该目标凭证后重新迁移"
                )
            stats["events"] += len(existing)
            stats["vouchers"] += 1
            stats["postings"] += len(existing_postings)
            stats["amount_minor_total"] += sum(
                int(item["amount_minor"]) for item in existing_postings
            )
            key = str(recs[0].get("source") or "")
            stats["source_types"][key] = stats["source_types"].get(key, 0) + 1
            if not posted:
                stats["skipped_unposted"] += 1
            continue
        date_ = str(recs[0].get("date") or "")[:10] or None
        period = str(recs[0].get("period") or "")[:7] or (date_[:7] if date_ else "")
        if not date_:
            raise LedgerError(f"凭证 {vno} 缺日期")
        source = event_type_for(
            str(recs[0].get("source") or ""), recs, accounting_standard
        )
        payload = {"v1_voucher_no": vno, "v1_source": recs[0].get("source"),
                   "memo": recs[0].get("description", ""),
                   "v1_total_minor": sum(money_minor(r.get("debit") or r.get("credit")) for r in recs),
                   "lines": [{"line_no": r.get("line_no"), "account_code": r.get("subject_code"),
                              "side": "D" if (r.get("debit") or 0) else "C",
                              "amount_minor": money_minor(r.get("debit") or r.get("credit")),
                              "memo": r.get("description", ""),
                              "invoice_code": r.get("invoice_code", ""),
                              "invoice_no": r.get("invoice_no", ""),
                              "counterparty": r.get("counterparty", ""),
                              "tax_amount_minor": money_minor(r.get("tax_amount") or 0),
                              "tax_period_key": r.get("tax_period_key", ""),
                              "cf_category": r.get("cash_flow_category", ""),
                              "subject_label": r.get("subject", ""),
                              "attachment": r.get("attachment", r.get("file_path", "")),
                              "posting_request_id": r.get("posting_request_id", ""),
                              "origin_id": r.get("id", "")} for r in recs]}
        event_id = "mig-" + hashlib.sha256(
            (str(vno) + "|" + json.dumps(recs, ensure_ascii=False, sort_keys=True, default=str)).encode("utf-8")
        ).hexdigest()[:20]
        with ledger.db:
            eid, _created = ledger.append_event_idempotent(
                event_id, source, date_, payload,
                status="POSTED" if posted else "DRAFT", occurred=date_, commit=False)
            stats["events"] += 1
            ledger.add_voucher(vno, date_, source,
                               status="POSTED" if posted else "DRAFT", commit=False)
            stats["vouchers"] += 1
            for r in recs:
                amount = money_minor(r.get("debit") or r.get("credit"))
                side = "D" if (r.get("debit") or 0) else "C"
                ledger.add_posting(vno, int(r.get("line_no") or 1), str(r.get("subject_code")),
                                   side, amount, eid, memo=r.get("description"),
                                   subject_label=str(r.get("subject") or "") or None,
                                   tax_period_key=str(r.get("tax_period_key") or "") or None,
                                   cf_category=str(r.get("cash_flow_category") or "") or None,
                                   origin_id=str(r.get("id") or "") or None,
                                   commit=False)
                stats["postings"] += 1
                stats["amount_minor_total"] += amount
            ledger.link_events(
                eid, eid, "MIGRATED_FROM_V1",
                created_by="migrate_v1_v2", commit=False,
            )
            if posted:
                ledger.post_event(eid, vno, commit=False)
        key = str(recs[0].get("source") or "")
        stats["source_types"][key] = stats["source_types"].get(key, 0) + 1
        if not posted:
            stats["skipped_unposted"] += 1

    # 3 发票 → documents
    ledger.db.execute("DELETE FROM documents WHERE doc_type='INVOICE'")
    for inv_idx, inv in enumerate(invoices if isinstance(invoices, list) else []):
        doc_key = _stable_invoice_doc_key(inv, inv_idx)
        doc_id = _doc_id("INVOICE", doc_key)
        ledger.db.execute(
            """INSERT OR REPLACE INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                    issuer, receiver, business_date, parser_version, facts_json)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (doc_id, None, str(inv.get("doc_type") or "INVOICE"), doc_key,
             str(inv.get("issuer") or inv.get("buyer_name") or ""),
             str(inv.get("receiver") or inv.get("seller_name") or ""),
             str(inv.get("invoice_date") or inv.get("date") or "")[:10] or None,
             "v1-import", json.dumps({**inv, "origin_index": inv_idx},
                                     ensure_ascii=False, sort_keys=True)))
        stats["documents"] += 1

    # 3b 其余 v1 侧表 → documents（保住全部事实，供 v2_projection 还原 v1 数据目录）
    has_v1_vault = (v1_dir / "accounting.db").exists()
    SIDE_LISTS = {
        "payroll.json": ("PAYROLL_ROW", "id"),
        "fixed_assets.json": ("FIXED_ASSET", "id"),
        "bank_transactions.json": ("BANK_TXN", "id"),
        "stamp_duty.json": ("STAMP_DUTY", "id"),
        "tax_adjustments.json": ("TAX_ADJUSTMENT", "id"),
        "opening_balances.json": ("OPENING_BALANCE_ROW", "id"),
        "drafts.json": ("DRAFT", "id"),
    }
    for fname, (doctype, keyfield) in SIDE_LISTS.items():
        path = v1_dir / fname
        if fname == "opening_balances.json" and (
            path.exists() or has_v1_vault
        ):
            ledger.db.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) "
                "VALUES('v1_opening_documents_authoritative','1')"
            )
        if not path.exists() and not has_v1_vault:
            continue
        rows = _read_json(path)
        if not isinstance(rows, list):
            continue
        ledger.db.execute("DELETE FROM documents WHERE doc_type=?", (doctype,))
        for row_idx, row in enumerate(rows):
            raw_key = str(row.get(keyfield) or f"{doctype}-{row_idx}")
            doc_key = raw_key
            doc_id = _doc_id(doctype, doc_key)
            facts = dict(row)
            facts["origin_index"] = row_idx
            if doctype == "BANK_TXN":
                facts.pop("fingerprint", None)
            ledger.db.execute(
                """INSERT OR REPLACE INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                        issuer, receiver, business_date, parser_version, facts_json)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (doc_id, None, doctype, doc_key,
                 str(row.get("employee_name") or row.get("asset_name")
                     or row.get("counterparty") or row.get("item") or ""),
                 "", str(row.get("pay_date") or row.get("purchase_date")
                         or row.get("date") or "")[:10] or None,
                 "v1-import", json.dumps(facts, ensure_ascii=False, sort_keys=True)))
            stats["side_documents"] += 1
    for fname, doctype in (("tax_periods.json", "TAX_PERIOD"),
                           ("settings.json", "SETTINGS")):
        path = v1_dir / fname
        if not path.exists() and not has_v1_vault:
            continue
        blob = _read_json(path)
        items = blob.items() if isinstance(blob, dict) else []
        for doc_idx, (doc_key, facts) in enumerate(items):
            if isinstance(facts, dict):
                facts = {**facts, "origin_index": doc_idx}
            else:
                facts = {"_scalar": facts, "origin_index": doc_idx}
            ledger.db.execute(
                "DELETE FROM documents WHERE doc_type=? AND doc_key=?",
                (doctype, str(doc_key)),
            )
            ledger.db.execute(
                """INSERT OR REPLACE INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                        issuer, receiver, business_date, parser_version, facts_json)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (_doc_id(doctype, str(doc_key)),
                 None, doctype, str(doc_key), "", "", None,
                 "v1-import", json.dumps(facts, ensure_ascii=False, sort_keys=True)))
            stats["side_documents"] += 1
    # 入账请求历史是正式幂等事实，必须随 V1→V2 和投影往返保留，
    # 否则新目录只靠 V2 重建后会再次接受同一请求。
    request_path = v1_dir / "posting_requests.json"
    if request_path.exists() or has_v1_vault:
        request_blob = _read_json(request_path)
        if isinstance(request_blob, dict):
            for request_idx, (request_id, facts) in enumerate(request_blob.items()):
                stored_facts = (
                    {**facts, "origin_index": request_idx}
                    if isinstance(facts, dict)
                    else {"value": facts, "origin_index": request_idx}
                )
                ledger.db.execute(
                    "DELETE FROM documents WHERE doc_type='POSTING_REQUEST' "
                    "AND doc_key=?",
                    (str(request_id),),
                )
                ledger.db.execute(
                    """INSERT OR REPLACE INTO documents(
                           doc_id, artifact_sha256, doc_type, doc_key,
                           issuer, receiver, business_date, parser_version,
                           facts_json)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        _doc_id("POSTING_REQUEST", str(request_id)),
                        None, "POSTING_REQUEST", str(request_id),
                        "", "", None, "v1-import",
                        json.dumps(stored_facts, ensure_ascii=False, sort_keys=True),
                    ),
                )
                stats["side_documents"] += 1
    # 归档期间状态在历史事件写入后同步到 V2 主表；之后任何原生重放都会
    # 在同一写事务中被 Ledger.post_event 的期间门禁拦住。
    if v1_dir.exists() or has_v1_vault:
        periods_path = v1_dir / "tax_periods.json"
        period_blob = _read_json(periods_path)
        if isinstance(period_blob, dict):
            for period, value in period_blob.items():
                if len(str(period)) != 7 or not isinstance(value, dict):
                    continue
                period_status = (
                    "CLOSED"
                    if str(value.get("status") or "") == "已归档"
                    else "OPEN"
                )
                ledger.db.execute(
                    "INSERT INTO periods(period,status) VALUES(?,?) "
                    "ON CONFLICT(period) DO UPDATE SET status=excluded.status",
                    (str(period), period_status),
                )
    ledger.db.commit()

    # 4 税规则播种：把 v1 settings 里的税率/阈值/频率写成 rules 表（幂等）
    settings_path = v1_dir / "settings.json"
    if settings_path.exists() or has_v1_vault:
        try:
            from tax_rules import seed_builtin_rules
            seed_builtin_rules(ledger, _read_json(settings_path))
            stats["rules_seeded"] = ledger.db.execute(
                "SELECT COUNT(*) FROM rules WHERE status='ACTIVE'").fetchone()[0]
        except Exception as exc:                      # 播种失败不阻断迁移
            stats["rules_error"] = str(exc)

    ledger.rebuild_balances()
    violations = ledger.invariants()
    if violations:
        raise LedgerError(
            "迁移完成后事件账本不变量检查失败："
            + "；".join(violations[:5])
        )
    migration_result = dict(stats)
    migration_result["migration_kind"] = "v1_initial_complete"
    ledger.db.execute(
        """INSERT INTO migration_log(id, from_version, to_version, run_at, result, backup_path)
           VALUES(?,?,?,?,?,?)""",
        ("mig-" + ulid()[:16], version, "2.0.0", now,
         json.dumps(migration_result, ensure_ascii=False), str(v1_dir)))
    ledger.db.commit()
    ledger.db.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) "
        "VALUES('v1_migration_complete','1')"
    )
    ledger.db.commit()
    stats["violations"] = violations
    stats["schema_version"] = ledger.db.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()["value"]
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("v1_dir")
    ap.add_argument("ledger_path")
    ap.add_argument("--device", default=None)
    args = ap.parse_args(argv)
    stats = migrate(Path(args.v1_dir), Path(args.ledger_path), device=args.device)
    print(json.dumps({k: v for k, v in stats.items() if k != "violations"},
                     ensure_ascii=False, indent=1))
    print("violations:", stats["violations"] or "无")
    return 0 if not stats["violations"] else 1


if __name__ == "__main__":
    sys.exit(main())
