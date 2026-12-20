"""v2_projection.py — 从 v2 账本还原 v1 数据目录（报表层取数桥）。

v2 是唯一的真相源：事件 → 凭证 → 分录 → 余额。30 张导出表原本吃 v1 的
`data/small_enterprise/*.json`，本模块把 v2 账本投影回同一套文档，
于是 `finance_exporter.export_finance_workbook` 无需改动即可从 v2 出数。

投影是**只读派生**：不写回账本，不改事件，可重复运行得到同一结果。
丢失的信息（v1 的行 id、指纹）用确定性哈希重建，保证字节级可复现。

    python v2_projection.py <ledger.db> <out_dir>
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parent
ACCOUNT_CATALOG = REPO / "account_catalog_small_enterprise.json"

# documents.doc_type → v1 文件名（列表型）
LIST_DOCS = {
    "PAYROLL_ROW": "payroll.json",
    "FIXED_ASSET": "fixed_assets.json",
    "BANK_TXN": "bank_transactions.json",
    "STAMP_DUTY": "stamp_duty.json",
    "TAX_ADJUSTMENT": "tax_adjustments.json",
    "OPENING_BALANCE_ROW": "opening_balances.json",
    "DRAFT": "drafts.json",
}
# documents.doc_type → v1 文件名（字典型，doc_key 为键）
DICT_DOCS = {
    "TAX_PERIOD": "tax_periods.json",
    "SETTINGS": "settings.json",
    "POSTING_REQUEST": "posting_requests.json",
}
INVOICE_DOC_TYPE = "INVOICE"

# 事件类型 → v1 凭证 source（报表按来源分列）
SOURCE_BY_EVENT = {
    "PAYROLL_ACCRUAL": "payroll",
    "PAYROLL_PAYMENT": "payroll",
    "SOCIAL_INSURANCE": "payroll",
    "HOUSING_FUND": "payroll",
    "IIT_WITHHOLD": "payroll",
    "FA_DEPRECIATION": "depreciation",
    "FA_AMORTIZATION": "depreciation",
    "PERIOD_CLOSE": "period_close",
    "YEAR_CLOSE": "period_close",
    "VAT_ACCRUAL": "tax_accrual",
    "VAT_PAYMENT": "tax_accrual",
    "SURTAX_ACCRUAL": "tax_accrual",
    "SURTAX_PAYMENT": "tax_accrual",
    "CIT_PROVISION": "tax_accrual",
    "CIT_PAYMENT": "tax_accrual",
    "CIT_ANNUAL": "tax_accrual",
    "STAMP_DUTY_ACCRUAL": "tax_accrual",
    "STAMP_DUTY_PAYMENT": "tax_accrual",
}
DEFAULT_SOURCE = "manual"
V1_SOURCES = {"manual", "payroll", "period_close", "depreciation", "tax_accrual",
              "invoice", "bank", "cash", "opening", "adjustment",
              "batch", "batch_platform", "natural_language"}

_V1_LINE_KEYS = [
    "id", "voucher_no", "line_no", "date", "period", "description",
    "subject", "subject_code", "debit", "credit", "amount", "direction",
    "status", "source", "invoice_no", "invoice_code", "counterparty",
    "tax_amount", "tax_period_key", "attachment", "cash_flow_category",
    "created_at",
]


def _stable_id(*parts: Any) -> str:
    """确定性 id（替代 v1 的随机 md5），同样的输入永远得到同样的输出。"""
    return hashlib.md5("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _minor_to_yuan(minor: int) -> float:
    return round(minor / 100.0, 2)


def load_catalog() -> Dict[str, str]:
    """科目编码 → "编码 名称"（v1 的 subject 字段形状）。"""
    data = json.loads(ACCOUNT_CATALOG.read_text(encoding="utf-8"))
    rows = data if isinstance(data, list) else data.get("accounts", [])
    return {str(r.get("code")): f"{r.get('code')} {r.get('name')}" for r in rows}


def _docs_by_type(db: sqlite3.Connection, doc_type: str) -> List[Dict]:
    """按 doc_type 取 facts（带 `_doc_key`，顺序按 doc_key，保证可复现）。

    标量 facts（如 settings.updated_at）包成 `{"_scalar": value}`，
    由调用方还原，避免在这里丢形状。
    """
    rows = db.execute(
        "SELECT doc_key, facts_json FROM documents WHERE doc_type=? ORDER BY doc_key",
        (doc_type,)).fetchall()
    out = []
    for r in rows:
        try:
            facts = json.loads(r["facts_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(facts, dict):
            facts = {"_scalar": facts}
        facts.setdefault("_doc_key", r["doc_key"])
        out.append(facts)
    return out


def _payload(row: sqlite3.Row) -> Dict:
    try:
        value = json.loads(row["payload_json"])
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _opening_rows_from_events(db: sqlite3.Connection, catalog: Dict[str, str]) -> List[Dict]:
    """没有 v1 期初文档时（v2 原生账套），从 OPENING_BALANCE 事件派生期初行。"""
    out: List[Dict] = []
    for e in db.execute("SELECT * FROM events WHERE type='OPENING_BALANCE' "
                        "AND UPPER(status)='POSTED' "
                        "ORDER BY occurred_at, seq").fetchall():
        payload = _payload(e)
        period = str(e["occurred_at"])[:7]
        legs = payload.get("legs")
        if isinstance(legs, list) and legs:
            # 事件载荷里的 legs 已经是整数分，最精确
            line_items = [{"sub": l.get("sub"), "side": l.get("side"),
                           "_minor": int(l.get("minor") or 0)} for l in legs
                          if isinstance(l, dict)]
        else:
            raw = (payload.get("params") or {}).get("lines") or payload.get("lines") or []
            line_items = [{"sub": l.get("sub") or l.get("account"),
                           "side": l.get("side") or "D",
                           "_minor": int(float(l.get("amount") or 0) * 100),
                           "note": l.get("note") or ""}
                          for l in raw if isinstance(l, dict)]
        for line in line_items:
            code = str(line.get("sub") or line.get("account") or "")
            minor = line.get("_minor")
            if minor is None:
                minor = int(float(line.get("amount") or 0) * 100)
            side = str(line.get("side") or "D").upper()
            debit = _minor_to_yuan(minor) if side == "D" else 0.0
            credit = _minor_to_yuan(minor) if side == "C" else 0.0
            out.append({
                "id": _stable_id("opening", e["event_id"], code, side),
                "period": period,
                "subject": catalog.get(code, code),
                "subject_code": code,
                "debit_balance": debit,
                "credit_balance": credit,
                "note": str(line.get("note") or ""),
                "updated_at": str(e["recorded_at"] or ""),
            })
    return out


def project_v1_docs(ledger, data_dir: Path) -> Dict[str, Any]:
    """把 v2 账本投影成 v1 数据目录。返回统计。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    db: sqlite3.Connection = ledger.db
    catalog = load_catalog()
    stats: Dict[str, Any] = {
        "voucher_lines": 0, "invoices": 0, "payroll": 0, "fixed_assets": 0,
        "bank_txns": 0, "stamp_duty": 0, "tax_adjustments": 0,
        "opening_balances": 0, "tax_periods": 0, "settings": 0, "drafts": 0,
        "posting_requests": 0,
        "opening_lines_excluded": 0,
    }

    # 1 凭证分录 → ledger.json
    vouchers = {r["voucher_no"]: r for r in
                db.execute("SELECT * FROM vouchers").fetchall()}
    raw_postings = db.execute(
        """SELECT p.*, e.rowid AS event_rowid, e.type AS event_type,
                  e.occurred_at, e.payload_json, e.status AS event_status,
                  v.status AS voucher_status
             FROM postings p JOIN vouchers v ON v.voucher_no = p.voucher_no
             JOIN events e ON e.event_id = p.event_id
            ORDER BY p.voucher_no, p.line_no"""
    ).fetchall()
    logical_to_actual: Dict[str, str] = {}
    event_to_voucher: Dict[str, str] = {}
    for p in raw_postings:
        alias_payload = _payload(p)
        if not alias_payload.get("adjusted_voucher_no"):
            event_to_voucher.setdefault(
                str(p["event_id"] or ""), str(p["voucher_no"] or "")
            )
        logical = str(alias_payload.get("v1_voucher_no") or "")
        actual = str(p["voucher_no"] or "")
        if (
            logical
            and logical != actual
            and str(p["voucher_status"] or "").upper() == "POSTED"
        ):
            logical_to_actual.setdefault(logical, actual)
    adjustment_vouchers = set()
    fold_targets = set()
    adjustment_nets = defaultdict(lambda: defaultdict(int))
    snapshot_by_target: Dict[str, Dict[str, Any]] = {}
    snapshot_version: Dict[str, tuple[int, int]] = {}
    for p in raw_postings:
        if p["event_type"] != "ADJUSTMENT":
            continue
        if (
            str(p["event_status"] or "").upper() != "POSTED"
            or str(p["voucher_status"] or "").upper() != "POSTED"
        ):
            continue
        payload = _payload(p)
        logical_target = str(payload.get("adjusted_voucher_no") or "")
        target = (
            event_to_voucher.get(
                str(payload.get("runtime_v1_target_event_id") or "")
            )
            or logical_to_actual.get(logical_target, logical_target)
        )
        if not target or not payload.get("runtime_v1_sync"):
            continue
        adjustment_vouchers.add(str(p["voucher_no"]))
        fold_targets.add(target)
        if isinstance(payload.get("runtime_v1_snapshot"), dict):
            version = (
                int(payload.get("runtime_v1_revision") or 0),
                int(p["event_rowid"] or 0),
            )
            if version >= snapshot_version.get(target, (-1, -1)):
                snapshot_version[target] = version
                snapshot_by_target[target] = payload["runtime_v1_snapshot"]
        signed = int(p["amount_minor"]) * (
            1 if str(p["side"]).upper() == "D" else -1
        )
        adjustment_nets[target][str(p["account_code"])] += signed

    lines: List[Dict] = []
    for p in raw_postings:
        v = vouchers.get(p["voucher_no"], {})
        payload = _payload(p)
        event_type = p["event_type"]
        source = SOURCE_BY_EVENT.get(event_type)
        if not source:
            payload_source = str(payload.get("v1_source") or "")
            v1_source = str(v["source"]) if v and v["source"] else ""
            source = (
                payload_source if payload_source in V1_SOURCES else
                v1_source if v1_source in V1_SOURCES else DEFAULT_SOURCE
            )
        code = str(p["account_code"])
        if p["voucher_no"] in adjustment_vouchers or p["voucher_no"] in fold_targets:
            continue
        amount = _minor_to_yuan(p["amount_minor"])
        debit = amount if p["side"] == "D" else 0.0
        credit = amount if p["side"] == "C" else 0.0
        if event_type == "OPENING_BALANCE":
            # v1 把期初放在 opening_balances.json，不进行情分录；
            # 否则 1002/3001 的期初会被重复计入本期发生额。
            stats["opening_lines_excluded"] += 1
            continue
        memo = str(p["memo"] or "")
        payload_lines = payload.get("lines") or []
        line_payload = next(
            (
                item for item in payload_lines
                if isinstance(item, dict)
                and (
                    int(item.get("line_no") or 0) == int(p["line_no"] or 0)
                    or (
                        str(item.get("origin_id") or "")
                        and str(item.get("origin_id") or "") == str(p["origin_id"] or "")
                    )
                )
            ),
            {},
        )
        counterparty = str(line_payload.get("counterparty")
                           or payload.get("counterparty")
                           or payload.get("vendor") or payload.get("customer")
                           or payload.get("employee_name") or "")
        invoice_no = str(line_payload.get("invoice_no")
                         or payload.get("invoice_no") or "")
        invoice_code = str(line_payload.get("invoice_code")
                           or payload.get("invoice_code") or "")
        tax_amount = _minor_to_yuan(int(
            line_payload.get("tax_amount_minor")
            or payload.get("tax_amount_minor") or 0
        ))
        posted = bool(v) and str(v["status"]).upper() == "POSTED"
        lines.append({
            "id": str(
                p["origin_id"] or line_payload.get("origin_id") or ""
            ) or _stable_id("line", p["voucher_no"], p["line_no"]),
            "voucher_no": p["voucher_no"],
            "line_no": int(p["line_no"]),
            "date": str((v["voucher_date"] if v else "") or p["occurred_at"] or "")[:10],
            "period": str((v["period"] if v else "") or str(p["occurred_at"])[:7]),
            "description": memo or event_type,
            "subject": str(p["subject_label"] or "") or catalog.get(code, code),
            "subject_code": code,
            "debit": debit,
            "credit": credit,
            "amount": debit or credit,
            "direction": "借方" if p["side"] == "D" else "贷方",
            "status": "已记账" if posted else "已反过账",
            "source": source,
            "invoice_no": invoice_no,
            "invoice_code": invoice_code,
            "counterparty": counterparty,
            "tax_amount": tax_amount,
            "tax_period_key": str(
                p["tax_period_key"] or line_payload.get("tax_period_key") or ""
            ),
            "attachment": str(line_payload.get("attachment")
                              or payload.get("attachment") or ""),
            "cash_flow_category": str(
                p["cf_category"] or line_payload.get("cf_category") or ""
            ),
            "posting_request_id": str(
                line_payload.get("posting_request_id")
                or payload.get("posting_request_id") or ""
            ),
            "ledger_event_id": str(p["event_id"] or ""),
            "ledger_voucher_no": str(p["voucher_no"] or ""),
            "created_at": str((v["created_at"] if v else "") or p["recorded_at"] or ""),
        })

    for target in sorted(fold_targets):
        source_rows = [
            p for p in raw_postings
            if str(p["voucher_no"]) == target
            and p["event_type"] != "OPENING_BALANCE"
        ]
        if not source_rows:
            continue
        first = source_rows[0]
        v = vouchers.get(target, {})
        payload = _payload(first)
        event_type = first["event_type"]
        source = SOURCE_BY_EVENT.get(event_type)
        if not source:
            payload_source = str(payload.get("v1_source") or "")
            v1_source = str(v["source"]) if v and v["source"] else ""
            source = (
                payload_source if payload_source in V1_SOURCES else
                v1_source if v1_source in V1_SOURCES else DEFAULT_SOURCE
            )
        snapshot = snapshot_by_target.get(target)
        if snapshot is not None:
            snapshot_date = str(snapshot.get("date") or "")[:10]
            snapshot_posted = bool(snapshot.get("posted"))
            snapshot_lines = snapshot.get("lines") if isinstance(
                snapshot.get("lines"), list
            ) else []
            if not snapshot_lines:
                continue
            for line_no, item in enumerate(snapshot_lines, start=1):
                if not isinstance(item, dict):
                    continue
                code = str(item.get("account_code") or "")
                amount = _minor_to_yuan(int(item.get("amount_minor") or 0))
                side = str(item.get("side") or "").upper()
                if not code or amount <= 0 or side not in {"D", "C"}:
                    continue
                lines.append({
                    "id": str(item.get("origin_id") or "")
                    or _stable_id("folded-snapshot", target, line_no, code, side),
                    "voucher_no": target,
                    "line_no": line_no,
                    "date": snapshot_date
                    or str((v["voucher_date"] if v else "")
                           or first["occurred_at"] or "")[:10],
                    "period": (snapshot_date or str(
                        (v["voucher_date"] if v else "") or first["occurred_at"] or ""
                    ))[:7],
                    "description": str(item.get("memo") or first["memo"] or event_type),
                    "subject": str(item.get("subject_label") or "")
                    or catalog.get(code, code),
                    "subject_code": code,
                    "debit": amount if side == "D" else 0.0,
                    "credit": amount if side == "C" else 0.0,
                    "amount": amount,
                    "direction": "借方" if side == "D" else "贷方",
                    "status": "已记账" if snapshot_posted else "已反过账",
                    "source": (
                        str(item.get("source") or "")
                        if str(item.get("source") or "") in V1_SOURCES
                        else source
                    ),
                    "invoice_no": str(item.get("invoice_no") or ""),
                    "invoice_code": str(item.get("invoice_code") or ""),
                    "counterparty": str(item.get("counterparty") or ""),
                    "tax_amount": _minor_to_yuan(
                        int(item.get("tax_amount_minor") or 0)
                    ),
                    "tax_period_key": str(item.get("tax_period_key") or ""),
                    "attachment": str(item.get("attachment") or ""),
                    "cash_flow_category": str(item.get("cf_category") or ""),
                    "posting_request_id": str(
                        item.get("posting_request_id") or ""
                    ),
                    "ledger_event_id": str(first["event_id"] or ""),
                    "ledger_voucher_no": target,
                    "created_at": str((v["created_at"] if v else "")
                                      or first["recorded_at"] or ""),
                })
            continue
        nets = defaultdict(int)
        for p in source_rows:
            signed = int(p["amount_minor"]) * (
                1 if str(p["side"]).upper() == "D" else -1
            )
            nets[str(p["account_code"])] += signed
        for code, amount_minor in adjustment_nets.get(target, {}).items():
            nets[code] += int(amount_minor)
        nets = {code: value for code, value in nets.items() if value}
        if not nets:
            continue
        posted = bool(v) and str(v["status"]).upper() == "POSTED"
        for line_no, code in enumerate(sorted(nets), start=1):
            amount_minor = nets[code]
            amount = _minor_to_yuan(abs(amount_minor))
            lines.append({
                "id": _stable_id("folded", target, code),
                "voucher_no": target,
                "line_no": line_no,
                "date": str((v["voucher_date"] if v else "")
                            or first["occurred_at"] or "")[:10],
                "period": str((v["period"] if v else "")
                              or str(first["occurred_at"])[:7]),
                "description": str(first["memo"] or event_type),
                "subject": str(first["subject_label"] or "")
                           or catalog.get(code, code),
                "subject_code": code,
                "debit": amount if amount_minor > 0 else 0.0,
                "credit": amount if amount_minor < 0 else 0.0,
                "amount": amount,
                "direction": "借方" if amount_minor > 0 else "贷方",
                "status": "已记账" if posted else "已反过账",
                "source": source,
                "invoice_no": str(payload.get("invoice_no") or ""),
                "invoice_code": str(payload.get("invoice_code") or ""),
                "counterparty": str(
                    payload.get("counterparty")
                    or payload.get("vendor")
                    or payload.get("customer")
                    or payload.get("employee_name")
                    or ""
                ),
                "tax_amount": _minor_to_yuan(
                    int(payload.get("tax_amount_minor") or 0)
                ),
                "tax_period_key": str(first["tax_period_key"] or ""),
                "attachment": str(payload.get("attachment") or ""),
                "cash_flow_category": str(first["cf_category"] or ""),
                "ledger_event_id": str(first["event_id"] or ""),
                "ledger_voucher_no": target,
                "created_at": str((v["created_at"] if v else "")
                                  or first["recorded_at"] or ""),
            })

    if fold_targets:
        lines.sort(key=lambda row: (
            str(row.get("voucher_no", "")), int(row.get("line_no") or 0)
        ))
    stats["voucher_lines"] = len(lines)
    _write(data_dir / "ledger.json", lines)

    # 2 发票 → invoices.json（按发票号排序，保证可复现）
    invoices = _docs_by_type(db, INVOICE_DOC_TYPE)
    invoices.sort(key=lambda r: (int(r.get("origin_index", 0)), str(r.get("invoice_no") or "")))
    for row in invoices:
        row.pop("_doc_key", None)
        row.pop("origin_index", None)
    stats["invoices"] = len(invoices)
    _write(data_dir / "invoices.json", invoices)

    # 3 侧表 → 各自 JSON
    for doc_type, fname in LIST_DOCS.items():
        rows = _docs_by_type(db, doc_type)
        for row in rows:
            row.pop("_doc_key", None)
        rows.sort(key=lambda r: int(r.get("origin_index", 0)))
        for row in rows:
            row.pop("origin_index", None)
        if doc_type == "BANK_TXN":
            for row in rows:
                if str(row.get("fingerprint") or "").strip():
                    continue
                amount = row.get("amount")
                try:
                    amount_text = f"{float(amount):.2f}"
                except (TypeError, ValueError):
                    amount_text = "0.00"
                raw = "|".join((
                    str(row.get("date") or ""),
                    str(row.get("direction") or ""),
                    amount_text,
                    str(row.get("summary") or "").strip(),
                    str(row.get("counterparty") or "").strip(),
                    str(row.get("account") or "").strip(),
                ))
                row["fingerprint"] = hashlib.sha256(
                    raw.encode("utf-8")
                ).hexdigest()
        opening_docs_authoritative = db.execute(
            "SELECT 1 FROM schema_meta "
            "WHERE key='v1_opening_documents_authoritative'"
        ).fetchone()
        if (
            doc_type == "OPENING_BALANCE_ROW"
            and not rows
            and not opening_docs_authoritative
        ):
            rows = _opening_rows_from_events(db, catalog)
            rows.sort(key=lambda r: (str(r.get("period") or ""),
                                     str(r.get("subject_code") or "")))
        key = {"PAYROLL_ROW": "payroll", "FIXED_ASSET": "fixed_assets",
               "BANK_TXN": "bank_txns", "STAMP_DUTY": "stamp_duty",
               "TAX_ADJUSTMENT": "tax_adjustments",
               "OPENING_BALANCE_ROW": "opening_balances", "DRAFT": "drafts"}[doc_type]
        stats[key] = len(rows)
        _write(data_dir / fname, rows)
    for doc_type, fname in DICT_DOCS.items():
        rows = _docs_by_type(db, doc_type)
        blob = {}
        rows.sort(key=lambda r: int(r.get("origin_index", 0)))
        for row in rows:
            key = str(row.get("_doc_key") or row.get("period") or "")
            scalar = row.pop("_scalar", None)
            row.pop("_doc_key", None)
            row.pop("origin_index", None)
            if key:
                blob[key] = scalar if scalar is not None else row
        if doc_type == "SETTINGS" and blob:
            # 政策包的依据（文号/日期/有效期）并进 settings.policy_sources，
            # 让导出的「政策依据」表显示真实生效过的政策，而不只是内置默认清单。
            sources = _policy_sources(db)
            if sources:
                existing = blob.get("policy_sources")
                if isinstance(existing, list):
                    seen = {str(s.get("doc_no") or "") for s in existing
                            if isinstance(s, dict)}
                    for item in sources:
                        if item["doc_no"] not in seen:
                            seen.add(item["doc_no"])
                            existing.append(item)
                    blob["policy_sources"] = existing
                else:
                    blob["policy_sources"] = sources
        if doc_type == "TAX_PERIOD":
            stats["tax_periods"] = len(blob)
        elif doc_type == "POSTING_REQUEST":
            stats["posting_requests"] = len(blob)
        else:
            stats["settings"] = len(blob)
        _write(data_dir / fname, blob)
    # The operation log is owned by the application audit subsystem. Preserve
    # an existing log; only bootstrap an empty compatibility file in a fresh
    # projection directory.
    if not (data_dir / "operation_log.json").exists():
        _write(data_dir / "operation_log.json", [])
    return stats


