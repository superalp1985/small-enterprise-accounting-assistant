#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified invoice-direction and review-entry validation.

The same rules are used by the batch review screen, the confirmation dialog
and period-end checks so a mistaken UI change cannot silently reach the ledger.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple


REVENUE_CODES = {"5001", "5051", "5111", "5301"}


def invoice_identity_key(item: Dict[str, Any]) -> Optional[tuple[str, str]]:
    """Return a usable invoice identity; a batch code alone is not unique."""
    code = str(item.get("invoice_code") or "").strip().upper()
    number = str(item.get("invoice_no") or "").strip().upper()
    return (code, number) if number else None


def invoice_keys_compatible(
    first: Optional[tuple[str, str]],
    second: Optional[tuple[str, str]],
) -> bool:
    if not first or not second:
        return False
    code1, number1 = first
    code2, number2 = second
    if not number1 or number1 != number2:
        return False
    return not code1 or not code2 or code1 == code2


class InvoiceIdentityRegistry:
    """Fast shared duplicate registry used by import, posting and validation."""

    def __init__(self, rows: Iterable[Dict[str, Any]] = ()) -> None:
        self.by_number: Dict[str, List[str]] = defaultdict(list)
        for row in rows:
            key = invoice_identity_key(row)
            if key:
                self.add(key)

    def contains(self, key: Optional[tuple[str, str]]) -> bool:
        if not key:
            return False
        code, number = key
        return any(not code or not prior or code == prior for prior in self.by_number.get(number, []))

    def add(self, key: Optional[tuple[str, str]]) -> None:
        if not key:
            return
        code, number = key
        codes = self.by_number[number]
        if code not in codes:
            codes.append(code)

    def remove(self, key: Optional[tuple[str, str]]) -> None:
        if not key:
            return
        code, number = key
        codes = self.by_number.get(number)
        if not codes:
            return
        if code in codes:
            codes.remove(code)
        if not codes:
            self.by_number.pop(number, None)

    def replace(
        self,
        old_key: Optional[tuple[str, str]],
        new_key: Optional[tuple[str, str]],
    ) -> None:
        self.remove(old_key)
        self.add(new_key)


def normalize_tax_id(value: Any) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(value or "")).upper()


def normalize_name(value: Any) -> str:
    return re.sub(r"[\s（）()·.，,。]", "", str(value or "")).casefold()


def subject_code(subject: Any) -> str:
    match = re.match(r"\s*(\d{4})", str(subject or ""))
    return match.group(1) if match else ""


def build_confirmation_snapshot(
    item: Dict[str, Any],
    company_tax_id: str = "",
    company_name: str = "",
) -> Dict[str, str]:
    """Bind a manual direction confirmation to the exact transaction identity."""
    return {
        "company_tax_id": normalize_tax_id(company_tax_id),
        "company_name": normalize_name(company_name),
        "seller_tax_id": normalize_tax_id(item.get("seller_tax_id")),
        "seller": normalize_name(item.get("seller")),
        "buyer_tax_id": normalize_tax_id(item.get("buyer_tax_id")),
        "buyer": normalize_name(item.get("buyer")),
        "invoice_code": str(item.get("invoice_code") or "").strip().upper(),
        "invoice_no": str(item.get("invoice_no") or "").strip().upper(),
        "invoice_type": str(item.get("invoice_type") or "").strip(),
        "direction": str(item.get("direction") or "").strip(),
    }


def validate_entry_pair(
    subject: Any,
    counter_subject: Any,
    invoice_type: Any,
    direction: Any,
    revenue_codes: Optional[Iterable[str]] = None,
) -> List[str]:
    """Validate the visible two-line entry before it can be posted."""
    errors: List[str] = []
    allowed_revenue = set(revenue_codes or REVENUE_CODES)
    primary = str(subject or "").strip()
    counter = str(counter_subject or "").strip()
    kind = str(invoice_type or "").strip()
    side = str(direction or "").strip()
    if not primary:
        errors.append("必须选择会计科目")
    if not counter:
        errors.append("必须选择对方科目")
    if primary and counter and primary == counter:
        errors.append("会计科目和对方科目不能相同")
    if kind not in {"进项", "销项"}:
        errors.append("票据方向必须选择进项或销项")
    if side not in {"借方", "贷方"}:
        errors.append("借贷方向必须选择借方或贷方")
    if kind == "销项" and side != "贷方":
        errors.append("销项票必须使用贷方收入/贷方主科目方向")
    if kind == "进项" and side != "借方":
        errors.append("进项票必须使用借方成本费用/资产方向")
    if kind == "进项" and subject_code(primary) in allowed_revenue:
        errors.append("进项票不能登记到收入类科目，请核对票据方向与科目")
    if kind in {"进项", "销项"} and subject_code(counter) in allowed_revenue:
        errors.append("收入类科目应作为销项主科目，不能放在对方科目")
    if kind == "销项" and primary and subject_code(primary) not in allowed_revenue:
        errors.append("普通销项票据主科目必须为收入类科目，不能只做资产往来")
    return errors


