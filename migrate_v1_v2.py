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
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ledger import Ledger, LedgerError, ulid

REPO = Path(__file__).resolve().parent
EVENT_TYPES = REPO / "event_types_builtin.json"
UNPOSTED = "已反过账"

SOURCE_MAP = {
    "manual": "ADJUSTMENT",
    "payroll": "PAYROLL_ACCRUAL",
    "period_close": "PERIOD_CLOSE",
    "depreciation": "FA_DEPRECIATION",
    "tax_accrual": "VAT_ACCRUAL",
    "invoice": "SALE_INVOICED",
    "bank": "BANK_RECEIPT",
}


def money_minor(value: Any) -> int:
    """v1 float/str → 整数分（精确；除不尽 2 位小数即报错）。"""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise LedgerError(f"布尔不是金额：{value!r}")
    if isinstance(value, int):
        return value * 100
    d = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", ""))
    scaled = d.scaleb(2)
    if scaled != scaled.to_integral_value():
        raise LedgerError(f"金额除不尽 2 位小数：{value!r}")
    return int(scaled)


def _read_json(path: Path) -> Any:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _doc_id(doc_type: str, doc_key: str) -> str:
    digest = hashlib.sha256(
        f"{doc_type}|{doc_key}".encode("utf-8")
    ).hexdigest()[:20]
    return f"migdoc-{digest}"


def event_type_for(v1_source: str, lines: list[dict]) -> str:
    mapped = SOURCE_MAP.get(v1_source)
    if mapped:
        return mapped
    if v1_source:
        return "ADJUSTMENT"
    codes = {str(l.get("subject_code") or "") for l in lines}
    if "5001" in codes:
        return "SALE_INVOICED"
    return "ADJUSTMENT"


def migrate(v1_dir: Path, ledger_path: Path, device: str | None = None,
            version: str = "1.7.7") -> dict:
    ledger = Ledger(ledger_path, device=device)
    try:
        return _migrate_with_ledger(
            Path(v1_dir), ledger, version=version
        )
    finally:
        ledger.close()


