#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reproducible release stress audit; writes machine-readable JSON."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(REPO))

import sync_pack
import sync_server
from event_entry import EventEntryController
from events import EventEngine
from finance_store import FinanceDataStore
from ledger import Ledger
from ledger_bridge import LedgerBridge


def scenario(name: str, fn: Callable[[], dict]) -> dict:
    started = time.perf_counter()
    try:
        detail = fn()
        return {
            "name": name,
            "ok": bool(detail.pop("ok", True)),
            "seconds": round(time.perf_counter() - started, 3),
            "detail": detail,
        }
    except Exception as exc:
        return {
            "name": name,
            "ok": False,
            "seconds": round(time.perf_counter() - started, 3),
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }


def post_bank_receipts(ledger: Ledger, count: int, suffix: str = "") -> int:
    controller = EventEntryController(ledger, EventEngine(ledger))
    template = controller.defaults("BANK_RECEIPT")
    for index in range(count):
        params = dict(template)
        for name, value in list(template.items()):
            kind = controller.type_info("BANK_RECEIPT")["param_kinds"].get(name)
            if kind == "money":
                params[name] = f"{(index % 997) + 1}.{(index % 100):02d}"
            elif kind == "date":
                params[name] = f"2026-{1 + index % 12:02d}-{1 + index % 28:02d}"
            elif name in ("note", "counterparty", "purpose"):
                params[name] = f"压力样本{suffix}-{index}"
        day = f"2026-{1 + index % 12:02d}-{1 + index % 28:02d}"
        controller.submit(
            "BANK_RECEIPT", params, occurred_at=day, preview_first=False
        )
    return count


def event_stress(events: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="sea-event-stress-") as td:
        ledger = Ledger(Path(td) / "ledger.db", device="stress-event")
        try:
            started = time.perf_counter()
            count = post_bank_receipts(ledger, events)
            append_seconds = time.perf_counter() - started
            started = time.perf_counter()
            ledger.rebuild_balances()
            violations = ledger.invariants()
            verify_seconds = time.perf_counter() - started
            integrity = ledger.db.execute("PRAGMA integrity_check").fetchone()[0]
            journal = ledger.db.execute("PRAGMA journal_mode").fetchone()[0]
            sqlite_events = ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0]
            postings = ledger.db.execute(
                "SELECT COUNT(*) FROM postings"
            ).fetchone()[0]
            return {
                "ok": (
                    count == events
                    and sqlite_events == events
                    and not violations
                    and integrity == "ok"
                    and journal == "wal"
                ),
                "events_requested": events,
                "events_persisted": sqlite_events,
                "postings": postings,
                "append_seconds": round(append_seconds, 3),
                "events_per_second": round(events / max(append_seconds, 0.001), 1),
                "verify_seconds": round(verify_seconds, 3),
                "violations": violations,
                "integrity": integrity,
                "journal_mode": journal,
            }
        finally:
            ledger.close()


def migration_stress() -> dict:
    from migrate_v1_v2 import migrate

    with tempfile.TemporaryDirectory(prefix="sea-migration-stress-") as td:
        root = Path(td)
        data = root / "v1"
        store = FinanceDataStore(
            data, "enterprise", "小企业会计", "小企业会计准则"
        )
        try:
            for index in range(150):
                store.add_voucher_lines(
                    [
                        {"科目": "1002 银行存款", "借方": 10 + index,
                         "摘要": f"迁移收款{index}"},
                        {"科目": "5001 主营业务收入", "贷方": 10 + index,
                         "摘要": f"迁移收款{index}"},
                    ],
                    voucher_date=f"2026-{1 + index % 12:02d}-{1 + index % 28:02d}",
                )
        finally:
            store.close()
        database = root / "v2.db"
        first = migrate(data, database, device="migration-stress")
        second = migrate(data, database, device="migration-stress")
        ledger = Ledger(database, device="migration-verify")
        try:
            counts = {
                table: ledger.db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in ("events", "vouchers", "postings", "documents")
            }
            violations = ledger.invariants()
        finally:
            ledger.close()
        return {
            "ok": (
                first["postings"] == second["postings"]
                and counts["postings"] == first["postings"]
                and not violations
            ),
            "first_postings": first["postings"],
            "second_postings": second["postings"],
            "counts": counts,
            "violations": violations,
        }


