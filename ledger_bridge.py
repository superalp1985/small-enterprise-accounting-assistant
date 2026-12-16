#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime bridge between the v2 event ledger and the v1 UI/read model.

The event ledger is the primary accounting record. Existing Tk modules still
consume FinanceDataStore, so this bridge:

* mirrors new or changed legacy vouchers into v2 as append-only events, and
* projects the complete v2 state back into FinanceDataStore documents.

No bridge write is allowed to mutate a posted event. A legacy edit becomes a
new balancing adjustment event.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List

from finance_store import FinanceDataStore
from ledger import Ledger, LedgerError, ulid
from migrate_v1_v2 import event_type_for, migrate
from v2_projection import project_v1_docs


_LIST_DOCS = {
    "payroll.json": "PAYROLL_ROW",
    "fixed_assets.json": "FIXED_ASSET",
    "bank_transactions.json": "BANK_TXN",
    "stamp_duty.json": "STAMP_DUTY",
    "tax_adjustments.json": "TAX_ADJUSTMENT",
    "opening_balances.json": "OPENING_BALANCE_ROW",
    "drafts.json": "DRAFT",
}
_DICT_DOCS = {
    "tax_periods.json": "TAX_PERIOD",
    "settings.json": "SETTINGS",
}


def _minor(value: Any) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise LedgerError(f"布尔值不是金额：{value!r}")
    number = Decimal(str(value).replace(",", "").strip())
    scaled = number.scaleb(2)
    if scaled != scaled.to_integral_value():
        raise LedgerError(f"金额超过两位小数：{value!r}")
    return int(scaled)


def _doc_id(doc_type: str, doc_key: str) -> str:
    digest = hashlib.sha256(
        f"{doc_type}|{doc_key}".encode("utf-8")
    ).hexdigest()[:20]
    return f"runtime-{digest}"


def _account_code(row: Dict[str, Any]) -> str:
    code = str(row.get("subject_code") or "").strip()
    if code:
        return code
    subject = str(row.get("subject") or "").strip()
    return subject.split(maxsplit=1)[0] if subject else ""


def _voucher_line(row: Dict[str, Any]) -> Dict[str, Any]:
    debit = _minor(row.get("debit"))
    credit = _minor(row.get("credit"))
    if debit and credit:
        raise LedgerError(
            f"凭证 {row.get('voucher_no')} 同一分录借贷同时有值"
        )
    return {
        "line_no": int(row.get("line_no") or 0),
        "account_code": _account_code(row),
        "side": "D" if debit else "C",
        "amount_minor": debit or credit,
        "memo": str(row.get("description") or ""),
        "origin_id": str(row.get("id") or ""),
        "subject_label": str(row.get("subject") or ""),
        "tax_period_key": str(row.get("tax_period_key") or ""),
        "cf_category": str(row.get("cash_flow_category") or ""),
    }


