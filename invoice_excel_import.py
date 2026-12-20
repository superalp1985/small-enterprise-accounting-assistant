#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Import invoice drafts from tax-system Excel query exports."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from openpyxl import load_workbook

from tax_engine import parse_decimal_money

try:
    import xlrd
except ImportError:  # pragma: no cover - dependency error is reported to the user
    xlrd = None


BASE_SHEET_ALIASES = ("发票基础信息", "发票信息", "基础信息")
DETAIL_SHEET_ALIASES = ("信息汇总表", "发票明细", "明细信息")
VOID_STATUSES = {"作废", "已作废", "异常", "失控", "红冲作废"}


class InvoiceExcelImportError(ValueError):
    """Raised when a workbook is not a supported invoice export."""


class _XlsSheetAdapter:
    """Expose the small openpyxl worksheet surface used by this importer."""

    def __init__(self, sheet, datemode: int):
        self._sheet = sheet
        self._datemode = datemode
        self.title = sheet.name

    def iter_rows(self, min_row=1, max_row=None, values_only=True):
        start = max(int(min_row or 1) - 1, 0)
        stop = self._sheet.nrows if max_row is None else min(int(max_row), self._sheet.nrows)
        for row_index in range(start, stop):
            values = []
            for column_index in range(self._sheet.ncols):
                cell = self._sheet.cell(row_index, column_index)
                value = cell.value
                if xlrd is not None and cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        value = xlrd.xldate_as_datetime(value, self._datemode)
                    except (TypeError, ValueError, xlrd.XLDateError):
                        pass
                values.append(value)
            yield tuple(values)


class _XlsWorkbookAdapter:
    def __init__(self, book):
        self._book = book
        self.sheetnames = list(book.sheet_names())
        self.worksheets = [
            _XlsSheetAdapter(book.sheet_by_name(name), book.datemode)
            for name in self.sheetnames
        ]
        self._worksheets_by_name = {sheet.title: sheet for sheet in self.worksheets}

    def __getitem__(self, name):
        return self._worksheets_by_name[name]

    def close(self):
        release = getattr(self._book, "release_resources", None)
        if callable(release):
            release()


def _open_workbook(source: Path):
    if source.suffix.lower() == ".xls":
        if xlrd is None:
            raise InvoiceExcelImportError(
                "当前安装缺少旧版Excel读取组件，请安装完整更新后重试"
            )
        return _XlsWorkbookAdapter(xlrd.open_workbook(str(source), on_demand=True))
    return load_workbook(source, read_only=True, data_only=True)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return format(value, ".0f")
        return format(value, ".15g")
    return str(value).strip()


def _money(value: Any) -> float:
    parsed, _error = _parse_money(value)
    return parsed if parsed is not None else 0.0


def _parse_money(value: Any) -> Tuple[Optional[float], str]:
    text = _text(value).replace("￥", "").replace("¥", "").strip()
    if not text:
        return 0.0, ""
    parsed = parse_decimal_money(text)
    if parsed is None:
        return None, f"无法识别金额“{text}”"
    return float(parsed), ""


def _date_text(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = _text(value)
    match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if not match:
        return ""
    try:
        return date(*(int(part) for part in match.groups())).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _normalized_tax_id(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value)).upper()


def _header_map(row: Iterable[Any]) -> Dict[str, int]:
    return {_text(value).replace("\n", "").replace(" ", ""): index for index, value in enumerate(row)}


def _value(row: Tuple[Any, ...], headers: Dict[str, int], *names: str) -> Any:
    for name in names:
        index = headers.get(name.replace(" ", ""))
        if index is not None and index < len(row):
            return row[index]
    return None