def sync_merge_stress(events_per_device: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="sea-sync-stress-") as td:
        root = Path(td)
        left = Ledger(root / "left.db", device="stress-left")
        right = Ledger(root / "right.db", device="stress-right")
        try:
            post_bank_receipts(left, events_per_device, "左")
            post_bank_receipts(right, events_per_device, "右")
            bundle = root / "left.zip"
            sync_pack.export_bundle(left, bundle, note="压力合并")
            result = sync_pack.import_bundle(right, bundle, merge_documents=True)
            right.rebuild_balances()
            return {
                "ok": (
                    result["merged"]["added"] == events_per_device
                    and result["conflicts_open"] == 0
                    and not right.invariants()
                ),
                "events_per_device": events_per_device,
                "bundle_added": result["merged"]["added"],
                "bundle_skipped": result["merged"]["skipped"],
                "conflicts_open": result["conflicts_open"],
                "right_events": right.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "violations": right.invariants(),
            }
        finally:
            left.close()
            right.close()


def concurrent_hub_stress(workers: int, events_per_worker: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="sea-hub-stress-") as td:
        root = Path(td)
        hub = sync_server.HubStore(root / "hub.db")
        token = "stress-audit-token"
        server = sync_server.serve(
            hub, port=0, auth_token=token, verbose=False
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def worker(index: int) -> dict:
            ledger = Ledger(
                root / f"worker-{index}.db",
                device=f"stress-worker-{index}",
            )
            try:
                post_bank_receipts(
                    ledger, events_per_worker, f"-worker{index}"
                )
                client = sync_server.SyncClient(
                    ledger, base, auth_token=token
                )
                result = client.push()
                return {
                    "worker": index,
                    "added": result.get("added"),
                    "skipped": result.get("skipped"),
                }
            finally:
                ledger.close()

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(worker, range(workers)))
            hub.ledger.rebuild_balances()
            return {
                "ok": (
                    len(results) == workers
                    and hub.ledger.db.execute(
                        "SELECT COUNT(*) FROM events"
                    ).fetchone()[0] == workers * events_per_worker
                    and not hub.ledger.invariants()
                ),
                "workers": workers,
                "events_per_worker": events_per_worker,
                "results": results,
                "hub_events": hub.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "violations": hub.ledger.invariants(),
            }
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            hub.close()


def bridge_stress(rows: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="sea-bridge-stress-") as td:
        data = Path(td) / "small_enterprise"
        store = FinanceDataStore(
            data, "enterprise", "小企业会计", "小企业会计准则"
        )
        bridge = LedgerBridge(store)
        try:
            entries = []
            for index in range(rows):
                amount = round(10 + (index % 100) + (index % 100) / 100, 2)
                date = f"2026-{1 + index % 12:02d}-{1 + index % 28:02d}"
                entries.append({
                    "voucher_date": date,
                    "lines": [
                        {"科目": "5602 管理费用", "借方": amount,
                         "摘要": f"桥接压力{index}"},
                        {"科目": "1002 银行存款", "贷方": amount,
                         "摘要": f"桥接压力{index}"},
                    ],
                    "invoice": {
                        "invoice_no": f"STRESS-{index:06d}",
                        "invoice_date": date,
                        "amount": round(amount / 1.01, 2),
                        "tax_amount": round(amount - amount / 1.01, 2),
                        "total_amount": amount,
                    },
                })
            started = time.perf_counter()
            store.post_invoice_vouchers(entries)
            elapsed = time.perf_counter() - started
            legacy_lines = len(store.list_vouchers())
            bridge.refresh_store()
            bridge.sync_from_store()
            bridge.refresh_store()
            invariant = bridge.ledger.invariants()
            projected = store.list_vouchers()
            return {
                "ok": (
                    len(projected) >= rows * 2
                    and legacy_lines >= rows * 2
                    and not invariant
                ),
                "rows": rows,
                "seconds": round(elapsed, 3),
                "legacy_lines": len(projected),
                "ledger_events": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "ledger_postings": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM postings"
                ).fetchone()[0],
                "violations": invariant,
            }
        finally:
            bridge.close()
            store.close()


def platform_excel_stress(path: Path) -> dict:
    from platform_order_excel_import import read_platform_order_workbook

    started = time.perf_counter()
    rows = read_platform_order_workbook(
        path,
        company_name="Test Tea Company",
        company_industry="商贸业",
    )
    elapsed = time.perf_counter() - started
    postable = sum(not row.get("non_postable") for row in rows)
    blocked = len(rows) - postable
    return {
        "ok": len(rows) == 1592 and postable == 1271 and blocked == 321,
        "source": str(path),
        "rows": len(rows),
        "postable": postable,
        "blocked": blocked,
        "seconds": round(elapsed, 3),
        "rows_per_second": round(len(rows) / max(elapsed, 0.001), 1),
    }


