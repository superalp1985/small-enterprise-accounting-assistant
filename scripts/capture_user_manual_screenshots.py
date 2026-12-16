#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Capture current-version Tk screens for the user manual."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path

from PIL import ImageGrab

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import main as app_main
from auth_manager import CredentialStore
from finance_store import FinanceDataStore

OUT = REPO / "docs" / "assets" / "manual"


def seed_store(store: FinanceDataStore):
    settings = store.get_settings()
    settings["company"].update({
        "name": "星辰茶业有限公司",
        "credit_code": "91110101MA00000001",
        "taxpayer_type": "小规模纳税人",
        "industry": "电商与网络零售",
        "legal_representative": "演示用户",
    })
    settings["accounting"].update({
        "opening_date": "2026-01-01",
        "account_template": "电商与网络零售",
    })
    store.save_settings(settings)
    store.upsert_opening_balance({
        "period": "2026-01", "subject": "1002 银行存款",
        "subject_code": "1002", "debit_balance": 180000.0,
        "credit_balance": 0.0,
    })
    store.upsert_opening_balance({
        "period": "2026-01", "subject": "3001 实收资本",
        "subject_code": "3001", "debit_balance": 0.0,
        "credit_balance": 180000.0,
    })
    store.add_voucher_lines(
        [
            {"科目": "1002 银行存款", "借方": 52800.0, "摘要": "平台结算入账"},
            {"科目": "5001 主营业务收入", "贷方": 52800.0, "摘要": "平台结算入账"},
        ],
        voucher_date="2026-12-05",
    )
    store.add_voucher_lines(
        [
            {"科目": "5601 销售费用", "借方": 6200.0, "摘要": "平台投流与推广"},
            {"科目": "1002 银行存款", "贷方": 6200.0, "摘要": "平台投流与推广"},
        ],
        voucher_date="2026-12-08",
    )
    store.add_voucher_lines(
        [
            {"科目": "5602 管理费用", "借方": 3800.0, "摘要": "办公与软件订阅"},
            {"科目": "1002 银行存款", "贷方": 3800.0, "摘要": "办公与软件订阅"},
        ],
        voucher_date="2026-12-10",
    )
    store.upsert_invoice({
        "invoice_no": "26442000008647804006",
        "invoice_date": "2026-12-05",
        "invoice_type": "销项",
        "invoice_form": "数电发票",
        "price_tax_mode": "含税",
        "amount": 52277.23,
        "tax_amount": 522.77,
        "total_amount": 52800.0,
        "buyer_name": "消费者",
        "seller_name": "星辰茶业有限公司",
    })
    store.upsert_invoice({
        "invoice_no": "26442000008647809999",
        "invoice_date": "2026-12-08",
        "invoice_type": "进项",
        "invoice_form": "数电发票",
        "price_tax_mode": "含税",
        "amount": 6138.61,
        "tax_amount": 61.39,
        "total_amount": 6200.0,
        "buyer_name": "星辰茶业有限公司",
        "seller_name": "星河网络科技有限公司",
    })
    store.import_bank_transactions([{
        "date": "2026-12-16",
        "counterparty": "抖音电商平台",
        "amount": 16888.00,
        "direction": "收入",
        "summary": "12月平台结算款",
        "source": "manual",
    }])


def grab(root: tk.Tk, name: str):
    root.attributes("-topmost", True)
    root.lift()
    root.update_idletasks()
    root.update()
    root.lift()
    root.update()
    time.sleep(0.08)
    x, y = root.winfo_rootx(), root.winfo_rooty()
    width, height = root.winfo_width(), root.winfo_height()
    target = OUT / name
    ImageGrab.grab(
        bbox=(x, y, x + width, y + height),
        all_screens=True,
    ).save(target)
    print(target)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="accounting-manual-shots-") as td:
        root_path = Path(td)
        os.environ["ACCOUNTINGDEMO_DATA_ROOT"] = str(root_path / "data-root")
        os.environ["ACCOUNTINGDEMO_AUTH_ROOT"] = str(root_path / "auth")
        os.environ["ACCOUNTINGDEMO_MODEL_ROOT"] = str(root_path / "no-model")
        os.environ["ACCOUNTINGDEMO_RUNTIME_ROOT"] = str(root_path / "no-runtime")

        config = app_main.AppConfig(REPO / "config.json")
        store = FinanceDataStore(
            config.data_dir,
            config.profile_key,
            config.profile_label,
            config.primary_accounting_standard,
        )
        seed_store(store)
        store.close()
        credentials = CredentialStore(config.auth_path)
        credentials.create_account("demo", "ManualShow2026!")

        app = app_main.MainWindow(config, "演示用户", credentials)
        # Stop the delayed model warm-up and startup dialog during screenshot capture.
        app._startup_tasks_started = True
        app.geometry("1320x710+8+8")
        app.attributes("-topmost", True)

        captures = [
            ("home", "v2-dashboard.png"),
            ("batch", "v2-batch-import.png"),
            ("manual", "v2-manual-entry.png"),
            ("basic", "v2-basic-accounting.png"),
            ("tax", "v2-tax-export.png"),
            ("event", "v2-event-center.png"),
            ("sync", "v2-sync-policy.png"),
            ("cloud", "v2-cloud-update.png"),
            ("audit", "v2-audit-log.png"),
        ]
        try:
            for module_name, filename in captures:
                app._switch_module(module_name)
                if module_name == "event":
                    event_ui = app.event_module
                    code = "BANK_RECEIPT"
                    event_ui._current_code = code
                    event_ui._specs = event_ui.ctl.field_specs(code)
                    event_ui._clear_form()
                    event_ui._fill_defaults()
                    event_ui._widgets["amount"].set("100.00")
                    event_ui._widgets["counterparty"].set("平台客户")
                    event_ui.date_var.set("2026-12-16")
                    event_ui.memo_var.set("平台货款到账")
                    event_ui._do_submit()
                grab(app, filename)
        finally:
            app._is_shutting_down = True
            try:
                app.ledger_bridge.close()
            except Exception:
                pass
            try:
                app.finance_store.close()
            except Exception:
                pass
            app.destroy()


if __name__ == "__main__":
    main()