def _invoice_key(row: Tuple[Any, ...], headers: Dict[str, int],
                 row_number: int = 0) -> Optional[Tuple[str, str]]:
    digital = _text(_value(row, headers, "数电发票号码", "全电发票号码"))
    if digital:
        return "digital", digital
    code = _text(_value(row, headers, "发票代码"))
    number = _text(_value(row, headers, "发票号码"))
    if number:
        return code, number
    if code:
        # A shared invoice code without a number is not a unique invoice
        # identity. Keep each source row separate and require manual grouping.
        identity = "|".join([
            str(row_number),
            code,
            _text(_value(row, headers, "开票日期")),
            _normalized_tax_id(_value(row, headers, "销方识别号", "销售方识别号")),
            _normalized_tax_id(_value(row, headers, "购方识别号", "购买方识别号")),
        ])
        return "NO-NUMBER", identity
    return None


def _find_sheet(workbook, aliases: Iterable[str], required_headers: Iterable[str],
                exclude_sheet=None):
    for alias in aliases:
        if alias in workbook.sheetnames and workbook[alias] is not exclude_sheet:
            return workbook[alias]
    required = set(required_headers)
    for sheet in workbook.worksheets:
        if sheet is exclude_sheet:
            continue
        rows = sheet.iter_rows(min_row=1, max_row=1, values_only=True)
        first = next(rows, ())
        if required.issubset(_header_map(first)):
            return sheet
    return None


def _sheet_row_count(sheet) -> int:
    """Return a best-effort row count for both openpyxl and xlrd adapters."""
    value = getattr(sheet, "max_row", None)
    if value is None:
        value = getattr(getattr(sheet, "_sheet", None), "nrows", None)
    try:
        return max(int(value or 0), 1)
    except (TypeError, ValueError):
        return 1


def _rows(
    sheet,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    stage: str = "",
):
    iterator = sheet.iter_rows(values_only=True)
    headers = _header_map(next(iterator, ()))
    total = _sheet_row_count(sheet)
    for row_number, row in enumerate(iterator, start=2):
        if progress_callback and (row_number == 2 or row_number % 25 == 0 or row_number >= total):
            progress_callback(min(row_number, total), total, stage)
        if any(value not in (None, "") for value in row):
            yield row_number, row, headers


def _tax_categories(descriptions: Iterable[str]) -> List[str]:
    values = []
    seen = set()
    for description in descriptions:
        for category in re.findall(r"\*([^*]{1,30})\*", description):
            cleaned = category.strip()
            if cleaned and cleaned not in seen:
                values.append(cleaned)
                seen.add(cleaned)
    return values


def _is_non_postable_status(status: str) -> bool:
    compact = str(status or "").replace(" ", "")
    return (
        compact in VOID_STATUSES
        or "作废" in compact
        or "异常" in compact
        or "失控" in compact
        or compact.startswith("已红冲")
    )