def backup_stress() -> dict:
    with tempfile.TemporaryDirectory(prefix="sea-backup-stress-") as td:
        data = Path(td) / "small_enterprise"
        store = FinanceDataStore(
            data, "enterprise", "小企业会计", "小企业会计准则"
        )
        bridge = LedgerBridge(store)
        try:
            bridge.ledger.append_event(
                "ADJUSTMENT", "2026-09-01", {"memo": "备份校验"}
            )
            backup = store.create_backup("压力备份")
            manifest = store.validate_backup(backup)
            bridge.ledger.db.execute(
                "INSERT INTO documents(doc_id,doc_type,doc_key,facts_json) "
                "VALUES('after-backup','TEST','1','{}')"
            )
            bridge.ledger.db.commit()
            store.restore_backup(backup)
            check = Ledger(data / "v2_ledger.db", device="backup-check")
            try:
                restored = check.db.execute(
                    "SELECT COUNT(*) FROM documents WHERE doc_id='after-backup'"
                ).fetchone()[0] == 0
                violations = check.invariants()
            finally:
                check.close()
            return {
                "ok": (
                    "v2_ledger.db" in manifest["files"]
                    and restored
                    and not violations
                ),
                "v2_included": "v2_ledger.db" in manifest["files"],
                "backup_bytes": backup.stat().st_size,
                "restore_removed_post_backup_change": restored,
                "violations": violations,
            }
        finally:
            bridge.close()
            store.close()