class LedgerBridge:
    """Keep FinanceDataStore and the append-only v2 ledger in lockstep."""

    def __init__(self, store: FinanceDataStore, ledger_path: Path | str | None = None):
        self.store = store
        self.path = Path(ledger_path or (Path(store.data_dir) / "v2_ledger.db"))
        self.ledger = Ledger(self.path)
        if not self.ledger.db.execute(
            "SELECT 1 FROM events LIMIT 1"
        ).fetchone():
            self.ledger.close()
            migrate(Path(store.data_dir), self.path)
            self.ledger = Ledger(self.path)
        violations = self.ledger.invariants()
        if violations:
            self.ledger.close()
            raise LedgerError(
                "v2事件账本启动校验失败：" + "；".join(violations[:5])
            )
        self._busy = False
        self.on_projected = None
        self.refresh_store()
        self.store.set_document_listener(self._on_store_write)

    def close(self):
        try:
            self.store.set_document_listener(None)
        finally:
            self.ledger.close()

    def refresh_store(self, notify: bool = False):
        """Project the entire v2 ledger into the legacy read model."""
        self.ledger.rebuild_balances()
        with tempfile.TemporaryDirectory(prefix="accounting-v2-projection-") as td:
            temp = Path(td)
            project_v1_docs(self.ledger, temp)
            documents = {}
            for path in temp.iterdir():
                if path.is_file() and path.suffix == ".json":
                    documents[path.name] = json.loads(
                        path.read_text(encoding="utf-8")
                    )
        self.store.replace_documents_from_ledger(documents)
        if notify and self.on_projected is not None:
            self.on_projected()

    def publish_ledger_change(self):
        """Refresh legacy readers after a GUI mutation performed on v2."""
        self.refresh_store(notify=True)

    def _on_store_write(self, names: List[str]):
        if self._busy or all(name == "operation_log.json" for name in names):
            return
        self.sync_from_store()

    def sync_from_store(self):
        """Append missing/changed legacy facts to v2 without duplicating data."""
        if self._busy:
            return
        self._busy = True
        try:
            self._sync_side_documents()
            self._sync_vouchers()
            self.refresh_store()
        finally:
            self._busy = False

    def _sync_side_documents(self):
        db = self.ledger.db
        with db:
            for filename, doc_type in _LIST_DOCS.items():
                rows = self.store._read_json(self.store.data_dir / filename, [])
                if not isinstance(rows, list):
                    continue
                db.execute("DELETE FROM documents WHERE doc_type=?", (doc_type,))
                for index, raw in enumerate(rows):
                    row = dict(raw)
                    key = str(row.get("id") or f"{doc_type}-{index}")
                    facts = dict(row)
                    facts["origin_index"] = index
                    if doc_type == "BANK_TXN":
                        facts.pop("fingerprint", None)
                    db.execute(
                        """INSERT OR REPLACE INTO documents(
                               doc_id, artifact_sha256, doc_type, doc_key,
                               issuer, receiver, business_date, parser_version,
                               facts_json)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            _doc_id(doc_type, key), None, doc_type, key,
                            str(row.get("employee_name") or row.get("asset_name")
                                or row.get("counterparty") or row.get("item") or ""),
                            "",
                            str(row.get("pay_date") or row.get("purchase_date")
                                or row.get("date") or "")[:10] or None,
                            "v1-runtime-sync",
                            json.dumps(facts, ensure_ascii=False, sort_keys=True),
                        ),
                    )

            invoices = self.store.list_invoices()
            db.execute("DELETE FROM documents WHERE doc_type='INVOICE'")
            for index, raw in enumerate(invoices):
                row = dict(raw)
                key = str(row.get("invoice_no") or row.get("id") or f"invoice-{index}")
                facts = {**row, "origin_index": index}
                db.execute(
                    """INSERT OR REPLACE INTO documents(
                           doc_id, artifact_sha256, doc_type, doc_key,
                           issuer, receiver, business_date, parser_version,
                           facts_json)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        _doc_id("INVOICE", key), None, "INVOICE", key,
                        str(row.get("issuer") or row.get("buyer_name") or ""),
                        str(row.get("receiver") or row.get("seller_name") or ""),
                        str(row.get("invoice_date") or row.get("date") or "")[:10] or None,
                        "v1-runtime-sync",
                        json.dumps(facts, ensure_ascii=False, sort_keys=True),
                    ),
                )

            for filename, doc_type in _DICT_DOCS.items():
                blob = self.store._read_json(self.store.data_dir / filename, {})
                if not isinstance(blob, dict):
                    continue
                db.execute("DELETE FROM documents WHERE doc_type=?", (doc_type,))
                for index, (key, value) in enumerate(blob.items()):
                    facts = (
                        {**value, "origin_index": index}
                        if isinstance(value, dict)
                        else {"_scalar": value, "origin_index": index}
                    )
                    db.execute(
                        """INSERT OR REPLACE INTO documents(
                               doc_id, artifact_sha256, doc_type, doc_key,
                               issuer, receiver, business_date, parser_version,
                               facts_json)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            _doc_id(doc_type, str(key)), None, doc_type, str(key),
                            "", "", None, "v1-runtime-sync",
                            json.dumps(facts, ensure_ascii=False, sort_keys=True),
                        ),
                    )

    def _sync_vouchers(self):
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in self.store.list_vouchers(include_unposted=True):
            groups[str(row.get("voucher_no") or "")].append(dict(row))
        adjustment_maps, adjustment_vouchers = self._adjustment_maps()
        for voucher_no, rows in groups.items():
            if not voucher_no:
                continue
            desired_posted = any(
                str(row.get("status") or "") != self.store.UNPOSTED_STATUS
                for row in rows
            )
            desired_lines = [_voucher_line(row) for row in rows]
            current = [dict(row) for row in self.ledger.db.execute(
                """SELECT p.*, v.voucher_date, v.period, v.status AS voucher_status
                     FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
                    WHERE p.voucher_no=? ORDER BY p.line_no""",
                (voucher_no,),
            )]
            if not current:
                self._append_voucher_group(
                    voucher_no, rows, desired_lines, desired_posted
                )
                continue

            current_posted = any(
                str(row.get("voucher_status") or "").upper() == "POSTED"
                for row in current
            )
            current_map = self._net_map(current) if current_posted else {}
            if current_posted:
                current_map = self._add_maps(
                    current_map, adjustment_maps.get(voucher_no, {})
                )
            desired_map = self._net_map(desired_lines) if desired_posted else {}
            if current_map == desired_map:
                continue

            delta = {
                code: desired_map.get(code, 0) - current_map.get(code, 0)
                for code in set(desired_map) | set(current_map)
            }
            delta = {code: amount for code, amount in delta.items() if amount}
            if not delta:
                continue
            self._append_adjustment(voucher_no, rows, delta, current)

        # A legacy delete (or undo-close) removes a voucher from the v1 read
        # model but historical v2 postings must remain immutable. Reconcile
        # vanished vouchers by appending a zeroing adjustment. Adjustment
        # vouchers themselves are never projected to v1 and must be skipped.
        # Re-read after the group loop because it may have appended new
        # adjustment vouchers during this same sync pass.
        adjustment_maps, adjustment_vouchers = self._adjustment_maps()
        existing = {row[0] for row in self.ledger.db.execute(
            "SELECT voucher_no FROM vouchers "
            "WHERE status='POSTED' AND source<>'OPENING_BALANCE'"
        )}
        for voucher_no in sorted(existing - set(groups) - adjustment_vouchers):
            current = [dict(row) for row in self.ledger.db.execute(
                """SELECT p.*, v.voucher_date, v.period, v.status AS voucher_status
                     FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
                    WHERE p.voucher_no=? ORDER BY p.line_no""",
                (voucher_no,),
            )]
            if not current:
                continue
            effective = self._add_maps(
                self._net_map(current), adjustment_maps.get(voucher_no, {})
            )
            if not effective:
                continue
            delta = {code: -amount for code, amount in effective.items() if amount}
            if delta:
                self._append_adjustment(
                    voucher_no,
                    [{"date": str(current[0].get("voucher_date") or "")[:10]}],
                    delta,
                    current,
                )

    def _adjustment_maps(self):
        """Return cumulative adjustment nets keyed by original voucher number."""
        maps: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        adjustment_vouchers = set()
        rows = self.ledger.db.execute(
            """SELECT e.payload_json, p.voucher_no, p.account_code, p.side,
                      p.amount_minor
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                WHERE e.type='ADJUSTMENT'"""
        )
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            target = str(payload.get("adjusted_voucher_no") or "")
            if not target or not payload.get("runtime_v1_sync"):
                continue
            adjustment_vouchers.add(str(row["voucher_no"]))
            amount = int(row["amount_minor"] or 0)
            signed = amount if str(row["side"]).upper() == "D" else -amount
            maps[target][str(row["account_code"])] += signed
        return (
            {
                target: {code: amount for code, amount in values.items() if amount}
                for target, values in maps.items()
            },
            adjustment_vouchers,
        )

    @staticmethod
    def _add_maps(
        left: Dict[str, int], right: Dict[str, int]
    ) -> Dict[str, int]:
        result = defaultdict(int, left)
        for code, amount in (right or {}).items():
            result[code] += int(amount)
        return {code: amount for code, amount in result.items() if amount}

    @staticmethod
    def _net_map(lines: Iterable[Dict[str, Any]]) -> Dict[str, int]:
        result: Dict[str, int] = defaultdict(int)
        for row in lines:
            if "amount_minor" in row:
                side = str(row.get("side") or "").upper()
                amount = int(row.get("amount_minor") or 0)
                account = str(row.get("account_code") or "")
            else:
                side = "D" if _minor(row.get("debit")) else "C"
                amount = _minor(row.get("debit")) or _minor(row.get("credit"))
                account = _account_code(row)
            result[account] += amount if side == "D" else -amount
        return {key: value for key, value in result.items() if value}

    def _append_voucher_group(self, voucher_no: str, rows: List[Dict[str, Any]],
                              lines: List[Dict[str, Any]], posted: bool):
        date = str(rows[0].get("date") or "")[:10] or "1970-01-01"
        source = str(rows[0].get("source") or "")
        event_type = event_type_for(source, rows)
        total = sum(int(line["amount_minor"]) for line in lines)
        eid = self.ledger.append_event(
            event_type,
            date,
            {
                "alloc_total_minor": total,
                "lines": lines,
                "v1_voucher_no": voucher_no,
                "v1_source": source,
                "memo": str(rows[0].get("description") or ""),
                "runtime_v1_sync": True,
            },
            status="POSTED" if posted else "DRAFT",
        )
        self.ledger.add_voucher(
            voucher_no, date, event_type,
            status="POSTED" if posted else "DRAFT",
        )
        for line_no, line in enumerate(lines, start=1):
            posting_id = self.ledger.add_posting(
                voucher_no,
                line_no,
                line["account_code"],
                line["side"],
                line["amount_minor"],
                eid,
                memo=line["memo"],
                tax_period_key=line["tax_period_key"] or None,
                cf_category=line["cf_category"] or None,
                subject_label=line["subject_label"] or None,
                origin_id=line["origin_id"] or None,
            )
            self.ledger.add_allocation(
                eid, "POSTING", posting_id, line["amount_minor"],
                rule_id="v1-runtime-sync",
            )
        self.ledger.post_event(eid, voucher_no)

    def _append_adjustment(self, voucher_no: str, rows: List[Dict[str, Any]],
                           delta: Dict[str, int], current: List[Dict[str, Any]]):
        lines = []
        for index, (account, amount) in enumerate(sorted(delta.items()), start=1):
            lines.append({
                "line_no": index,
                "account_code": account,
                "side": "D" if amount > 0 else "C",
                "amount_minor": abs(amount),
                "memo": f"旧界面修改 {voucher_no} 的追加调整",
            })
        debit = sum(line["amount_minor"] for line in lines if line["side"] == "D")
        credit = sum(line["amount_minor"] for line in lines if line["side"] == "C")
        if debit != credit:
            raise LedgerError(
                f"旧界面修改凭证 {voucher_no} 后不平衡：借 {debit} 贷 {credit}"
            )
        date = str(
            rows[0].get("date")
            or (current[0].get("voucher_date") if current else "")
            or "1970-01-01"
        )[:10]
        total = debit + credit
        eid = self.ledger.append_event(
            "ADJUSTMENT",
            date,
            {
                "alloc_total_minor": total,
                "lines": lines,
                "adjusted_voucher_no": voucher_no,
                "runtime_v1_sync": True,
            },
            status="POSTED",
        )
        adjusted_no = f"ADJ-{ulid()[:14]}"
        self.ledger.add_voucher(adjusted_no, date, "ADJUSTMENT", status="POSTED")
        for index, line in enumerate(lines, start=1):
            posting_id = self.ledger.add_posting(
                adjusted_no, index, line["account_code"], line["side"],
                line["amount_minor"], eid, memo=line["memo"],
            )
            self.ledger.add_allocation(
                eid, "POSTING", posting_id, line["amount_minor"],
                rule_id="v1-runtime-sync",
            )
        self.ledger.post_event(eid, adjusted_no)