def read_tax_invoice_workbook(
    source: Path,
    company_tax_id: str = "",
    company_industry: str = "",
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> List[Dict[str, Any]]:
    """Return one review draft per invoice from a tax-system xls/xlsx/xlsm export."""
    source = Path(source).resolve()
    if source.suffix.lower() not in {".xls", ".xlsx", ".xlsm"}:
        raise InvoiceExcelImportError("仅支持税务系统导出的 .xls、.xlsx 或 .xlsm 文件")
    try:
        workbook = _open_workbook(source)
    except Exception as exc:
        raise InvoiceExcelImportError(f"无法读取Excel文件：{exc}") from exc
    try:
        return _read_loaded_tax_invoice_workbook(
            workbook, source, company_tax_id, company_industry, progress_callback
        )
    finally:
        workbook.close()


def _read_loaded_tax_invoice_workbook(
    workbook,
    source: Path,
    company_tax_id: str = "",
    company_industry: str = "",
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> List[Dict[str, Any]]:

    detail_sheet = _find_sheet(
        workbook, DETAIL_SHEET_ALIASES, ("开票日期", "货物或应税劳务名称")
    )
    base_sheet = _find_sheet(
        workbook, BASE_SHEET_ALIASES, ("开票日期", "价税合计"),
        exclude_sheet=detail_sheet,
    )
    if base_sheet is None and detail_sheet is None:
        raise InvoiceExcelImportError(
            "未找到“发票基础信息”或“信息汇总表”，请选择税务系统的全量发票查询导出文件"
        )

    details: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(
        lambda: {
            "descriptions": [],
            "amount": 0.0,
            "tax": 0.0,
            "total": 0.0,
            "errors": [],
            "dates": set(),
            "seller_tax_ids": set(),
            "buyer_tax_ids": set(),
            "seller_names": set(),
            "buyer_names": set(),
        }
    )
    if detail_sheet is not None:
        for _row_number, row, headers in _rows(
            detail_sheet, progress_callback, "正在读取发票明细"
        ):
            key = _invoice_key(row, headers, _row_number)
            if key is None:
                continue
            item = details[key]
            description = _text(_value(row, headers, "货物或应税劳务名称", "项目名称"))
            if description and description not in item["descriptions"]:
                item["descriptions"].append(description)
            row_values = []
            for field, bucket in (
                ("金额", "amount"), ("税额", "tax"), ("价税合计", "total")
            ):
                raw_value = _value(row, headers, field)
                parsed_value, parse_error = _parse_money(raw_value)
                if parse_error:
                    item["errors"].append(
                        f"发票明细第{_row_number}行{field}{parse_error}"
                    )
                    parsed_value = 0.0
                row_values.append(parsed_value)
                item[bucket] += parsed_value
            if (
                any(value > 0 for value in row_values)
                and any(value < 0 for value in row_values)
            ):
                item["errors"].append(
                    f"发票明细第{_row_number}行金额、税额与价税合计正负号混合"
                )
            if all(
                _text(_value(row, headers, field))
                for field in ("金额", "税额", "价税合计")
            ) and abs(row_values[0] + row_values[1] - row_values[2]) >= 0.01:
                item["errors"].append(
                    f"发票明细第{_row_number}行金额＋税额不等于价税合计"
                )
            detail_date = _date_text(_value(row, headers, "开票日期"))
            if detail_date:
                item["dates"].add(detail_date)
            seller_id = _normalized_tax_id(
                _value(row, headers, "销方识别号", "销售方识别号")
            )
            buyer_id = _normalized_tax_id(
                _value(row, headers, "购方识别号", "购买方识别号")
            )
            if seller_id:
                item["seller_tax_ids"].add(seller_id)
            if buyer_id:
                item["buyer_tax_ids"].add(buyer_id)
            seller_name = _text(
                _value(row, headers, "销方名称", "销售方名称")
            )
            buyer_name = _text(
                _value(row, headers, "购方名称", "购买方名称")
            )
            if seller_name:
                item["seller_names"].add(seller_name)
            if buyer_name:
                item["buyer_names"].add(buyer_name)

    using_detail_as_base = base_sheet is None
    base_rows = (
        list(_rows(base_sheet, progress_callback, "正在读取发票基础信息"))
        if base_sheet is not None
        else []
    )
    if not base_rows and detail_sheet is not None:
        using_detail_as_base = True
        seen_detail: set[Tuple[str, str]] = set()
        for row_number, row, headers in _rows(
            detail_sheet, progress_callback, "正在整理发票基础信息"
        ):
            key = _invoice_key(row, headers, row_number)
            if key is None or key in seen_detail:
                continue
            seen_detail.add(key)
            base_rows.append((row_number, row, headers))

    normalized_company_id = _normalized_tax_id(company_tax_id)
    drafts: List[Dict[str, Any]] = []
    seen_keys: Dict[Tuple[str, str], int] = {}
    total_base_rows = max(len(base_rows), 1)
    for base_index, (row_number, row, headers) in enumerate(base_rows, start=1):
        if progress_callback and (base_index == 1 or base_index % 25 == 0 or base_index == total_base_rows):
            progress_callback(base_index, total_base_rows, "正在整理发票记录")
        key = _invoice_key(row, headers, row_number)
        if key is None:
            continue
        first_row = seen_keys.get(key)
        is_duplicate_source = first_row is not None
        if not is_duplicate_source:
            seen_keys[key] = row_number
        detail = details.get(key, {})
        digital_no = _text(_value(row, headers, "数电发票号码", "全电发票号码"))
        invoice_code = _text(_value(row, headers, "发票代码"))
        invoice_no = digital_no or _text(_value(row, headers, "发票号码"))
        seller_tax_id = _normalized_tax_id(_value(row, headers, "销方识别号", "销售方识别号"))
        buyer_tax_id = _normalized_tax_id(_value(row, headers, "购方识别号", "购买方识别号"))
        seller = _text(_value(row, headers, "销方名称", "销售方名称"))
        buyer = _text(_value(row, headers, "购方名称", "购买方名称"))
        original_invoice_no = _text(_value(
            row, headers, "原蓝字发票号码", "对应蓝字发票号码", "原发票号码"
        ))
        descriptions = list(detail.get("descriptions", []))
        direct_description = _text(_value(row, headers, "货物或应税劳务名称", "项目名称"))
        if direct_description and direct_description not in descriptions:
            descriptions.append(direct_description)
        description = "；".join(descriptions) or f"{seller or '销售方'}开具的发票"

        base_amount, base_amount_error = _parse_money(
            _value(row, headers, "金额")
        )
        base_tax, base_tax_error = _parse_money(
            _value(row, headers, "税额")
        )
        total_raw_text = _text(_value(row, headers, "价税合计")).replace("￥", "").replace("¥", "").strip()
        base_total, base_total_error = _parse_money(
            _value(row, headers, "价税合计")
        )
        base_errors = [
            f"基础信息{field}{error}"
            for field, error in (
                ("金额", base_amount_error),
                ("税额", base_tax_error),
                ("价税合计", base_total_error),
            )
            if error
        ]
        base_amount = base_amount if base_amount is not None else 0.0
        base_tax = base_tax if base_tax is not None else 0.0
        base_total = base_total if base_total is not None else 0.0
        net_amount = (
            _money(detail.get("amount"))
            if using_detail_as_base and detail else base_amount
        )
        tax_amount = (
            _money(detail.get("tax"))
            if using_detail_as_base and detail else base_tax
        )
        total_amount = (
            _money(detail.get("total"))
            if using_detail_as_base and detail else base_total
        )
        if not total_raw_text and total_amount == 0 and (net_amount or tax_amount):
            total_amount = round(net_amount + tax_amount, 2)
        net_amount = round(net_amount, 2)
        tax_amount = round(tax_amount, 2)
        total_amount = round(total_amount, 2)

        positive_text = _text(_value(row, headers, "是否正数发票"))
        is_red = total_amount < 0 or positive_text in {"否", "N", "No", "0", "红字"}
        raw_signs = [net_amount, tax_amount, total_amount]
        mixed_signs = any(value > 0 for value in raw_signs) and any(
            value < 0 for value in raw_signs
        )
        invoice_status = _text(_value(row, headers, "发票状态")) or "正常"
        risk_level = _text(_value(row, headers, "发票风险等级"))
        warnings = []
        non_postable = _is_non_postable_status(invoice_status)
        for error in base_errors:
            warnings.append(error + "，已阻止入账")
            non_postable = True
        for error in detail.get("errors") or []:
            warnings.append(error + "，已阻止入账")
            non_postable = True
        if not using_detail_as_base and detail:
            for label, expected_value, detail_value in (
                ("金额", base_amount, _money(detail.get("amount"))),
                ("税额", base_tax, _money(detail.get("tax"))),
                ("价税合计", base_total, _money(detail.get("total"))),
            ):
                if abs(expected_value - detail_value) >= 0.01:
                    warnings.append(
                        f"发票明细汇总{label}{detail_value:.2f}与基础信息"
                        f"{expected_value:.2f}不一致，已阻止入账"
                    )
                    non_postable = True
        detail_dates = detail.get("dates") or set()
        if len(detail_dates) > 1 or (
            detail_dates
            and _date_text(_value(row, headers, "开票日期"))
            and _date_text(_value(row, headers, "开票日期")) not in detail_dates
        ):
            warnings.append("同一发票的明细行开票日期冲突，已阻止入账")
            non_postable = True
        for label, detail_ids, base_id in (
            ("销方识别号", detail.get("seller_tax_ids") or set(), seller_tax_id),
            ("购方识别号", detail.get("buyer_tax_ids") or set(), buyer_tax_id),
        ):
            if len(detail_ids) > 1 or (
                detail_ids and base_id and detail_ids != {base_id}
            ):
                warnings.append(f"同一发票的明细行{label}与基础信息冲突，已阻止入账")
                non_postable = True
        for label, detail_names, base_name in (
            ("销方名称", detail.get("seller_names") or set(), seller),
            ("购方名称", detail.get("buyer_names") or set(), buyer),
        ):
            if len(detail_names) > 1 or (
                detail_names and base_name and detail_names != {base_name}
            ):
                warnings.append(f"同一发票的明细行{label}与基础信息冲突，已阻止入账")
                non_postable = True
        if (
            all(
                _text(_value(row, headers, field))
                for field in ("金额", "税额", "价税合计")
            )
            and abs(base_amount + base_tax - base_total) >= 0.01
        ):
            warnings.append("基础信息金额＋税额不等于价税合计，已阻止入账")
            non_postable = True
        if not invoice_no:
            warnings.append("缺少发票号码，已按来源行逐条保留，请人工核对分组")
        if total_amount == 0:
            non_postable = True
            warnings.append("价税合计为0或无法确认，不可入账")
        if non_postable:
            warnings.append(f"发票状态为“{invoice_status}”，不可入账")
        if is_red:
            warnings.append("检测到红字/负数发票，已按绝对金额进入复核，入账前请核对借贷方向")
        if mixed_signs:
            warnings.append("原始金额、税额与价税合计正负号混合，已阻止入账")
        if risk_level and risk_level not in {"正常", "低风险", "无风险"}:
            warnings.append(f"发票风险等级为“{risk_level}”，请人工核验")
        if is_duplicate_source:
            warnings.append(
                f"税务导出中发票号码重复（首次出现在第 {first_row} 行），"
                "已作为重复票据保留，不会再次入账"
            )

        invoice_type = "进项"
        direction = "借方"
        if normalized_company_id and normalized_company_id == seller_tax_id:
            invoice_type = "销项"
            direction = "贷方"
        elif normalized_company_id and normalized_company_id == buyer_tax_id:
            invoice_type = "进项"
        elif normalized_company_id:
            warnings.append("购销双方税号均与当前企业税号不一致，请核对发票方向")

        drafts.append({
            "file_name": f"{source.name} · {invoice_no or row_number}",
            "filepath": str(source),
            "source_type": "tax_excel",
            "source_row": row_number,
            "status": "重复票据" if is_duplicate_source else (
                "不可入账" if (non_postable or mixed_signs) else "待处理"
            ),
            "non_postable": non_postable or is_duplicate_source or mixed_signs,
            "duplicate_invoice": is_duplicate_source,
            "duplicate_of_row": first_row or 0,
            "amount": abs(total_amount),
            "net_amount": abs(net_amount),
            "tax_amount": abs(tax_amount),
            "signed_total_amount": total_amount,
            "signed_net_amount": net_amount,
            "signed_tax_amount": tax_amount,
            "description": description,
            "item_descriptions": descriptions,
            "tax_categories": _tax_categories(descriptions),
            "company_industry": company_industry,
            "invoice_date": _date_text(_value(row, headers, "开票日期")),
            "invoice_code": invoice_code,
            "invoice_no": invoice_no,
            "original_invoice_no": original_invoice_no,
            "seller": seller,
            "seller_tax_id": seller_tax_id,
            "buyer": buyer,
            "buyer_tax_id": buyer_tax_id,
            "invoice_type": invoice_type,
            "document_type": "红字发票" if is_red else "正常发票",
            "invoice_form": _text(_value(row, headers, "发票票种")) or "普通发票",
            "invoice_status": invoice_status,
            "risk_level": risk_level,
            "direction": direction,
            "matched_subject": "",
            "match_score": 0.0,
            "match_type": "",
            "confidence": 1.0,
            "needs_review": bool(warnings),
            "warnings": warnings,
        })

    if not drafts:
        raise InvoiceExcelImportError("Excel中没有找到带发票号码的有效数据行")
    return drafts