def validate_posting_item(
    item: Dict[str, Any],
    *,
    company_tax_id: str = "",
    company_name: str = "",
    revenue_codes: Optional[Iterable[str]] = None,
) -> List[str]:
    """Return blocking errors for one batch-review item."""
    allowed_revenue = set(revenue_codes or REVENUE_CODES)
    errors = validate_entry_pair(
        item.get("matched_subject"),
        item.get("counter_subject"),
        item.get("invoice_type"),
        item.get("direction"),
        revenue_codes=allowed_revenue,
    )
    company_id = normalize_tax_id(company_tax_id)
    seller_id = normalize_tax_id(item.get("seller_tax_id"))
    buyer_id = normalize_tax_id(item.get("buyer_tax_id"))
    kind = str(item.get("invoice_type") or "").strip()

    if company_id:
        if seller_id and seller_id == company_id and kind != "销项":
            errors.append("销售方税号为本企业，但票据方向登记为进项")
        if buyer_id and buyer_id == company_id and kind != "进项":
            errors.append("购买方税号为本企业，但票据方向登记为销项")
        if (
            seller_id and buyer_id
            and seller_id != company_id and buyer_id != company_id
        ):
            if not item.get("manual_direction_confirmed"):
                errors.append("购销双方税号均非本企业，请人工确认票据方向后再入账")
            else:
                expected = build_confirmation_snapshot(
                    item, company_tax_id, company_name
                )
                if item.get("manual_direction_confirmation") != expected:
                    errors.append(
                        "人工方向确认与本企业或交易身份不一致，请重新确认"
                    )
    company = normalize_name(company_name)
    seller = normalize_name(item.get("seller"))
    buyer = normalize_name(item.get("buyer"))
    if company and seller == company and not seller_id and kind != "销项":
        errors.append("销售方为本企业，但票据方向登记为进项")
    if company and buyer == company and not buyer_id and kind != "进项":
        errors.append("购买方为本企业，但票据方向登记为销项")

    document_type = str(item.get("document_type") or "")
    if (
        subject_code(item.get("matched_subject")) in allowed_revenue
        and str(item.get("direction") or "") == "借方"
        and document_type != "红字发票"
    ):
        errors.append("普通销售票据不能把收入类科目登记在借方")
    return list(dict.fromkeys(errors))


def find_invoice_mismatches(
    rows: Iterable[Dict[str, Any]],
    *,
    company_tax_id: str = "",
    company_name: str = "",
    revenue_codes: Optional[Iterable[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Detect persisted invoice direction conflicts.

    Returns ``(direction_conflicts, revenue_debit_rows)`` for the period-end
    and filing validation report.
    """
    company_id = normalize_tax_id(company_tax_id)
    company = normalize_name(company_name)
    allowed_revenue = set(revenue_codes or REVENUE_CODES)
    conflicts: List[Dict[str, Any]] = []
    revenue_debits: List[Dict[str, Any]] = []
    for row in rows:
        kind = str(row.get("invoice_type") or "")
        seller_id = normalize_tax_id(row.get("seller_tax_id"))
        buyer_id = normalize_tax_id(row.get("buyer_tax_id"))
        conflict = ""
        if company_id and seller_id == company_id and kind != "销项":
            conflict = "销售方税号为本企业但登记为进项"
        elif company_id and buyer_id == company_id and kind != "进项":
            conflict = "购买方税号为本企业但登记为销项"
        seller = normalize_name(row.get("seller"))
        buyer = normalize_name(row.get("buyer"))
        if not conflict and company and not seller_id and seller == company and kind != "销项":
            conflict = "销售方为本企业但登记为进项"
        elif not conflict and company and not buyer_id and buyer == company and kind != "进项":
            conflict = "购买方为本企业但登记为销项"
        if conflict:
            conflicts.append({**row, "_conflict": conflict})

        code = subject_code(row.get("subject") or row.get("subject_code"))
        debit = float(row.get("debit") or 0)
        credit = float(row.get("credit") or 0)
        if (
            code in allowed_revenue
            and debit > 0
            and row.get("document_type") != "红字发票"
            and row.get("source") not in {"period_close", "tax_accrual"}
            and row.get("invoice_no")
        ):
            revenue_debits.append(dict(row))
        if code in allowed_revenue and (debit < 0 or credit < 0):
            revenue_debits.append(dict(row))
    return conflicts, revenue_debits