def _migrate_with_ledger(v1_dir: Path, ledger: Ledger, *,
                         version: str) -> dict:
    if EVENT_TYPES.exists():
        ledger.register_event_types(json.loads(EVENT_TYPES.read_text(encoding="utf-8")))

    lines = _read_json(v1_dir / "ledger.json")
    opening = _read_json(v1_dir / "opening_balances.json")
    invoices = _read_json(v1_dir / "invoices.json")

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
            stats["opening_events"] = 1
            stats["events"] += 1
            stats["vouchers"] += 1
            stats["postings"] += ledger.db.execute(
                "SELECT COUNT(*) FROM postings WHERE voucher_no=?", (vno,)
            ).fetchone()[0]
        else:
            eid = ledger.append_event(
                "OPENING_BALANCE", f"{period}-01",
                {"v1_total_minor": sum(abs(x["debit_minor"]) + abs(x["credit_minor"]) for x in payload_lines),
                 "opening": payload_lines, "v1_version": version},
                status="POSTED", occurred=period + "-01")
            stats["opening_events"] = 1
            stats["events"] += 1
            ledger.add_voucher(vno, f"{period}-01", "OPENING_BALANCE", status="POSTED")
            stats["vouchers"] += 1
            for i, rec in enumerate(payload_lines, start=1):
                if rec["debit_minor"]:
                    ledger.add_posting(vno, i * 2 - 1, rec["account_code"], "D", rec["debit_minor"], eid,
                                       memo=f"期初余额-{rec['subject']}")
                    stats["postings"] += 1
                if rec["credit_minor"]:
                    ledger.add_posting(vno, i * 2, rec["account_code"], "C", rec["credit_minor"], eid,
                                       memo=f"期初余额-{rec['subject']}")
                    stats["postings"] += 1
            ledger.post_event(eid, vno)

    # 2 v1 凭证 → 事件 + 凭证 + 分录
    grouped: dict[str, list[dict]] = {}
    for rec in lines:
        grouped.setdefault(str(rec.get("voucher_no")), []).append(rec)

    for vno, recs in grouped.items():
        posted = any(str(r.get("status") or "") != UNPOSTED for r in recs)
        existing = ledger.db.execute(
            "SELECT DISTINCT event_id FROM postings WHERE voucher_no=?",
            (vno,),
        ).fetchall()
        if existing:
            existing_postings = ledger.db.execute(
                "SELECT side, amount_minor FROM postings WHERE voucher_no=?",
                (vno,),
            ).fetchall()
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
        source = event_type_for(str(recs[0].get("source") or ""), recs)
        payload = {"v1_voucher_no": vno, "v1_source": recs[0].get("source"),
                   "memo": recs[0].get("description", ""),
                   "v1_total_minor": sum(money_minor(r.get("debit") or r.get("credit")) for r in recs),
                   "lines": [{"line_no": r.get("line_no"), "account_code": r.get("subject_code"),
                              "side": "D" if (r.get("debit") or 0) else "C",
                              "amount_minor": money_minor(r.get("debit") or r.get("credit")),
                              "memo": r.get("description", "")} for r in recs]}
        eid, _created = ledger.append_event_idempotent(
            "mig-" + ulid()[:20], source, date_, payload,
            status="POSTED" if posted else "DRAFT", occurred=date_)
        stats["events"] += 1
        ledger.add_voucher(vno, date_, source, status="POSTED" if posted else "DRAFT")
        stats["vouchers"] += 1
        for r in recs:
            amount = money_minor(r.get("debit") or r.get("credit"))
            side = "D" if (r.get("debit") or 0) else "C"
            ledger.add_posting(vno, int(r.get("line_no") or 1), str(r.get("subject_code")),
                               side, amount, eid, memo=r.get("description"),
                               subject_label=str(r.get("subject") or "") or None,
                               tax_period_key=str(r.get("tax_period_key") or "") or None,
                               cf_category=str(r.get("cash_flow_category") or "") or None,
                               origin_id=str(r.get("id") or "") or None)
            stats["postings"] += 1
            stats["amount_minor_total"] += amount
        key = str(recs[0].get("source") or "")
        stats["source_types"][key] = stats["source_types"].get(key, 0) + 1
        if not posted:
            stats["skipped_unposted"] += 1
        ledger.link_events(eid, eid, "MIGRATED_FROM_V1", created_by="migrate_v1_v2")

    # 3 发票 → documents
    for inv_idx, inv in enumerate(invoices if isinstance(invoices, list) else []):
        doc_key = str(
            inv.get("invoice_no") or inv.get("id") or f"invoice-{inv_idx}"
        )
        doc_id = _doc_id("INVOICE", doc_key)
        ledger.db.execute(
            "DELETE FROM documents WHERE doc_type=? AND doc_key=?",
            ("INVOICE", doc_key),
        )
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
        if not path.exists():
            continue
        rows = _read_json(path)
        if not isinstance(rows, list):
            continue
        for row_idx, row in enumerate(rows):
            raw_key = str(row.get(keyfield) or f"{doctype}-{row_idx}")
            doc_key = raw_key
            doc_id = _doc_id(doctype, doc_key)
            facts = dict(row)
            facts["origin_index"] = row_idx
            if doctype == "BANK_TXN":
                facts.pop("fingerprint", None)
            ledger.db.execute(
                "DELETE FROM documents WHERE doc_type=? AND doc_key=?",
                (doctype, doc_key),
            )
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
        if not path.exists():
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
    ledger.db.commit()

    # 4 税规则播种：把 v1 settings 里的税率/阈值/频率写成 rules 表（幂等）
    settings_path = v1_dir / "settings.json"
    if settings_path.exists():
        try:
            from tax_rules import seed_builtin_rules
            seed_builtin_rules(ledger, _read_json(settings_path))
            stats["rules_seeded"] = ledger.db.execute(
                "SELECT COUNT(*) FROM rules WHERE status='ACTIVE'").fetchone()[0]
        except Exception as exc:                      # 播种失败不阻断迁移
            stats["rules_error"] = str(exc)

    ledger.rebuild_balances()
    violations = ledger.invariants()
    ledger.db.execute(
        """INSERT INTO migration_log(id, from_version, to_version, run_at, result, backup_path)
           VALUES(?,?,?,?,?,?)""",
        ("mig-" + ulid()[:16], version, "2.0.0", now,
         json.dumps(stats, ensure_ascii=False), str(v1_dir)))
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