def _policy_sources(db) -> list:
    """政策包依据 → policy_sources 条目（按 pack_id 排序，去重由调用方做）。"""
    try:
        rows = db.execute(
            "SELECT pack_id, version, effective_from, status, basis_json "
            "FROM policy_packs ORDER BY pack_id").fetchall()
    except Exception:
        return []
    out = []
    for row in rows:
        for item in json.loads(row["basis_json"] or "[]"):
            if not isinstance(item, dict):
                continue
            doc_no = str(item.get("doc_no") or "").strip()
            if not doc_no:
                continue
            out.append({"doc_no": doc_no,
                        "title": str(item.get("title") or ""),
                        "date": str(item.get("date") or ""),
                        "expires": str(item.get("expires") or ""),
                        "url": str(item.get("url") or ""),
                        "pack_id": row["pack_id"],
                        "version": row["version"],
                        "effective_from": row["effective_from"] or "",
                        "status": row["status"]})
    try:
        legal_rows = db.execute(
            "SELECT * FROM legal_references WHERE status='ACTIVE' "
            "ORDER BY effective_from, reference_id"
        ).fetchall()
    except Exception:
        legal_rows = []
    for row in legal_rows:
        doc_no = str(row["doc_no"] or "").strip()
        if not doc_no:
            continue
        out.append({
            "doc_no": doc_no,
            "title": str(row["title"] or ""),
            "date": str(row["issued_at"] or ""),
            "expires": str(row["expires"] or ""),
            "url": str(row["url"] or ""),
            "pack_id": "legal-reference",
            "version": row["version"],
            "effective_from": row["effective_from"] or "",
            "status": row["status"],
        })
    return out


def _write(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def build_store(ledger, data_dir: Path, profile_key: str = "enterprise",
                profile_label: str = "小企业会计",
                accounting_standard: str = "小企业会计准则"):
    """投影 + 打开 v1 FinanceDataStore（报表层入口）。

    profile/standard 必须与账套一致，否则导出器会走事业单位分支、
    丢掉会小企 01/02/03 与总账明细账。
    """
    from finance_store import FinanceDataStore
    project_v1_docs(ledger, data_dir)
    return FinanceDataStore(data_dir, profile_key, profile_label, accounting_standard)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger_db")
    ap.add_argument("out_dir")
    args = ap.parse_args(argv)
    from ledger import Ledger
    led = Ledger(Path(args.ledger_db), device="projection")
    stats = project_v1_docs(led, Path(args.out_dir))
    led.close()
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
