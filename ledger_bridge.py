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
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List

from finance_store import FinanceDataStore
from ledger import Ledger, LedgerError, ulid
from migrate_v1_v2 import (
    _stable_invoice_doc_key,
    event_type_for,
    migrate,
    money_minor,
)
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
    "posting_requests.json": "POSTING_REQUEST",
}


def _minor(value: Any) -> int:
    return money_minor(value)


def _doc_id(doc_type: str, doc_key: str) -> str:
    digest = hashlib.sha256(
        f"{doc_type}|{doc_key}".encode("utf-8")
    ).hexdigest()[:20]
    return f"runtime-{digest}"


def _has_complete_v1_migration(ledger: Ledger) -> bool:
    """Only a full V1 migration log counts; sync bundle imports are separate."""
    for row in ledger.db.execute(
        "SELECT result FROM migration_log ORDER BY rowid DESC"
    ):
        try:
            result = json.loads(row["result"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(result, dict):
            continue
        kind = str(result.get("migration_kind") or "")
        if kind == "v1_initial_complete":
            return True
        if (
            not kind
            and "bundle_id" not in result
            and {"events", "vouchers", "source_types"} <= set(result)
        ):
            # Compatibility for migrations completed before migration_kind
            # was introduced.
            return True
    return False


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
        "invoice_no": str(row.get("invoice_no") or ""),
        "invoice_code": str(row.get("invoice_code") or ""),
        "counterparty": str(row.get("counterparty") or ""),
        "tax_amount_minor": _minor(row.get("tax_amount")),
        "attachment": str(row.get("attachment") or ""),
        "source": str(row.get("source") or ""),
        "posting_request_id": str(row.get("posting_request_id") or ""),
    }


class LedgerBridge:
    """Keep FinanceDataStore and the append-only v2 ledger in lockstep."""

    def __init__(self, store: FinanceDataStore, ledger_path: Path | str | None = None):
        self.store = store
        self.path = Path(ledger_path or (Path(store.data_dir) / "v2_ledger.db"))
        self.ledger = Ledger(self.path)
        self._busy = False
        self.on_projected = None
        migration_complete = self.ledger.db.execute(
            "SELECT value FROM schema_meta "
            "WHERE key='v1_migration_complete'"
        ).fetchone()
        if not migration_complete:
            event_count = self.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0]
            if _has_complete_v1_migration(self.ledger) and event_count:
                # Older versions wrote migration_log at the end of a complete
                # migration but did not yet persist v1_migration_complete.
                self.ledger.rebuild_balances()
                if self.ledger.invariants():
                    self.ledger.close()
                    raise LedgerError("旧版v2账本迁移日志存在但账本不变量失败")
                with self.ledger.db:
                    self.ledger.db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_migration_complete','1')"
                    )
            elif not event_count:
                self.ledger.close()
                migrate(Path(store.data_dir), self.path)
                self.ledger = Ledger(self.path)
            else:
                v1_has_facts = bool(
                    store.list_vouchers(include_unposted=True)
                    or store.list_invoices()
                    or store.list_opening_balances()
                )
                if v1_has_facts:
                    self.ledger.close()
                    raise LedgerError(
                        "检测到未完成正式首迁的V1账套与非空V2账本同时存在，"
                        "为避免覆盖任何一方已停止自动同步；请先备份并人工核定后迁移"
                    )
                # Independent V2 ledger with an empty V1 read model.
                with self.ledger.db:
                    self.ledger.db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_migration_complete','1')"
                    )
        # Balances are a derived cache. Repair them before authoritative
        # invariant checks so a crash between posting and cache refresh cannot
        # brick normal startup or block pending V1 replay.
        with self.ledger.db:
            self.ledger.db.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) "
                "VALUES('accounting_standard',?)",
                (str(self.store.accounting_standard or ""),),
            )
        self.ledger.rebuild_balances()
        violations = self.ledger.invariants()
        if violations:
            self.ledger.close()
            raise LedgerError(
                "v2事件账本启动校验失败：" + "；".join(violations[:5])
            )
        if self.store.has_pending_v2_sync():
            try:
                self.sync_from_store()
            except Exception as exc:
                # A half-completed opening balance or another temporarily
                # unbalanced edit must remain editable in the V1 workbench.
                # Keep the durable pending flag and surface a plain-language
                # notice instead of making startup fail.
                self.store.last_sync_error = str(exc)
                self.store.recovery_notice = (
                    "账套已打开，但存在尚未完成或无法过账的待同步修改："
                    + str(exc)
                    + "；请补齐后保存，系统会自动重试同步"
                )
                self.store._set_sync_pending(True)
        else:
            self.refresh_store()
        try:
            from cloud_updates import (
                has_pending_candidate_settings,
                reconcile_pending_policy_settings,
                refresh_scheduled_policy_settings,
            )
            refresh_scheduled_policy_settings(
                self.ledger, self.store
            )
            if has_pending_candidate_settings(self.ledger):
                reconcile_pending_policy_settings(
                    self.ledger,
                    self.store,
                )
        except Exception as exc:
            self.store.recovery_notice = (
                "账本已就绪，但到期政策税率同步失败：" + str(exc)
            )
        self.store.set_document_listener(self._on_store_write)

    def close(self):
        try:
            self.store.set_document_listener(None)
        finally:
            self.ledger.close()

    def refresh_store(
        self, notify: bool = False, *, expected_revision: int | None = None,
    ) -> bool:
        """Project the entire v2 ledger into the legacy read model."""
        if self.ledger.db.in_transaction:
            raise LedgerError("不能从未提交的账本发布投影")
        with self.store._immediate_transaction():
            if expected_revision is None:
                if self.store.has_pending_v2_sync():
                    return False
                expected_revision = self.store.document_revision()
            if self.store.document_revision() != expected_revision:
                return False
            with self.ledger.db:
                self.ledger.db.execute("BEGIN IMMEDIATE")
                self.ledger.rebuild_balances(commit=False)
                documents = self._projection_documents()
                self.ledger.db.execute(
                    "INSERT OR REPLACE INTO schema_meta(key,value) VALUES('v1_projection_revision',?)",
                    (str(expected_revision),))
            if not self.store.replace_documents_from_ledger(documents, expected_revision=expected_revision):
                return False
        if notify and self.on_projected is not None:
            self.on_projected()
        return True

    def _projection_documents(self):
        with tempfile.TemporaryDirectory(prefix="accounting-v2-projection-") as td:
            temp = Path(td)
            project_v1_docs(self.ledger, temp)
            documents = {}
            for path in temp.iterdir():
                if path.is_file() and path.suffix == ".json":
                    documents[path.name] = json.loads(
                        path.read_text(encoding="utf-8")
                    )
        return documents

    def publish_ledger_change(self):
        """Refresh legacy readers after a GUI mutation performed on v2."""
        if not self.refresh_store(notify=True):
            raise LedgerError("本机有待同步修改，请先完成同步再刷新报表")

    def _on_store_write(self, names: List[str]):
        if all(name == "operation_log.json" for name in names):
            return
        if names == ["__restore_v2_pair__"]:
            violations = self.ledger.invariants()
            if violations:
                raise LedgerError(
                    "恢复后的V2账本不变量检查失败："
                    + "；".join(violations[:3])
                )
            self.ledger.rebuild_balances()
            self.refresh_store()
            with self.ledger.db:
                self.ledger.db.execute(
                    "INSERT OR REPLACE INTO schema_meta(key,value) "
                    "VALUES('v1_projection_revision',?)",
                    (str(self.store.document_revision()),),
                )
            return True
        if names == ["__restore_v1_only__"]:
            return self.sync_from_store()
        if self._busy:
            raise RuntimeError("账本同步正在进行，新的提交已保留待同步标志")
        if self.sync_from_store() is False:
            raise RuntimeError("账本投影期间检测到并发提交，已保留待同步标志")
        return True

    def sync_from_store(self):
        """Append missing/changed legacy facts to v2 without duplicating data."""
        if self._busy:
            return False
        if self.ledger.db.in_transaction:
            raise LedgerError(
                "账本连接存在未提交事务，不能执行旧账投影同步；"
                "请先提交或回滚外层事务"
            )
        self._busy = True
        try:
            with self.store._immediate_transaction():
                expected_revision = self.store.document_revision()
                with self.ledger.db:
                    self.ledger.db.execute("BEGIN IMMEDIATE")
                    self._sync_opening_balances()
                    self._sync_side_documents()
                    self._sync_vouchers()
                    self.ledger.rebuild_balances(commit=False)
                    documents = self._projection_documents()
                    self.ledger.db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_projection_revision',?)",
                        (str(int(expected_revision)),),
                    )
                return self.store.replace_documents_from_ledger(
                    documents, expected_revision=expected_revision)
        finally:
            self._busy = False

    def _sync_side_documents(self):
        db = self.ledger.db
        with (nullcontext() if db.in_transaction else db):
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
                if filename == "opening_balances.json":
                    db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_opening_documents_authoritative','1')"
                    )
            invoices = self.store.list_invoices()
            db.execute("DELETE FROM documents WHERE doc_type='INVOICE'")
            for index, raw in enumerate(invoices):
                row = dict(raw)
                key = _stable_invoice_doc_key(row, index)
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
                if doc_type == "TAX_PERIOD":
                    for period, value in blob.items():
                        if len(str(period)) != 7 or not isinstance(value, dict):
                            continue
                        period_status = str(value.get("status") or "待复核")
                        v2_status = (
                            "CLOSED"
                            if period_status == "已归档"
                            else "OPEN"
                        )
                        db.execute(
                            "INSERT INTO periods(period,status) VALUES(?,?) "
                            "ON CONFLICT(period) DO UPDATE SET status=excluded.status",
                            (str(period), v2_status),
                        )

    def _sync_vouchers(self):
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in self.store.list_vouchers(include_unposted=True):
            groups[str(row.get("voucher_no") or "")].append(dict(row))
        adjustment_maps, adjustment_vouchers, adjustment_snapshots, adjustment_revisions = (
            self._adjustment_state()
        )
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
            adjustment_for_target = adjustment_maps.get(voucher_no, {})
            current_map = self._net_map(current) if current_posted else {}
            if current_posted or adjustment_for_target:
                effective_map = self._add_maps(
                    current_map, adjustment_for_target
                )
            else:
                effective_map = {}
            desired_map = self._net_map(desired_lines) if desired_posted else {}
            desired_snapshot = self._voucher_snapshot(rows, desired_posted)
            state_snapshot = adjustment_snapshots.get(voucher_no)
            if state_snapshot is None:
                state_snapshot = self._current_voucher_snapshot(current)
            if state_snapshot == desired_snapshot and (
                not desired_posted or effective_map == desired_map
            ):
                continue
            revision = adjustment_revisions.get(voucher_no, 0) + 1

            previous_date = str(
                (state_snapshot or {}).get("date")
                or (current[0].get("voucher_date") if current else "")
                or rows[0].get("date")
                or "1970-01-01"
            )[:10]
            if not desired_posted:
                if effective_map:
                    self._append_adjustment(
                        voucher_no,
                        rows,
                        {code: -amount for code, amount in effective_map.items()},
                        current,
                        date_override=previous_date,
                        snapshot=desired_snapshot,
                        revision=revision,
                        memo="旧界面反过账：冲回业务净额",
                    )
                elif current_posted:
                    self._append_adjustment(
                        voucher_no,
                        rows,
                        {},
                        current,
                        date_override=previous_date,
                        explicit_lines=self._reverse_lines(
                            current, "旧界面反过账：冲回完整明细"
                        ),
                        snapshot=desired_snapshot,
                        revision=revision,
                        memo="旧界面反过账：冲回完整明细",
                    )
                continue

            if current_posted or adjustment_for_target:
                desired_date = str(rows[0].get("date") or previous_date)[:10]
                delta_map = {
                    code: desired_map.get(code, 0) - effective_map.get(code, 0)
                    for code in set(desired_map) | set(effective_map)
                }
                delta_map = {
                    code: amount for code, amount in delta_map.items() if amount
                }
                if desired_date == previous_date and delta_map:
                    # Same-period amount changes can remain one append-only
                    # delta event. It records the new metadata snapshot while
                    # preserving the original posted event unchanged.
                    self._append_adjustment(
                        voucher_no,
                        rows,
                        delta_map,
                        current,
                        date_override=desired_date,
                        snapshot=desired_snapshot,
                        revision=revision,
                        memo=str(
                            rows[0].get("description")
                            or "旧界面修改的追加调整"
                        ),
                        correction_id=f"corr-{ulid()[:18]}",
                        correction_index=1,
                        correction_parts=1,
                        parent_revision=max(0, revision - 1),
                    )
                    continue
                if effective_map:
                    correction_id = f"corr-{ulid()[:18]}"
                    with (nullcontext() if self.ledger.db.in_transaction else self.ledger.db):
                        self._append_adjustment(
                            voucher_no,
                            rows,
                            {code: -amount for code, amount in effective_map.items()},
                            current,
                            date_override=previous_date,
                            revision=revision,
                            memo="旧界面更正：冲回原业务净额",
                            commit=False,
                            correction_id=correction_id,
                            correction_index=1,
                            correction_parts=2,
                            parent_revision=max(0, revision - 1),
                        )
                        self._append_adjustment(
                            voucher_no,
                            rows,
                            desired_map,
                            current,
                            date_override=desired_date,
                            explicit_lines=desired_lines,
                            snapshot=desired_snapshot,
                            revision=revision,
                            memo="旧界面更正：重建完整业务凭证",
                            commit=False,
                            correction_id=correction_id,
                            correction_index=2,
                            correction_parts=2,
                            parent_revision=max(0, revision - 1),
                        )
                else:
                    self._append_adjustment(
                        voucher_no,
                        rows,
                        desired_map,
                        current,
                        date_override=desired_date,
                        explicit_lines=desired_lines,
                        snapshot=desired_snapshot,
                        revision=revision,
                        memo="旧界面更正：重建完整业务凭证",
                    )
            else:
                self._append_adjustment(
                    voucher_no,
                    rows,
                    desired_map,
                    current,
                    date_override=str(rows[0].get("date") or previous_date)[:10],
                    explicit_lines=desired_lines,
                    snapshot=desired_snapshot,
                    revision=revision,
                    memo="旧界面恢复过账：重建完整业务凭证",
                )

        # A legacy delete (or undo-close) removes a voucher from the v1 read
        # model but historical v2 postings must remain immutable. Reconcile
        # vanished vouchers by appending a zeroing adjustment. Adjustment
        # vouchers themselves are never projected to v1 and must be skipped.
        # Re-read after the group loop because it may have appended new
        # adjustment vouchers during this same sync pass.
        adjustment_maps, adjustment_vouchers, adjustment_snapshots, adjustment_revisions = (
            self._adjustment_state()
        )
        removed = {key.split(":", 1)[1]: eid for key, eid in self.store._db.execute(
            "SELECT key,value FROM metadata WHERE key GLOB 'removed_voucher:*'")}
        for voucher_no in sorted(set(removed) - set(groups) - adjustment_vouchers):
            if adjustment_snapshots.get(voucher_no, {}).get("posted") is False:
                continue
            current = [dict(row) for row in self.ledger.db.execute(
                """SELECT p.*, v.voucher_date, v.period, v.status AS voucher_status
                     FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
                    WHERE p.voucher_no=? ORDER BY p.line_no""",
                (voucher_no,),
            )]
            if not current:
                continue
            if removed[voucher_no] and removed[voucher_no] != current[0]["event_id"]:
                raise LedgerError(f"凭证 {voucher_no} 已变更，拒绝冲销其他来源业务")
            effective = self._add_maps(
                self._net_map(current), adjustment_maps.get(voucher_no, {})
            )
            if not effective and adjustment_maps.get(voucher_no):
                continue
            if not effective and not any(
                str(row.get("voucher_status") or "").upper() == "POSTED"
                for row in current
            ):
                continue
            delta = {code: -amount for code, amount in effective.items() if amount}
            explicit_lines = (
                self._reverse_lines(current, "旧界面删除：冲回完整明细")
                if not delta else None
            )
            if delta or explicit_lines:
                state_snapshot = adjustment_snapshots.get(voucher_no) or {}
                deleted_date = str(
                    state_snapshot.get("date")
                    or current[0].get("voucher_date")
                    or "1970-01-01"
                )[:10]
                self._append_adjustment(
                    voucher_no,
                    [{"date": str(current[0].get("voucher_date") or "")[:10]}],
                    delta,
                    current,
                    date_override=deleted_date,
                    snapshot={"posted": False, "date": deleted_date, "lines": []},
                    revision=adjustment_revisions.get(voucher_no, 0) + 1,
                    memo="旧界面删除：冲回业务净额",
                    explicit_lines=explicit_lines,
                )

    def _sync_opening_balances(self):
        if self.ledger.db.in_transaction:
            return self._sync_opening_balances_body()
        self.ledger.db.execute("BEGIN IMMEDIATE")
        try:
            result = self._sync_opening_balances_body()
        except Exception:
            self.ledger.db.rollback()
            raise
        self.ledger.db.commit()
        return result

    def _sync_opening_balances_body(self):
        rows = self.store.list_opening_balances()
        targets: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        labels: Dict[tuple[str, str], str] = {}
        origins: Dict[tuple[str, str], str] = {}
        for index, row in enumerate(rows):
            period = str(row.get("period") or "")[:7]
            code = str(row.get("subject_code") or _account_code(row) or "").strip()
            if not period or not code:
                continue
            debit = _minor(row.get("debit_balance"))
            credit = _minor(row.get("credit_balance"))
            targets[period][code] += debit - credit
            labels[(period, code)] = str(row.get("subject") or code)
            origins[(period, code)] = str(
                row.get("id") or f"opening-{period}-{index}"
            )
        nonempty_periods = sorted(
            period for period, values in targets.items()
            if any(int(amount or 0) != 0 for amount in values.values())
        )
        if len(nonempty_periods) > 1:
            raise LedgerError(
                "当前版本仅支持一个正式开账期间的期初余额，"
                f"检测到多个非空期间：{'、'.join(nonempty_periods)}"
            )

        adjustment_maps, _av, _snapshots, revisions = self._adjustment_state()
        existing_periods = {
            str(row[0])[len("OPENING-"):]
            for row in self.ledger.db.execute(
                "SELECT voucher_no FROM vouchers "
                "WHERE source='OPENING_BALANCE'"
            )
            if str(row[0]).startswith("OPENING-")
        }
        if len(existing_periods) > 1:
            raise LedgerError(
                "V2账本存在多个历史期初版本，请先人工确认唯一期初，"
                "系统不会自动推断多期差额"
            )
        all_periods = sorted(set(targets) | existing_periods)
        previous_target: Dict[str, int] = {}
        for period in all_periods:
            voucher_no = f"OPENING-{period}"
            target = {
                code: amount
                for code, amount in (targets.get(period) or {}).items()
                if amount
            }
            delta_map = {
                code: target.get(code, 0) - previous_target.get(code, 0)
                for code in set(target) | set(previous_target)
            }
            delta_map = {
                code: amount for code, amount in delta_map.items() if amount
            }
            delta_lines = []
            for index, (code, amount) in enumerate(sorted(delta_map.items()), start=1):
                delta_lines.append({
                    "line_no": index,
                    "account_code": code,
                    "side": "D" if amount > 0 else "C",
                    "amount_minor": abs(amount),
                    "memo": f"期初余额-{labels.get((period, code), code)}",
                    "origin_id": origins.get((period, code), ""),
                    "subject_label": labels.get((period, code), code),
                    "tax_period_key": "",
                    "cf_category": "",
                    "invoice_no": "",
                    "invoice_code": "",
                    "counterparty": "",
                    "tax_amount_minor": 0,
                    "attachment": "",
                    "source": "opening",
                    "posting_request_id": "",
                })
            snapshot_lines = []
            for index, (code, amount) in enumerate(sorted(target.items()), start=1):
                snapshot_lines.append({
                    "line_no": index,
                    "account_code": code,
                    "side": "D" if amount > 0 else "C",
                    "amount_minor": abs(amount),
                    "memo": f"截至{period}期初余额",
                    "origin_id": origins.get((period, code), ""),
                    "subject_label": labels.get((period, code), code),
                    "tax_period_key": "",
                    "cf_category": "",
                    "invoice_no": "",
                    "invoice_code": "",
                    "counterparty": "",
                    "tax_amount_minor": 0,
                    "attachment": "",
                    "source": "opening",
                    "posting_request_id": "",
                })
            current = [dict(row) for row in self.ledger.db.execute(
                "SELECT p.*, v.status AS voucher_status "
                "FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no "
                "WHERE p.voucher_no=? ORDER BY p.line_no",
                (voucher_no,),
            )]
            if not current and not delta_lines:
                previous_target = target
                continue
            if not current and delta_lines:
                rows_for_group = [{
                    "voucher_no": voucher_no,
                    "date": f"{period}-01",
                    "source": "opening",
                    "status": "已记账",
                    "description": f"{period}期初余额",
                }]
                self._append_voucher_group(
                    voucher_no, rows_for_group, delta_lines, True,
                    commit=False,
                )
                previous_target = target
                continue
            effective = self._add_maps(
                self._net_map(current), adjustment_maps.get(voucher_no, {})
            )
            if effective != delta_map or not target:
                change = {
                    code: delta_map.get(code, 0) - effective.get(code, 0)
                    for code in set(delta_map) | set(effective)
                }
                change = {
                    code: amount for code, amount in change.items() if amount
                }
                if change:
                    snapshot = {
                        "posted": bool(target),
                        "date": f"{period}-01",
                        "lines": [
                            self._normalize_snapshot_line(line)
                            for line in snapshot_lines
                        ],
                    }
                    if change:
                        self._append_adjustment(
                            voucher_no,
                            [{"date": f"{period}-01"}],
                            change,
                            current,
                            date_override=f"{period}-01",
                            snapshot=snapshot,
                            revision=revisions.get(voucher_no, 0) + 1,
                            memo="运行时期初余额变化调整",
                            commit=False,
                        )
            previous_target = target

    def _adjustment_state(self):
        """Return cumulative nets, voucher ids and last version snapshots."""
        maps: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        adjustment_vouchers = set()
        snapshots: Dict[str, dict] = {}
        snapshot_revisions: Dict[str, int] = {}
        revisions: Dict[str, int] = {}
        last_event = ""
        legacy_revision = 0
        logical_to_actual: Dict[str, str] = {}
        for alias in self.ledger.db.execute(
            """SELECT DISTINCT e.payload_json, p.voucher_no
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE UPPER(v.status)='POSTED'"""
        ):
            try:
                alias_payload = json.loads(alias["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            logical = str(alias_payload.get("v1_voucher_no") or "")
            if logical and logical != str(alias["voucher_no"]):
                logical_to_actual.setdefault(logical, str(alias["voucher_no"]))
        event_to_voucher: Dict[str, str] = {}
        for item in self.ledger.db.execute(
            """SELECT DISTINCT p.event_id, p.voucher_no
                 FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE UPPER(v.status)='POSTED'"""
        ):
            event_to_voucher.setdefault(
                str(item["event_id"] or ""), str(item["voucher_no"] or "")
            )
        rows = self.ledger.db.execute(
            """SELECT e.event_id, e.payload_json, p.voucher_no,
                      p.account_code, p.side, p.amount_minor
                 FROM events e
                 JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE e.type='ADJUSTMENT'
                  AND UPPER(e.status)='POSTED'
                  AND UPPER(v.status)='POSTED'
                ORDER BY e.rowid, p.line_no"""
        )
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            target = str(payload.get("adjusted_voucher_no") or "")
            if not target or not payload.get("runtime_v1_sync"):
                continue
            target_event = str(payload.get("runtime_v1_target_event_id") or "")
            target = (
                event_to_voucher.get(target_event)
                or logical_to_actual.get(target, target)
            )
            adjustment_vouchers.add(str(row["voucher_no"]))
            revision = int(payload.get("runtime_v1_revision") or 0)
            if revision <= 0:
                if str(row["event_id"]) != last_event:
                    legacy_revision += 1
                revision = legacy_revision
                last_event = str(row["event_id"])
            revisions[target] = max(revisions.get(target, 0), revision)
            if "runtime_v1_snapshot" in payload:
                if revision >= snapshot_revisions.get(target, -1):
                    snapshots[target] = payload.get("runtime_v1_snapshot") or {}
                    snapshot_revisions[target] = revision
            amount = int(row["amount_minor"] or 0)
            signed = amount if str(row["side"]).upper() == "D" else -amount
            maps[target][str(row["account_code"])] += signed
        return (
            {
                target: {code: amount for code, amount in values.items() if amount}
                for target, values in maps.items()
            },
            adjustment_vouchers,
            snapshots,
            revisions,
        )

    @staticmethod
    def _voucher_snapshot(
        rows: List[Dict[str, Any]], posted: bool,
    ) -> Dict[str, Any]:
        date = str((rows[0].get("date") if rows else "") or "")[:10]
        lines = []
        for row in sorted(rows, key=lambda item: int(item.get("line_no") or 0)):
            lines.append(
                LedgerBridge._normalize_snapshot_line(_voucher_line(row))
            )
        return {"posted": bool(posted), "date": date, "lines": lines}

    @staticmethod
    def _normalize_snapshot_line(line: Dict[str, Any]) -> Dict[str, Any]:
        side = str(line.get("side") or "").upper()
        if side not in {"D", "C"} and ("debit" in line or "credit" in line):
            debit = _minor(line.get("debit"))
            credit = _minor(line.get("credit"))
            side = "D" if debit else "C"
            amount = debit or credit
        else:
            amount = int(line.get("amount_minor") or 0)
        return {
            "account_code": str(
                line.get("account_code") or _account_code(line) or ""
            ),
            "side": side,
            "amount_minor": amount,
            "memo": str(line.get("memo") or line.get("description") or ""),
            "tax_period_key": str(line.get("tax_period_key") or ""),
            "cf_category": str(
                line.get("cf_category") or line.get("cash_flow_category") or ""
            ),
            "subject_label": str(
                line.get("subject_label") or line.get("subject") or ""
            ),
            "invoice_no": str(line.get("invoice_no") or ""),
            "invoice_code": str(line.get("invoice_code") or ""),
            "counterparty": str(line.get("counterparty") or ""),
            "tax_amount_minor": (
                int(line.get("tax_amount_minor") or 0)
                if "tax_amount_minor" in line
                else _minor(line.get("tax_amount"))
            ),
            "attachment": str(line.get("attachment") or ""),
            "origin_id": str(line.get("origin_id") or ""),
            "source": str(line.get("source") or ""),
            "posting_request_id": str(line.get("posting_request_id") or ""),
        }

    def _current_voucher_snapshot(
        self, current: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        if not current:
            return {"posted": False, "date": "", "lines": []}
        first = current[0]
        posted = str(first.get("voucher_status") or "").upper() == "POSTED"
        payload_lines = None
        event_id = str(first.get("event_id") or "")
        if event_id:
            row = self.ledger.db.execute(
                "SELECT payload_json FROM events WHERE event_id=?", (event_id,)
            ).fetchone()
            if row:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                    if isinstance(payload.get("lines"), list):
                        payload_lines = payload["lines"]
                except (TypeError, json.JSONDecodeError):
                    payload_lines = None
        lines = []
        if payload_lines:
            normalized_payload_lines = []
            for item in payload_lines:
                if not isinstance(item, dict):
                    continue
                candidate = dict(item)
                line = self._normalize_snapshot_line(candidate)
                if line["side"] in {"D", "C"} and line["amount_minor"] > 0:
                    normalized_payload_lines.append(line)
            if len(normalized_payload_lines) == len(payload_lines):
                lines = normalized_payload_lines
        if not lines:
            for row in sorted(
                current, key=lambda item: int(item.get("line_no") or 0)
            ):
                lines.append(self._normalize_snapshot_line(dict(row)))
        return {
            "posted": posted,
            "date": str(first.get("voucher_date") or "")[:10],
            "lines": lines,
        }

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

    @staticmethod
    def _reverse_lines(
        current: List[Dict[str, Any]], memo: str
    ) -> List[Dict[str, Any]]:
        """Reverse every posted line without collapsing detail accounts."""
        lines = []
        for index, row in enumerate(current, start=1):
            lines.append({
                "line_no": index,
                "account_code": str(row.get("account_code") or ""),
                "side": "C" if str(row.get("side") or "").upper() == "D" else "D",
                "amount_minor": int(row.get("amount_minor") or 0),
                "memo": memo,
                "tax_period_key": row.get("tax_period_key") or "",
                "cf_category": row.get("cf_category") or "",
                "subject_label": row.get("subject_label") or "",
                "invoice_no": row.get("invoice_no") or "",
                "invoice_code": row.get("invoice_code") or "",
                "counterparty": row.get("counterparty") or "",
                "tax_amount_minor": int(row.get("tax_amount_minor") or 0),
                "attachment": row.get("attachment") or "",
                "origin_id": row.get("origin_id") or "",
                "source": row.get("source") or "manual",
                "posting_request_id": row.get("posting_request_id") or "",
            })
        return lines

    def _append_voucher_group(self, voucher_no: str, rows: List[Dict[str, Any]],
                              lines: List[Dict[str, Any]], posted: bool, *,
                              commit: bool = True):
        date = str(rows[0].get("date") or "")[:10] or "1970-01-01"
        source = str(rows[0].get("source") or "")
        event_type = (
            "OPENING_BALANCE"
            if source == "opening"
            else event_type_for(
                source, rows, getattr(self.store, "accounting_standard", "")
            )
        )
        total = sum(int(line["amount_minor"]) for line in lines)
        with (self.ledger.db if commit and not self.ledger.db.in_transaction else nullcontext()):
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
                    "runtime_v1_group_id": f"{self.ledger.device}:{voucher_no}",
                },
                status="POSTED" if posted else "DRAFT",
                commit=False,
            )
            self.ledger.add_voucher(
                voucher_no, date, event_type,
                status="POSTED" if posted else "DRAFT",
                commit=False,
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
                    commit=False,
                )
                self.ledger.add_allocation(
                    eid, "POSTING", posting_id, line["amount_minor"],
                    rule_id="v1-runtime-sync",
                    commit=False,
                )
            if posted:
                self.ledger.post_event(eid, voucher_no, commit=False)

    def _append_adjustment(
        self,
        voucher_no: str,
        rows: List[Dict[str, Any]],
        delta: Dict[str, int],
        current: List[Dict[str, Any]],
        *,
        date_override: str = "",
        explicit_lines: List[Dict[str, Any]] | None = None,
        snapshot: Dict[str, Any] | None = None,
        revision: int = 0,
        correction_id: str = "",
        correction_index: int = 0,
        correction_parts: int = 0,
        parent_revision: int | None = None,
        memo: str = "",
        commit: bool = True,
    ):
        lines = []
        if explicit_lines is not None:
            for index, source in enumerate(explicit_lines, start=1):
                copied = dict(source)
                copied["line_no"] = index
                copied["memo"] = str(
                    copied.get("memo")
                    or copied.get("description")
                    or memo
                    or f"旧界面修改 {voucher_no} 的追加调整"
                )
                lines.append(copied)
        else:
            for index, (account, amount) in enumerate(sorted(delta.items()), start=1):
                if not amount:
                    continue
                lines.append({
                    "line_no": index,
                    "account_code": account,
                    "side": "D" if amount > 0 else "C",
                    "amount_minor": abs(amount),
                    "memo": memo or f"旧界面修改 {voucher_no} 的追加调整",
                    "tax_period_key": "",
                    "cf_category": "",
                    "subject_label": "",
                    "invoice_no": "",
                    "invoice_code": "",
                    "counterparty": "",
                    "tax_amount_minor": 0,
                    "attachment": "",
                    "origin_id": "",
                    "source": "manual",
                    "posting_request_id": "",
                })
        debit = sum(line["amount_minor"] for line in lines if line["side"] == "D")
        credit = sum(line["amount_minor"] for line in lines if line["side"] == "C")
        if debit != credit:
            raise LedgerError(
                f"旧界面修改凭证 {voucher_no} 后不平衡：借 {debit} 贷 {credit}"
            )
        date = str(
            date_override
            or (rows[0].get("date") if rows else "")
            or (current[0].get("voucher_date") if current else "")
            or "1970-01-01"
        )[:10]
        total = debit + credit
        adjusted_no = f"ADJ-{ulid()[:14]}"
        target_event_id = str(current[0]["event_id"]) if current else ""
        if not correction_id:
            correction_id = f"corr-{ulid()[:18]}"
            correction_index = 1
            correction_parts = 1
        if parent_revision is None:
            parent_revision = max(0, int(revision or 0) - 1)
        payload = {
            "alloc_total_minor": total,
            "lines": lines,
            "adjusted_voucher_no": voucher_no,
            "v1_voucher_no": adjusted_no,
            "runtime_v1_sync": True,
            "runtime_v1_correction_id": correction_id,
            "runtime_v1_correction_index": int(correction_index),
            "runtime_v1_correction_parts": int(correction_parts),
            "runtime_v1_parent_revision": int(parent_revision),
        }
        if target_event_id:
            payload["runtime_v1_target_event_id"] = target_event_id
        if revision:
            payload["runtime_v1_revision"] = int(revision)
        if snapshot is not None:
            payload["runtime_v1_snapshot"] = snapshot
        with (self.ledger.db if commit and not self.ledger.db.in_transaction else nullcontext()):
            eid = self.ledger.append_event(
                "ADJUSTMENT",
                date,
                payload,
                status="POSTED",
                commit=False,
            )
            self.ledger.add_voucher(
                adjusted_no, date, "ADJUSTMENT", status="POSTED", commit=False
            )
            for index, line in enumerate(lines, start=1):
                posting_id = self.ledger.add_posting(
                    adjusted_no, index, line["account_code"], line["side"],
                    line["amount_minor"], eid,
                    memo=line.get("memo"),
                    tax_period_key=line.get("tax_period_key") or None,
                    cf_category=line.get("cf_category") or None,
                    subject_label=line.get("subject_label") or None,
                    origin_id=line.get("origin_id") or None,
                    commit=False,
                )
                self.ledger.add_allocation(
                    eid, "POSTING", posting_id, line["amount_minor"],
                    rule_id="v1-runtime-sync", commit=False,
                )
            self.ledger.post_event(eid, adjusted_no, commit=False)

    def _target_event_for_voucher(self, voucher_no: str) -> str:
        row = self.ledger.db.execute(
            """SELECT e.event_id
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE p.voucher_no=? AND UPPER(v.status)='POSTED'
                  AND e.type<>'ADJUSTMENT'
                ORDER BY e.rowid LIMIT 1""",
            (str(voucher_no),),
        ).fetchone()
        if row:
            return str(row["event_id"] or "")
        for candidate in self.ledger.db.execute(
            """SELECT e.event_id, e.payload_json
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE UPPER(v.status)='POSTED' AND e.type<>'ADJUSTMENT'
                GROUP BY e.event_id"""
        ):
            try:
                payload = json.loads(candidate["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if str(payload.get("v1_voucher_no") or "") == str(voucher_no):
                return str(candidate["event_id"] or "")
        return ""