def gui_event_center_smoke() -> dict:
    import tkinter as tk
    from modules.event_center_module import EventCenterModule

    with tempfile.TemporaryDirectory(prefix="sea-gui-stress-") as td:
        root = tk.Tk()
        root.withdraw()
        store = FinanceDataStore(
            Path(td) / "small_enterprise",
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        bridge = LedgerBridge(store)
        try:
            module = EventCenterModule(
                root, {}, True, store, bridge=bridge
            )
            code = "BANK_RECEIPT"
            module._current_code = code
            module._specs = module.ctl.field_specs(code)
            module._clear_form()
            module._fill_defaults()
            module._widgets["amount"].set("100.00")
            module._widgets["counterparty"].set("UI压力客户")
            module.date_var.set("2026-09-15")
            module.memo_var.set("事件中心界面链路")
            module._do_submit()
            return {
                "ok": (
                    bridge.ledger.db.execute(
                        "SELECT COUNT(*) FROM events"
                    ).fetchone()[0] == 1
                    and len(store.list_vouchers()) == 2
                    and not bridge.ledger.invariants()
                ),
                "event_count": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                "legacy_voucher_lines": len(store.list_vouchers()),
                "violations": bridge.ledger.invariants(),
            }
        finally:
            bridge.close()
            store.close()
            root.destroy()


def cloud_update_stress(iterations: int = 20) -> dict:
    from cloud_updates import CloudUpdateStore, create_candidate

    with tempfile.TemporaryDirectory(prefix="sea-cloud-update-stress-") as td:
        root = Path(td)
        vocab_path = root / "vocab.json"
        shutil.copy2(
            REPO / "vocab_library_small_enterprise.json",
            vocab_path,
        )
        store = FinanceDataStore(
            root / "small_enterprise",
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        bridge = LedgerBridge(store)
        updates = CloudUpdateStore(
            bridge.ledger,
            vocab_path=vocab_path,
            finance_store=store,
        )
        try:
            started = time.perf_counter()
            for index in range(iterations):
                doc_no = f"财政部 税务总局公告2026年第{800 + index}号"
                source_text = (
                    f"{doc_no} 《云端压力政策{index}》"
                    "2025年12月20日发布，自2026年1月1日起执行。"
                )
                policy = create_candidate(
                    updates,
                    "policy",
                    source_text=source_text,
                    cloud_output={"pack": {
                        "pack_id": f"pack-cloud-stress-{index}",
                        "version": f"2026.{index + 1}",
                        "issued_at": "2025-12-20",
                        "effective_from": "2026-01-01",
                        "basis": [{
                            "doc_no": doc_no,
                            "title": f"云端压力政策{index}",
                            "date": "2025-12-20",
                            "url": "https://www.chinatax.gov.cn/stress",
                        }],
                        "rules": [{
                            "rule_id": "surtax-levy",
                            "kind": "TAX_RATE",
                            "body": {"rate": "5/100"},
                            "effective_from": "2026-01-01",
                        }],
                    }},
                    model="stress-cloud",
                )
                updates.confirm(policy["id"], actor="压力测试")
                updates.rollback(policy["id"], actor="压力测试")

                law = create_candidate(
                    updates,
                    "law",
                    cloud_output={
                        "title": f"压力法规{index}",
                        "summary": "自动测试法律依据更新",
                        "changes": [{
                            "operation": "upsert",
                            "reference_id": f"law-stress-{index}",
                            "doc_no": f"国务院令第{900 + index}号",
                            "title": f"压力法规{index}",
                            "authority": "国务院",
                            "category": "regulation",
                            "issued_at": "2026-01-05",
                            "effective_from": "2026-02-01",
                            "expires": "",
                            "url": "https://www.gov.cn/stress",
                            "summary": "压力测试",
                        }],
                        "evidence": [{
                            "doc_no": f"国务院令第{900 + index}号",
                            "title": f"压力法规{index}",
                            "date": "2026-01-05",
                            "source_url": "https://www.gov.cn/stress",
                        }],
                    },
                )
                updates.confirm(law["id"], actor="压力测试")
                updates.rollback(law["id"], actor="压力测试")

                vocab = create_candidate(
                    updates,
                    "vocabulary",
                    source_text="云压词条测试",
                    cloud_output={
                        "title": f"压力词条{index}",
                        "summary": "自动测试词条更新",
                        "changes": [{
                            "record_id": 1,
                            "operation": "append",
                            "layer2_add": [f"云压词条{index}"],
                            "layer3_add": [f"云压口语{index}"],
                            "layer2_remove": [],
                            "layer3_remove": [],
                            "reason": "压力测试",
                        }],
                        "evidence": [{
                            "doc_no": f"财会〔2026〕{index + 1}号",
                            "title": "词条压力测试",
                            "date": "2026-01-03",
                            "source_url": "https://www.mof.gov.cn/stress",
                        }],
                    },
                )
                updates.confirm(vocab["id"], actor="压力测试")
                updates.rollback(vocab["id"], actor="压力测试")
            elapsed = time.perf_counter() - started
            audit_errors = updates.verify_chain()
            candidates = updates.list(state=None)
            return {
                "ok": (
                    len(candidates) == iterations * 3
                    and all(item["state"] == "ROLLED_BACK" for item in candidates)
                    and not audit_errors
                ),
                "iterations": iterations,
                "candidates": len(candidates),
                "states": sorted({item["state"] for item in candidates}),
                "audit_events": bridge.ledger.db.execute(
                    "SELECT COUNT(*) FROM cloud_update_audit"
                ).fetchone()[0],
                "audit_errors": audit_errors,
                "seconds": round(elapsed, 3),
                "candidates_per_second": round(
                    len(candidates) / max(elapsed, 0.001), 2
                ),
            }
        finally:
            bridge.close()
            store.close()


def main(argv: list[str] | None = None) -> int:
    wechat_exports = Path.home() / "Documents" / "xwechat_files"
    default_excel = next(
        iter(sorted(
            wechat_exports.rglob("ExportOrderList*.xlsx")
            if wechat_exports.exists() else [],
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )),
        Path.home() / "Documents" / "ExportOrderList.xlsx",
    )
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=int, default=10000)
    parser.add_argument("--bridge-rows", type=int, default=300)
    parser.add_argument("--sync-events", type=int, default=300)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--worker-events", type=int, default=50)
    parser.add_argument("--cloud-iterations", type=int, default=20)
    parser.add_argument("--excel", type=Path, default=default_excel)
    parser.add_argument("--json", type=Path, default=Path("build/stress-audit.json"))
    args = parser.parse_args(argv)

    checks = [
        scenario("事件链压力", lambda: event_stress(args.events)),
        scenario("旧账升级重复执行", migration_stress),
        scenario("双设备迁移包合并", lambda: sync_merge_stress(args.sync_events)),
        scenario(
            "多客户端并发同步",
            lambda: concurrent_hub_stress(args.workers, args.worker_events),
        ),
        scenario("运行时双账桥接", lambda: bridge_stress(args.bridge_rows)),
        scenario("事件中心界面链路", gui_event_center_smoke),
        scenario(
            "云端更新确认回滚",
            lambda: cloud_update_stress(args.cloud_iterations),
        ),
        scenario("v2账本备份恢复", backup_stress),
    ]
    if args.excel.exists():
        checks.append(
            scenario("真实平台订单Excel", lambda: platform_excel_stress(args.excel))
        )
    else:
        checks.append({
            "name": "真实平台订单Excel",
            "ok": False,
            "seconds": 0,
            "error": f"样本不存在：{args.excel}",
        })
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "environment": {
            "python": __import__("sys").version,
            "platform": __import__("sys").platform,
        },
        "checks": checks,
        "passed": sum(1 for item in checks if item["ok"]),
        "total": len(checks),
        "ok": all(item["ok"] for item in checks),
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
