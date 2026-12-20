#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run an isolated, real-business acceptance pass for release evidence.

The account set is always created below a new child directory.  No file in an
existing production account set is opened or changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import platform
import shutil
import sys
import time
import traceback
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from openpyxl import load_workbook

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import logger as L  # noqa: E402
import model_runner as MR  # noqa: E402
from cloud_updates import (  # noqa: E402
    CloudUpdateStore,
    create_candidate,
    extract_update_source,
)
from event_entry import EventEntryController  # noqa: E402
from finance_exporter import export_finance_workbook  # noqa: E402
from finance_store import FinanceDataStore  # noqa: E402
from invoice_excel_import import read_tax_invoice_workbook  # noqa: E402
from ledger_bridge import LedgerBridge  # noqa: E402
from modules.batch_import_module import (  # noqa: E402
    BatchImportModule,
    _parse_excel_in_subprocess,
    apply_bulk_review_updates,
    review_snapshot,
)
from modules.vocabulary_module import load_vocab  # noqa: E402


def _find_latest_export(filename_pattern: str) -> Path:
    """Locate a real export under the current user's WeChat files."""
    root = Path.home() / "Documents" / "xwechat_files"
    if root.exists():
        matches = sorted(
            root.rglob(filename_pattern),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]
    return Path.home() / "Documents" / filename_pattern.replace("*", "")


DEFAULT_ORDER_XLSX = _find_latest_export("ExportOrderList*.xlsx")
DEFAULT_TAX_XLS = _find_latest_export("全量发票查询导出结果*.xls")
DEFAULT_TAX_XLSX = _find_latest_export("全量发票查询导出结果*.xlsx")


def _mask_tax_id(value: str) -> str:
    text = str(value or "")
    return text[:8] + "******" + text[-4:] if len(text) >= 14 else text


def _discover_company(tax_xls: Path) -> dict:
    """Infer the acceptance company from the real invoices' buyer columns."""
    rows = read_tax_invoice_workbook(tax_xls)
    pairs = Counter(
        (str(row.get("buyer") or "").strip(),
         str(row.get("buyer_tax_id") or "").strip())
        for row in rows
        if row.get("buyer_tax_id") and not row.get("non_postable")
    )
    if not pairs:
        raise RuntimeError("真实发票中未找到购买方名称和税号，请指定验收企业资料")
    (name, tax_id), _count = pairs.most_common(1)[0]
    return {
        "name": name,
        "credit_code": tax_id,
        "taxpayer_type": "小规模纳税人",
        "industry": "商贸业",
        "legal_representative": "验收经营者",
        "finance_contact": "验收经营者",
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_fact(path: Path) -> dict:
    return {
        "name": path.name,
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _assert(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _formula_errors(path: Path) -> list[str]:
    workbook = load_workbook(path, data_only=False, read_only=True)
    errors: list[str] = []
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if isinstance(value, str) and any(
                        marker in value
                        for marker in ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!")
                    ):
                        errors.append(f"{sheet.title}!{cell.coordinate}:{value}")
    finally:
        workbook.close()
    return errors


def _parse_in_subprocess(
    path: Path, company_tax_id: str, company_industry: str, company_name: str
) -> list[dict]:
    """Exercise the exact spawn-safe parser used by the Windows GUI."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_parse_excel_in_subprocess,
        args=(
            sender,
            str(path),
            company_tax_id,
            company_industry,
            company_name,
        ),
        name="real-acceptance-excel-parser",
    )
    process.start()
    sender.close()
    deadline = time.monotonic() + 180
    try:
        while time.monotonic() < deadline:
            if receiver.poll(0.2):
                event = receiver.recv()
                if event[0] == "result":
                    return event[1]
                if event[0] == "error":
                    raise RuntimeError(event[1])
            elif not process.is_alive():
                break
        raise RuntimeError(
            f"Excel解析子进程未返回结果，退出码 {process.exitcode}"
        )
    finally:
        receiver.close()
        process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=3)


def _headless_batch_module(
    store: FinanceDataStore,
    matcher: MR.SemanticMatcher,
) -> BatchImportModule:
    module = object.__new__(BatchImportModule)
    module.store = store
    module.semantic_matcher = matcher
    module._subject_match_cache = {}
    vocab = load_vocab(
        REPO / "vocab_library_small_enterprise.json",
        REPO / "account_catalog_small_enterprise.json",
    )
    catalog_subjects = [
        f"{row.get('code', '')} {row.get('name', '')}".strip()
        for row in store.all_accounts()
    ]
    module.subject_options = list(dict.fromkeys(
        catalog_subjects + [row["subject"] for row in vocab if row.get("subject")]
    ))
    return module


def _event_case(ctl: EventEntryController, code: str, updates: dict) -> dict:
    params = ctl.defaults(code)
    params.update(updates)
    errors = ctl.validate(code, params)
    _assert(not errors, f"{code} 校验失败：{errors}")
    result = ctl.submit(
        code,
        params,
        occurred_at=str(params.get("date") or "2026-07-31"),
        memo=str(params.get("note") or code),
        source="REAL_ACCEPTANCE",
        preview_first=False,
    )
    return {
        "code": code,
        "name": result["type"],
        "event_id": result["event_id"],
        "voucher_no": result["voucher_no"],
        "period": result["period"],
    }


class AcceptanceRun:
    def __init__(self, run_root: Path):
        self.run_root = run_root
        self.data_dir = run_root / "data" / "small_enterprise"
        self.output_dir = run_root / "output"
        self.output_dir.mkdir(parents=True, exist_ok=False)
        self.stages: list[dict] = []

    def stage(self, name: str, fn: Callable[[], dict]) -> dict:
        started = time.perf_counter()
        try:
            detail = fn()
            elapsed = round(time.perf_counter() - started, 3)
            self.stages.append({
                "name": name, "ok": True, "seconds": elapsed, "detail": detail
            })
            print(f"[PASS] {name} ({elapsed:.2f}s)")
            return detail
        except Exception as exc:
            elapsed = round(time.perf_counter() - started, 3)
            self.stages.append({
                "name": name,
                "ok": False,
                "seconds": elapsed,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            })
            print(f"[FAIL] {name}: {exc}")
            raise


def run_acceptance(
    root: Path,
    order_xlsx: Path,
    tax_xls: Path,
    tax_xlsx: Path,
    version: str,
    company: dict | None = None,
) -> dict:
    run_id = f"real-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_root = root.resolve() / run_id
    run_root.mkdir(parents=True, exist_ok=False)
    run = AcceptanceRun(run_root)
    company = dict(company or _discover_company(tax_xls))
    store: FinanceDataStore | None = None
    bridge: LedgerBridge | None = None
    final_state: dict[str, Any] = {}

    try:
        store = FinanceDataStore(
            run.data_dir,
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        L.configure(run.data_dir / "operation_log.json", operator="真实验收测试员")

        def build_account() -> dict:
            settings = store.get_settings()
            settings["company"].update(company)
            settings["accounting"].update({
                "account_template": "完整66科目",
                "opening_date": "2025-12-01",
                "auto_backup": True,
                "default_cash_subject": "1002 银行存款",
                "default_payable_subject": "2202 应付账款",
            })
            settings["tax"].update({
                "vat_filing_frequency": "按季",
                "cit_filing_frequency": "按季",
                "stamp_duty_filing_frequency": "按季",
                "vat_rate": 0.01,
                "surcharge_rate": 0.06,
                "cit_rate": 0.05,
                "small_low_profit": True,
                "average_employees": 1,
                "average_assets": 500000,
                "restricted_industry": False,
            })
            store.save_settings(settings)
            opening = [
                {"period": "2025-12", "subject": "1002 银行存款",
                 "debit_balance": 300000},
                {"period": "2025-12", "subject": "1405 库存商品",
                 "debit_balance": 200000},
                {"period": "2025-12", "subject": "3001 实收资本",
                 "credit_balance": 500000},
            ]
            for row in opening:
                store.upsert_opening_balance(row)
            totals = store.opening_balance_totals("2025-12")
            _assert(abs(totals["difference"]) < 0.01, "真实账套期初余额不平")
            check = store.integrity_check()
            _assert(check["ok"] and check["journal_mode"] == "wal", "账套初始化不完整")
            return {
                "company": "真实茶叶商贸企业（资料已脱敏）",
                "credit_code": _mask_tax_id(company["credit_code"]),
                "opening_date": "2025-12-01",
                "account_count": len(store.all_accounts()),
                "enabled_accounts": len(store.enabled_accounts()),
                "opening_totals": totals,
                **check,
            }

        account_detail = run.stage("企业建账、期初与完整性", build_account)
        bridge = LedgerBridge(store)

        business: dict[str, Any] = {}

        def import_real_orders_and_invoices() -> dict:
            nonlocal bridge
            _assert(order_xlsx.is_file(), f"平台订单文件不存在：{order_xlsx}")
            _assert(tax_xls.is_file(), f"税务XLS文件不存在：{tax_xls}")
            _assert(tax_xlsx.is_file(), f"税务XLSX文件不存在：{tax_xlsx}")

            started = time.perf_counter()
            orders = _parse_in_subprocess(
                order_xlsx, company["credit_code"], company["industry"], company["name"]
            )
            order_parse_seconds = round(time.perf_counter() - started, 3)
            _assert(len(orders) == 1592, f"平台订单行数异常：{len(orders)}")
            postable_orders = [row for row in orders if not row.get("non_postable")]
            _assert(len(postable_orders) == 1271, "平台订单可入账数量异常")
            _assert(len(orders) - len(postable_orders) == 321, "平台关闭订单拦截数量异常")
            _assert(
                all(row.get("invoice_type") == "销项" for row in postable_orders),
                "平台销售订单方向异常",
            )

            matcher = MR.SemanticMatcher(
                None,
                REPO / "vocab_library_small_enterprise.json",
                REPO / "semantic_categories_small_enterprise.json",
                REPO / "account_catalog_small_enterprise.json",
            )
            batch = _headless_batch_module(store, matcher)
            for item in postable_orders:
                item.setdefault("counter_subject", "1012 其他货币资金-平台待结算款")
                batch._apply_automatic_match(item)
            _assert(
                all(row.get("match_type") == "platform_order_default" for row in postable_orders),
                "平台订单未生成统一推荐",
            )
            _assert(
                all(row.get("rule_basis") and row.get("recommendation_reason")
                    for row in postable_orders),
                "平台订单缺少规则依据或推荐理由",
            )
            order_errors = batch._posting_errors(postable_orders)
            _assert(not order_errors, f"平台订单入账前检查失败：{order_errors[:2]}")
            started = time.perf_counter()
            order_entries = [batch._build_posting_entry(item) for item in postable_orders]
            posted_orders = store.post_invoice_vouchers(order_entries)
            order_post_seconds = round(time.perf_counter() - started, 3)
            _assert(len(posted_orders) == 1271, "平台订单没有全部入账")

            started = time.perf_counter()
            tax_rows_xls = _parse_in_subprocess(
                tax_xls, company["credit_code"], company["industry"], company["name"]
            )
            xls_parse_seconds = round(time.perf_counter() - started, 3)
            started = time.perf_counter()
            tax_rows_xlsx = _parse_in_subprocess(
                tax_xlsx, company["credit_code"], company["industry"], company["name"]
            )
            xlsx_parse_seconds = round(time.perf_counter() - started, 3)
            # The workbook contains a 5,827-row authoritative invoice base
            # sheet plus a 6,783-row line-item sheet. Reading the base sheet is
            # the correct behavior and avoids counting multi-line invoices
            # multiple times.
            _assert(len(tax_rows_xls) == 5827, f"税务XLS发票数异常：{len(tax_rows_xls)}")
            _assert(
                len(tax_rows_xlsx) == 1613,
                f"税务XLSX发票数异常：{len(tax_rows_xlsx)}",
            )
            _assert(
                all(row.get("invoice_type") == "进项" for row in tax_rows_xls),
                "当前企业作为购方的真实发票被错误识别为销项",
            )
            duplicate_xls = sum(bool(row.get("duplicate_invoice")) for row in tax_rows_xls)
            unique_xls = len(tax_rows_xls) - duplicate_xls
            _assert(
                unique_xls == 5827 and duplicate_xls == 0,
                f"税务XLS去重计数异常：unique={unique_xls}, duplicate={duplicate_xls}",
            )
            _assert(
                sum(bool(row.get("non_postable")) for row in tax_rows_xls) == 0,
                "税务XLS基础表存在不可入账记录",
            )
            _assert(
                sum(bool(row.get("non_postable")) for row in tax_rows_xlsx) == 7,
                "税务XLSX不可入账发票拦截数量异常",
            )

            candidates = [row for row in tax_rows_xls if not row.get("non_postable")]
            stride = (len(candidates) - 1) / 199
            selected = [candidates[round(i * stride)] for i in range(200)]
            for item in selected:
                item["counter_subject"] = "2202 应付账款"
                item["_audit_snapshot"] = review_snapshot(item)
                batch._apply_automatic_match(item, allow_ai=False)
                _assert(
                    item.get("rule_basis") and item.get("recommendation_reason"),
                    "发票推荐缺少规则依据或推荐理由",
                )
            match_mix = Counter(str(row.get("match_type") or "") for row in selected)
            before_by_id = {
                id(item): dict(item["_audit_snapshot"]) for item in selected
            }
            batch._persist_review_drafts(selected)
            changed = apply_bulk_review_updates(
                selected, {"matched_subject": "1405 库存商品"}
            )
            audited = batch._audit_bulk_review_changes(
                changed, "真实验收批量改科目", before_by_id
            )
            _assert(len(audited) == 200, "批量修改没有逐票写入审计日志")
            batch._persist_review_drafts(audited)
            review_errors = batch._posting_errors(selected)
            _assert(not review_errors, f"复核后票据仍不能入账：{review_errors[:2]}")
            started = time.perf_counter()
            tax_entries = [batch._build_posting_entry(item) for item in selected]
            posted_tax = store.post_invoice_vouchers(tax_entries)
            tax_post_seconds = round(time.perf_counter() - started, 3)
            _assert(len(posted_tax) == 200, "复核后的真实采购发票没有全部入账")
            draft_ids = [item["_draft_id"] for item in selected if item.get("_draft_id")]
            store.delete_drafts(draft_ids)

            _assert(len(store.list_invoices()) == 1471, "真实票据入账后登记数量不符")
            _assert(not bridge.ledger.invariants(), "真实票据入账后事件账本存在违例")
            return {
                "platform": {
                    "rows": len(orders),
                    "postable": len(postable_orders),
                    "blocked_closed_orders": 321,
                    "posted_vouchers": len(posted_orders),
                    "gross_amount": round(sum(row["amount"] for row in postable_orders), 2),
                    "parse_seconds": order_parse_seconds,
                    "post_seconds": order_post_seconds,
                },
                "tax_invoices": {
                    "xls_rows": len(tax_rows_xls),
                    "xls_unique_rows": unique_xls,
                    "xls_duplicate_rows_visible": duplicate_xls,
                    "xlsx_rows": len(tax_rows_xlsx),
                    "xlsx_blocked": 7,
                    "direction_verified_as_purchase": True,
                    "xls_parse_seconds": xls_parse_seconds,
                    "xlsx_parse_seconds": xlsx_parse_seconds,
                    "auto_match_types": dict(match_mix),
                    "bulk_reviewed": 200,
                    "bulk_reviewed_subject": "1405 库存商品",
                    "bulk_audit_fields": sorted({
                        field
                        for row in audited
                        for field in ("会计科目",)
                        if row.get("_audit_snapshot")
                    }),
                    "posted_vouchers": len(posted_tax),
                    "post_seconds": tax_post_seconds,
                },
                "invoices_registered": len(store.list_invoices()),
            }

        business.update(run.stage(
            "真实平台订单与税务Excel批量导入", import_real_orders_and_invoices
        ))

        def post_business_events() -> dict:
            nonlocal bridge
            ctl = EventEntryController(bridge.ledger)
            cases = [
                ("SALE_INVOICED", {
                    "date": "2026-07-18", "note": "线下茶叶销售开票",
                    "amount": "5000.00", "tax_rate": "0.01",
                    "buyer": "个人消费者", "invoice_no": "YS-20260718",
                }),
                ("SALE_RETURN", {
                    "date": "2026-07-22", "note": "茶叶礼盒退货退款",
                    "amount": "400.00", "tax_rate": "0.01",
                    "original_doc": "YS-20260718",
                }),
                ("PLATFORM_SETTLEMENT", {
                    "date": "2026-07-24", "note": "抖音七月结算单净额拆分",
                    "gross": "6000.00", "commission": "300.00", "fee": "100.00",
                    "deposit": "0.00", "refund": "200.00", "tax": "60.00",
                    "platform": "抖音",
                }),
                ("PLATFORM_FEE", {
                    "date": "2026-07-25", "note": "抖音平台佣金",
                    "amount": "5000.00", "platform": "抖音",
                }),
                ("PLATFORM_FEE", {
                    "date": "2026-07-26", "note": "千川投流广告费",
                    "amount": "12000.00", "platform": "千川",
                }),
                ("BANK_TRANSFER", {
                    "date": "2026-07-31", "note": "平台待结算款提现到银行",
                    "amount": "300000.00",
                    "amount_from": "1012 其他货币资金-平台待结算款",
                    "amount_to": "1002 银行存款",
                }),
                ("PURCHASE_PAYMENT", {
                    "date": "2026-07-31", "note": "支付八马茶业货款",
                    "amount": "500000.00", "writeoff_no": "HT-202607",
                }),
                ("EXPENSE", {
                    "date": "2026-07-28", "note": "验收办公用品费",
                    "amount": "800.00", "department": "管理部门",
                    "invoice_no": "FY-20260728",
                }),
                ("TRAVEL", {
                    "date": "2026-07-29", "note": "衡阳到长沙采购差旅",
                    "amount": "1200.00", "trip": "衡阳-长沙",
                }),
                ("GOVERNMENT_GRANT", {
                    "date": "2026-07-30", "note": "稳岗补贴到账",
                    "amount": "3000.00", "project": "稳岗补贴",
                    "doc_no": "GS-2026", "deferred": False,
                }),
            ]
            results = [_event_case(ctl, code, updates) for code, updates in cases]
            bridge.publish_ledger_change()
            store.import_bank_transactions([{
                "date": "2026-07-31", "direction": "收入", "amount": 300000.0,
                "summary": "平台待结算款提现", "counterparty": "抖音支付",
            }])
            reconciliation = store.auto_reconcile_bank_transactions("2026-07")
            _assert(
                reconciliation.get("matched") == 1
                and reconciliation.get("unmatched") == 0,
                f"平台提现银行对账未匹配：{reconciliation}",
            )
            return {
                "events": results,
                "event_count": len(results),
                "codes": [row["code"] for row in results],
                "bank_reconciliation": reconciliation,
                "zero_platform_components_accepted": True,
                "account_dropdown_labels_accepted": True,
                "government_grant_has_result": True,
            }

        business["event_center"] = run.stage("事件中心真实经营业务", post_business_events)

        def edit_history() -> dict:
            nonlocal bridge
            rows = store.list_vouchers()
            target = next(
                row for row in rows
                if "验收办公用品费" in str(row.get("description", ""))
                and row.get("debit", 0) > 0
            )
            voucher_no = str(target["voucher_no"])
            group = [row for row in rows if row["voucher_no"] == voucher_no]
            event_before = bridge.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0]
            original_event = dict(bridge.ledger.db.execute(
                "SELECT event_id, hash, payload_json FROM events WHERE type='EXPENSE' "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone())
            replacement = []
            for row in group:
                line = {
                    "科目": row["subject"],
                    "摘要": row.get("description", ""),
                    "source": row.get("source", ""),
                }
                if row.get("debit", 0) > 0:
                    line["借方"] = round(float(row["debit"]) + 50, 2)
                else:
                    line["贷方"] = round(float(row["credit"]) + 50, 2)
                replacement.append(line)
            store.replace_voucher_group(
                voucher_no, replacement, str(target.get("date"))
            )
            bridge.sync_from_store()
            event_after = bridge.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0]
            original_after = dict(bridge.ledger.db.execute(
                "SELECT event_id, hash, payload_json FROM events WHERE event_id=?",
                (original_event["event_id"],),
            ).fetchone())
            last = dict(bridge.ledger.db.execute(
                "SELECT type, payload_json FROM events ORDER BY rowid DESC LIMIT 1"
            ).fetchone())
            _assert(event_after == event_before + 1, "旧界面修改没有追加会计事件")
            _assert(last["type"] == "ADJUSTMENT", "旧界面修改未形成调整事件")
            _assert(original_after == original_event, "旧事件被修改")
            _assert(not bridge.ledger.invariants(), "调整事件后存在账本违例")
            return {
                "voucher_no": voucher_no,
                "event_before": event_before,
                "event_after": event_after,
                "adjustment_event": "ADJUSTMENT",
                "original_event_unchanged": True,
                "increment": 50.0,
            }

        business["history"] = run.stage("旧界面修改与不可变追溯", edit_history)

        def cloud_updates_acceptance() -> dict:
            vocab_copy = run_root / "vocab_acceptance.json"
            shutil.copy2(REPO / "vocab_library_small_enterprise.json", vocab_copy)
            semantic_copy = run_root / "semantic_categories_small_enterprise.json"
            shutil.copy2(
                REPO / "semantic_categories_small_enterprise.json",
                semantic_copy,
            )
            source_file = run_root / "政策原文上传样例.txt"
            source_file.write_text(
                "财政部 税务总局公告2023年第19号 《关于增值税小规模纳税人减免增值税政策的公告》\n"
                "本文件用于本地验收：验证正文提取、SHA-256、候选确认、应用与回滚。\n",
                encoding="utf-8",
            )
            extracted = extract_update_source(source_file)
            _assert(extracted["sha256"] == _sha256(source_file), "上传文件摘要不符")
            _assert(len(extracted["text"]) > 20, "上传文件正文提取不足")
            updates = CloudUpdateStore(
                bridge.ledger,
                vocab_path=vocab_copy,
                semantic_categories_path=semantic_copy,
                finance_store=store,
            )
            policy = create_candidate(
                updates, "policy",
                source_text=extracted["text"],
                cloud_output={"pack": {
                    "pack_id": "pack-acceptance-2026-12",
                    "version": "2026.12",
                    "issued_at": "2026-07-01",
                    "effective_from": "2026-07-01",
                    "basis": [{
                        "doc_no": "财政部 税务总局公告2023年第19号",
                        "title": "关于增值税小规模纳税人减免增值税政策的公告",
                        "date": "2023-08-01",
                        "url": "https://www.chinatax.gov.cn/chinatax/n810341/n810825/",
                    }],
                    "rules": [{
                        "rule_id": "surtax-levy",
                        "kind": "TAX_RATE",
                        "body": {"rate": "5/100", "note": "本地验收候选"},
                        "effective_from": "2026-07-01",
                    }],
                }},
                model="local-acceptance-fixture",
            )
            old_surcharge = float(store.get_settings()["tax"].get("surcharge_rate"))
            updates.confirm(policy["id"], actor="真实验收测试员")
            applied_surcharge = float(store.get_settings()["tax"].get("surcharge_rate"))
            updates.rollback(policy["id"], actor="真实验收测试员")
            restored_surcharge = float(store.get_settings()["tax"].get("surcharge_rate"))

            law = create_candidate(
                updates, "law",
                cloud_output={
                    "title": "本地验收法规样例",
                    "summary": "验证法规候选确认、投影与回滚",
                    "changes": [{
                        "operation": "upsert",
                        "reference_id": "law-acceptance-2026",
                        "doc_no": "验收法规样例2026-01",
                        "title": "小企业会计资料留存验收样例",
                        "authority": "验收样例",
                        "category": "law",
                        "issued_at": "2026-07-01",
                        "effective_from": "2026-07-15",
                        "expires": "",
                        "url": "https://www.gov.cn/zhengce/index.htm",
                        "summary": "仅用于验收本地更新链路",
                    }],
                    "evidence": [{
                        "doc_no": "验收法规样例2026-01",
                        "title": "小企业会计资料留存验收样例",
                        "date": "2026-07-01",
                        "source_url": "https://www.gov.cn/zhengce/index.htm",
                    }],
                },
                model="local-acceptance-fixture",
            )
            updates.confirm(law["id"], actor="真实验收测试员")
            law_applied = updates.ledger.db.execute(
                "SELECT COUNT(*) FROM legal_references WHERE reference_id=?",
                ("law-acceptance-2026",),
            ).fetchone()[0]
            updates.rollback(law["id"], actor="真实验收测试员")
            law_after = updates.ledger.db.execute(
                "SELECT COUNT(*) FROM legal_references WHERE reference_id=?",
                ("law-acceptance-2026",),
            ).fetchone()[0]

            vocab = create_candidate(
                updates, "vocabulary",
                source_text=extracted["text"],
                cloud_output={
                    "title": "茶叶商贸词条验收",
                    "summary": "补充验收口语词并在回滚后恢复",
                    "changes": [{
                        "record_id": 1,
                        "operation": "append",
                        "layer2_add": ["真实验收茶单费用"],
                        "layer3_add": ["买茶单走验收"],
                        "layer2_remove": [],
                        "layer3_remove": [],
                        "reason": "验证词库热更新与回滚",
                    }],
                    "evidence": [{
                        "doc_no": "验收词条样例2026-01",
                        "title": "茶叶商贸语义验收",
                        "date": "2026-07-01",
                        "source_url": "https://www.mof.gov.cn/zhengwuxinxi/",
                    }],
                },
                model="local-acceptance-fixture",
            )
            updates.confirm(vocab["id"], actor="真实验收测试员")
            vocab_doc = json.loads(vocab_copy.read_text(encoding="utf-8"))
            vocab_rows = vocab_doc.get("科目", vocab_doc) if isinstance(vocab_doc, dict) else vocab_doc
            record = next(row for row in vocab_rows if str(row.get("id")) == "1")
            term_applied = (
                "真实验收茶单费用" in record.get("layer2", [])
                and "买茶单走验收" in record.get("layer3", [])
            )
            matcher = MR.SemanticMatcher(
                None,
                vocab_copy,
                semantic_copy,
                REPO / "account_catalog_small_enterprise.json",
            )
            reloaded = matcher.reload()
            updates.rollback(vocab["id"], actor="真实验收测试员")
            vocab_doc = json.loads(vocab_copy.read_text(encoding="utf-8"))
            vocab_rows = vocab_doc.get("科目", vocab_doc) if isinstance(vocab_doc, dict) else vocab_doc
            record = next(row for row in vocab_rows if str(row.get("id")) == "1")
            term_rolled_back = "真实验收茶单费用" not in record.get("layer2", [])

            candidates = updates.list(state=None)
            chain_errors = updates.verify_chain()
            _assert(abs(applied_surcharge - 0.05) < 1e-9, "政策候选未更新本机税率")
            _assert(abs(restored_surcharge - old_surcharge) < 1e-9, "政策回滚未恢复税率")
            _assert(law_applied == 1 and law_after == 0, "法规确认回滚异常")
            _assert(term_applied and term_rolled_back, "词条确认回滚异常")
            _assert(
                len(candidates) == 3
                and all(row["state"] == "ROLLED_BACK" for row in candidates),
                "候选状态链不完整",
            )
            _assert(not chain_errors, f"云端更新审计链错误：{chain_errors}")
            return {
                "upload_kind": "txt",
                "upload_sha256": extracted["sha256"],
                "upload_chars": len(extracted["text"]),
                "policy_surcharge_before": old_surcharge,
                "policy_surcharge_applied": applied_surcharge,
                "policy_surcharge_restored": restored_surcharge,
                "law_applied_then_removed": [law_applied, law_after],
                "vocab_reloaded_records": reloaded,
                "vocab_applied": term_applied,
                "vocab_rolled_back": term_rolled_back,
                "candidates": len(candidates),
                "state": "ROLLED_BACK",
                "audit_errors": chain_errors,
                "cloud_response_mode": "local-deterministic-fixture",
            }

        business["cloud_updates"] = run.stage("云端更新上传、确认、应用与回滚", cloud_updates_acceptance)

        def tax_and_close() -> dict:
            nonlocal bridge
            payroll = store.upsert_payroll({
                "period": "2026-07", "employee_name": "一人公司经营者",
                "gross_salary": 8000, "social_personal": 500,
                "housing_personal": 0, "income_tax": 30,
                "social_company": 1500, "housing_company": 0,
                "pay_date": "2026-07-31",
            })
            payroll_voucher = store.post_payroll_voucher(payroll["id"])
            store.upsert_fixed_asset({
                "asset_name": "茶叶门店收银电脑", "category": "电子设备",
                "purchase_date": "2026-06-15", "original_cost": 12000,
                "residual_rate": 0.05, "useful_months": 36,
                "depreciation_start_period": "2026-07",
            })
            depreciation_voucher = store.post_depreciation_voucher("2026-07")
            store.upsert_stamp_duty_item({
                "period": "2026-07", "item": "买卖合同",
                "taxable_amount": 447978.34, "rate": 0.0003,
            })
            store.upsert_tax_adjustment({
                "period": "2026-07", "direction": "调增", "amount": 500,
                "category": "验收调整", "basis": "真实业务验收",
            })
            tax_preview = store.tax_accrual_preview("2026-07")
            tax_voucher = ""
            if tax_preview.get("can_post") and tax_preview.get("lines"):
                tax_voucher = store.post_tax_accrual_voucher("2026-07")
            close_preview = store.profit_close_preview("2026-07")
            _assert(close_preview.get("lines"), "期末损益结转没有生成分录")
            close_voucher = store.post_profit_close_voucher("2026-07")
            unposted = store.unpost_profit_close_voucher("2026-07")
            _assert(unposted == close_voucher, "撤销期末结转返回原凭证号不符")
            close_voucher = store.post_profit_close_voucher("2026-07")
            _assert(not store.voucher_balance_issues("2026-07"), "归档前存在不平衡凭证")
            store.set_period_status("2026-07", "已归档", "真实业务验收归档")
            blocked = False
            try:
                store.add_voucher_lines([
                    {"科目": "5602 管理费用", "借方": 1, "摘要": "归档后篡改尝试"},
                    {"科目": "1002 银行存款", "贷方": 1, "摘要": "归档后篡改尝试"},
                ], voucher_date="2026-07-31")
            except ValueError as exc:
                blocked = "归档" in str(exc) or "不能录入或修改" in str(exc)
            _assert(blocked, "已归档期间仍可写入")
            bridge.refresh_store()
            _assert(not bridge.ledger.invariants(), "月结归档后事件账本存在违例")
            iit = store.individual_income_tax_summary("2026-07")
            stamp = store.stamp_duty_summary("2026-07")
            annual_cit = store.annual_cit_summary(2026)
            _assert(iit.get("rows"), "个税准备表无数据")
            _assert(stamp.get("items"), "印花税准备表无数据")
            _assert("taxable_income" in annual_cit, "企业所得税年度汇算准备表缺字段")
            return {
                "payroll_voucher": payroll_voucher,
                "depreciation_voucher": depreciation_voucher,
                "tax_accrual_can_post": bool(tax_preview.get("can_post")),
                "tax_accrual_voucher": tax_voucher,
                "profit_close_voucher": close_voucher,
                "profit_close_unposted_then_reposted": True,
                "period_archived": "2026-07",
                "archived_period_write_blocked": blocked,
                "month_end_blocking_count": store.month_end_checklist("2026-07")["blocking_count"],
                "iit_rows": len(iit.get("rows", [])),
                "stamp_rows": len(stamp.get("items", [])),
                "annual_cit_ready": True,
                "trial_difference": round(
                    sum(row["ending_debit"] for row in store.account_balances("2026-07"))
                    - sum(row["ending_credit"] for row in store.account_balances("2026-07")),
                    2,
                ),
            }

        business["tax_close"] = run.stage("税费准备、期末结转撤销与归档", tax_and_close)

        def export_reports() -> dict:
            output = run.output_dir / "真实商贸企业-2026年7月-实机验收30表.xlsx"
            export_finance_workbook(store, output, "2026-07")
            workbook = load_workbook(output, data_only=False, read_only=True)
            sheet_names = list(workbook.sheetnames)
            workbook.close()
            errors = _formula_errors(output)
            _assert(len(sheet_names) == 30, f"导出工作表数量异常：{len(sheet_names)}")
            _assert(not errors, f"导出工作簿存在公式错误：{errors[:3]}")
            return {
                "path": str(output),
                "bytes": output.stat().st_size,
                "sheets": len(sheet_names),
                "formula_errors": 0,
                "period": "2026-07",
            }

        business["export"] = run.stage("30张报表与税务底稿导出", export_reports)

        def backup_restart_restore() -> dict:
            nonlocal store, bridge
            bridge.ledger.rebuild_balances()
            _assert(not bridge.ledger.invariants(), "备份前事件账本存在违例")
            counts_before = {
                "events": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "postings": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                "vouchers": len(store.list_vouchers(include_unposted=True)),
                "invoices": len(store.list_invoices()),
            }
            backup = store.create_backup("真实业务验收恢复点", kind="acceptance")
            manifest = store.validate_backup(backup)
            _assert("v2_ledger.db" in manifest["files"], "备份未包含事件账本")
            _assert("accounting.db" in manifest["files"], "备份未包含主账套数据库")

            bridge.close()
            store.close()
            store = FinanceDataStore(
                run.data_dir, "enterprise", "小企业会计", "小企业会计准则"
            )
            changed = store.get_settings()
            changed["company"]["name"] = "备份后不应保留的名称"
            store.save_settings(changed)
            store.close()

            store = FinanceDataStore(
                run.data_dir, "enterprise", "小企业会计", "小企业会计准则"
            )
            store.restore_backup(backup)
            _assert(
                store.get_settings()["company"]["name"] == company["name"],
                "恢复备份后企业资料未回滚",
            )
            bridge = LedgerBridge(store)
            bridge.ledger.rebuild_balances()
            counts_after = {
                "events": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "postings": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                "vouchers": len(store.list_vouchers(include_unposted=True)),
                "invoices": len(store.list_invoices()),
            }
            _assert(counts_after == counts_before, "备份恢复后数据数量发生变化")
            _assert(not bridge.ledger.invariants(), "备份恢复后事件账本存在违例")
            store_integrity = store.integrity_check()
            ledger_integrity = bridge.ledger.db.execute(
                "PRAGMA integrity_check"
            ).fetchone()[0]
            ledger_journal = str(bridge.ledger.db.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]).lower()
            _assert(
                store_integrity["ok"]
                and store_integrity["journal_mode"] == "wal"
                and ledger_integrity == "ok"
                and ledger_journal == "wal",
                "重启恢复后的SQLite完整性或WAL异常",
            )
            return {
                "backup_path": str(backup),
                "backup_bytes": backup.stat().st_size,
                "backup_files": sorted(manifest["files"]),
                "counts_before": counts_before,
                "counts_after": counts_after,
                "company_change_rolled_back": True,
                "store_integrity": store_integrity,
                "ledger_integrity": ledger_integrity,
                "ledger_journal_mode": ledger_journal,
            }

        business["backup"] = run.stage("关闭重开、备份校验与恢复", backup_restart_restore)

        def final_audit() -> dict:
            nonlocal bridge
            bridge.refresh_store()
            _assert(not bridge.ledger.invariants(), "最终事件账本不变量失败")
            log_check = L.verify_integrity()
            _assert(log_check["status"] == "valid", f"操作日志校验失败：{log_check}")
            audit = L.AuditLogger(
                run.data_dir / "operation_log.json"
            ).query(limit=500)
            _assert(
                any(row.get("action") == "真实验收批量改科目" for row in audit),
                "未查询到批量改科目审计日志",
            )
            crash_files = [
                str(path.relative_to(run_root))
                for path in run_root.rglob("*")
                if path.is_file()
                and path.name.lower() in {
                    "fatal-crash.log", "startup-crash.log", "crash.log"
                }
            ]
            _assert(not crash_files, f"验收期间生成崩溃日志：{crash_files}")
            balances = store.account_balances("2026-07")
            difference = round(
                sum(row["ending_debit"] for row in balances)
                - sum(row["ending_credit"] for row in balances),
                2,
            )
            _assert(abs(difference) < 0.01, f"最终试算不平：{difference}")
            integrity = store.integrity_check()
            _assert(integrity["ok"], "最终账套完整性检查失败")
            return {
                "event_count": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "posting_count": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                "voucher_lines": len(store.list_vouchers(include_unposted=True)),
                "invoices": len(store.list_invoices()),
                "trial_difference": difference,
                "invariants": [],
                "audit_log": log_check,
                "batch_edit_log_found": True,
                "crash_logs": crash_files,
                "integrity": integrity,
            }

        final_state = run.stage("最终完整性、试算平衡与日志审计", final_audit)

        return {
            "ok": all(stage["ok"] for stage in run.stages),
            "version": version,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "environment": {
                "python": sys.version,
                "platform": platform.platform(),
                "machine": platform.machine(),
            },
            "run_id": run_id,
            "run_root": str(run_root),
            "inputs": {
                "platform_orders": _file_fact(order_xlsx),
                "tax_invoices_xls": _file_fact(tax_xls),
                "tax_invoices_xlsx": _file_fact(tax_xlsx),
            },
            "account": account_detail,
            "business": business,
            "stages": run.stages,
            "passed": sum(1 for stage in run.stages if stage["ok"]),
            "total": len(run.stages),
            "final_state": final_state,
        }
    except Exception:
        return {
            "ok": False,
            "version": version,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "environment": {
                "python": sys.version,
                "platform": platform.platform(),
                "machine": platform.machine(),
            },
            "run_id": run_id,
            "run_root": str(run_root),
            "stages": run.stages,
            "passed": sum(1 for stage in run.stages if stage["ok"]),
            "total": len(run.stages),
            "error": traceback.format_exc(),
        }
    finally:
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=REPO / "build" / "real-acceptance")
    parser.add_argument("--order-xlsx", type=Path, default=DEFAULT_ORDER_XLSX)
    parser.add_argument("--tax-xls", type=Path, default=DEFAULT_TAX_XLS)
    parser.add_argument("--tax-xlsx", type=Path, default=DEFAULT_TAX_XLSX)
    parser.add_argument("--version", default="dev")
    parser.add_argument("--company-name", default="")
    parser.add_argument("--company-tax-id", default="")
    parser.add_argument(
        "--json", type=Path, default=REPO / "build" / "real-acceptance.json"
    )
    args = parser.parse_args(argv)
    company = None
    if args.company_name or args.company_tax_id:
        company = {
            "name": args.company_name,
            "credit_code": args.company_tax_id,
            "taxpayer_type": "小规模纳税人",
            "industry": "商贸业",
            "legal_representative": "验收经营者",
            "finance_contact": "验收经营者",
        }
    report = run_acceptance(
        args.root,
        args.order_xlsx,
        args.tax_xls,
        args.tax_xlsx,
        args.version,
        company,
    )
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({
        "ok": report["ok"],
        "passed": report["passed"],
        "total": report["total"],
        "run_root": report.get("run_root"),
        "json": str(args.json),
    }, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
