#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import functools
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from contextlib import contextmanager
from calendar import monthrange
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from account_catalog import (
    account_index,
    enabled_account_codes,
    load_account_catalog,
    template_labels,
)
from invoice_validation import (
    InvoiceIdentityRegistry,
    REVENUE_CODES,
    build_confirmation_snapshot,
    find_invoice_mismatches,
    invoice_identity_key,
    invoice_keys_compatible,
    normalize_tax_id,
)

from legal_notice import (
    POLICY_EFFECTIVE_THROUGH,
    POLICY_PRESET_REVIEW_DATE,
    POLICY_SOURCES,
)
from tax_engine import (
    calculate_cit,
    calculate_small_scale_vat,
    cumulative_iit,
    parse_decimal_money,
    price_tax_split,
    resolve_tax_period,
    stamp_duty,
    supported_scope,
)


CASH_FLOW_CATEGORIES = {
    "operating_sales_receipt": "销售商品、提供劳务收到的现金",
    "operating_other_receipt": "收到其他与经营活动有关的现金",
    "operating_purchase_payment": "购买原材料、商品、接受劳务支付的现金",
    "operating_payroll_payment": "支付的职工薪酬",
    "operating_tax_payment": "支付的税费",
    "operating_other_payment": "支付其他与经营活动有关的现金",
    "investing_recovery_receipt": "收回投资收到的现金",
    "investing_income_receipt": "取得投资收益收到的现金",
    "investing_disposal_receipt": "处置非流动资产收回的现金净额",
    "investing_investment_payment": "投资支付的现金",
    "investing_asset_payment": "购建非流动资产支付的现金",
    "financing_borrowing_receipt": "取得借款收到的现金",
    "financing_capital_receipt": "吸收投资者投资收到的现金",
    "financing_principal_payment": "偿还借款本金支付的现金",
    "financing_interest_payment": "偿还借款利息支付的现金",
    "financing_distribution_payment": "分配利润支付的现金",
}

CASH_FLOW_RECEIPT_CATEGORIES = {
    key for key in CASH_FLOW_CATEGORIES if key.endswith("_receipt")
}
CASH_FLOW_PAYMENT_CATEGORIES = {
    key for key in CASH_FLOW_CATEGORIES if key.endswith("_payment")
}

SMALL_ENTERPRISE_STANDARD = "小企业会计准则"
ENTERPRISE_STANDARD = "企业会计准则"

STANDARD_CODE_SETS = {
    SMALL_ENTERPRISE_STANDARD: {
        "operating_revenue": {"5001", "5051"},
        "other_income": {"5111", "5301"},
        "profit_expense": {
            "5401", "5402", "5403", "5601", "5602", "5603", "5711", "5801",
        },
        "profit_subject": "3103 本年利润",
        "management_expense_subject": "5602 管理费用",
        "production_cost": {"4001", "4101"},
    },
    ENTERPRISE_STANDARD: {
        "operating_revenue": {"6001", "6051"},
        "other_income": {"6111", "6301"},
        "profit_expense": {
            "6401", "6402", "6403", "6601", "6602", "6603", "6701", "6711",
            "6801", "6901",
        },
        "profit_subject": "4103 本年利润",
        "management_expense_subject": "6602 管理费用",
        "production_cost": {"5001", "5101"},
    },
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return date.today().isoformat()


def _posting_request_fingerprint(entry: Dict[str, Any]) -> str:
    raw_invoice = dict(entry.get("invoice") or {})
    raw_invoice.pop("posting_request_id", None)
    raw_invoice.pop("posting_request_fingerprint", None)
    raw_invoice.pop("id", None)
    lines = [
        {key: value for key, value in dict(row).items() if key != "id"}
        for row in (entry.get("lines") or []) if isinstance(row, dict)
    ]
    body = {
        "voucher_date": str(entry.get("voucher_date") or ""),
        "voucher_no": str(entry.get("voucher_no") or ""),
        "invoice": raw_invoice,
        "lines": lines,
    }
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


SMALL_PURCHASE_CONTENT_CODES = {
    "1123", "1221",
    "1401", "1402", "1403", "1404", "1405", "1407", "1408", "1411",
    "1421", "1601", "1604", "1605", "1621", "1701", "1801", "1901",
    "5401", "5402", "5403", "5601", "5602", "5603", "5711",
}
ENTERPRISE_PURCHASE_CONTENT_CODES = {
    "1123", "1221",
    "1401", "1402", "1403", "1404", "1405", "1407", "1408", "1411",
    "1421", "1601", "1604", "1605", "1621", "1701", "1801", "1901",
    "6401", "6402", "6403", "6601", "6602", "6603", "6701", "6711",
    "6801", "6901",
}


def _money(value: Any) -> float:
    parsed = parse_decimal_money(value)
    return float(parsed) if parsed is not None else 0.0


def subject_code(subject: str) -> str:
    match = re.match(r"^\s*(\d{4})", str(subject or ""))
    return match.group(1) if match else ""


def _protected_voucher_signature(rows: Iterable[Dict[str, Any]]) -> tuple:
    """Economic and provenance signature that generic replacement must preserve."""
    out = []
    for row in sorted(rows, key=lambda item: int(item.get("line_no") or 0)):
        out.append((
            int(row.get("line_no") or 0),
            str(row.get("id") or ""),
            str(row.get("date") or "")[:10],
            str(row.get("period") or ""),
            str(row.get("status") or ""),
            str(row.get("source") or ""),
            str(row.get("subject_code") or subject_code(row.get("subject"))),
            str(row.get("subject") or "").strip(),
            str(row.get("tax_period_key") or ""),
            int(round(_money(row.get("tax_amount")) * 100)),
            int(round(_money(row.get("debit")) * 100)),
            int(round(_money(row.get("credit")) * 100)),
            str(row.get("invoice_code") or "").strip().upper(),
            str(row.get("invoice_no") or "").strip().upper(),
            str(row.get("posting_request_id") or "").strip(),
        ))
    return tuple(out)


def _month_index(period: str) -> int:
    try:
        year, month = str(period).split("-", 1)
        year_i, month_i = int(year), int(month)
        if len(year) != 4 or len(month) != 2 or not 1 <= month_i <= 12:
            raise ValueError
        return year_i * 12 + month_i - 1
    except (TypeError, ValueError):
        raise ValueError("期间应为 YYYY-MM 格式")


def _serialized_store_method(method):
    """Serialize a read-modify-write store operation across instances."""
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._immediate_transaction():
            return method(self, *args, **kwargs)
    return wrapped


def _period_end(period: str) -> str:
    year, month = map(int, str(period).split("-", 1))
    return f"{year:04d}-{month:02d}-{monthrange(year, month)[1]:02d}"


class FinanceDataStore:
    """Profile-isolated persistent ledger, invoice, tax, and settings store."""

    DATA_FILES = (
        "settings.json",
        "ledger.json",
        "invoices.json",
        "drafts.json",
        "tax_periods.json",
        "tax_adjustments.json",
        "stamp_duty.json",
        "opening_balances.json",
        "bank_transactions.json",
        "payroll.json",
        "fixed_assets.json",
        "posting_requests.json",
    )
    AUDIT_FILES = ("operation_log.json",)
    OPTIONAL_EMPTY_FILES = {"posting_requests.json"}
    DATABASE_FILE = "accounting.db"
    EVENT_LEDGER_FILE = "v2_ledger.db"
    UNPOSTED_STATUS = "已反过账"

    def __init__(self, data_dir: Path, profile_key: str, profile_label: str,
                 accounting_standard: str = ENTERPRISE_STANDARD):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.profile_key = profile_key
        self.profile_label = profile_label
        self.accounting_standard = (
            accounting_standard if profile_key == "enterprise" else "政府会计准则制度"
        )
        self.backup_dir = self.data_dir / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.database_path = self.data_dir / self.DATABASE_FILE
        self._db: Optional[sqlite3.Connection] = None
        self._document_listener = None
        self._document_listener_suspended = 0
        self.recovery_notice = ""
        self.last_sync_error = ""
        self.account_catalog = load_account_catalog()
        self._initialize_database()
        with self.suspend_document_listener():
            self._ensure_files()

    @property
    def is_enterprise(self) -> bool:
        return self.profile_key == "enterprise"

    def revenue_codes(self) -> set[str]:
        """Revenue and other-income account codes for this accounting standard."""
        codes = self.standard_code_set
        return set(codes.get("operating_revenue", set())) | set(
            codes.get("other_income", set())
        )

    def purchase_content_codes(self) -> set[str]:
        production = set(self.standard_code_set.get("production_cost", set()))
        if self.accounting_standard == SMALL_ENTERPRISE_STANDARD:
            return set(SMALL_PURCHASE_CONTENT_CODES) | production
        return set(ENTERPRISE_PURCHASE_CONTENT_CODES) | production

    @property
    def is_small_enterprise_standard(self) -> bool:
        return self.is_enterprise and self.accounting_standard == SMALL_ENTERPRISE_STANDARD

    @property
    def standard_code_set(self) -> Dict[str, Any]:
        return STANDARD_CODE_SETS.get(
            self.accounting_standard,
            STANDARD_CODE_SETS[ENTERPRISE_STANDARD],
        )

    @property
    def management_expense_subject(self) -> str:
        return str(self.standard_code_set["management_expense_subject"])

    @property
    def profit_subject(self) -> str:
        return str(self.standard_code_set["profit_subject"])

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.json"

    @property
    def invoices_path(self) -> Path:
        return self.data_dir / "invoices.json"

    @property
    def drafts_path(self) -> Path:
        return self.data_dir / "drafts.json"

    @property
    def tax_periods_path(self) -> Path:
        return self.data_dir / "tax_periods.json"

    @property
    def tax_adjustments_path(self) -> Path:
        return self.data_dir / "tax_adjustments.json"

    @property
    def stamp_duty_path(self) -> Path:
        return self.data_dir / "stamp_duty.json"

    @property
    def opening_balances_path(self) -> Path:
        return self.data_dir / "opening_balances.json"

    @property
    def bank_transactions_path(self) -> Path:
        return self.data_dir / "bank_transactions.json"

    @property
    def payroll_path(self) -> Path:
        return self.data_dir / "payroll.json"

    @property
    def fixed_assets_path(self) -> Path:
        return self.data_dir / "fixed_assets.json"

    def default_settings(self) -> Dict[str, Any]:
        enterprise = self.is_enterprise
        return {
            "company": {
                "name": "",
                "credit_code": "",
                "taxpayer_type": "小规模纳税人" if enterprise else "非企业单位",
                "industry": "商务服务业" if enterprise else "",
                "legal_representative": "",
                "finance_contact": "",
                "phone": "",
                "registered_address": "",
                "bank_name": "",
                "bank_account": "",
                "currency": "人民币",
            },
            "tax": {
                "vat_filing_frequency": "按季",
                "vat_rate": 0.01 if enterprise else 0.0,
                "vat_monthly_exemption_threshold": 100000.0 if enterprise else 0.0,
                "vat_quarterly_exemption_threshold": 300000.0 if enterprise else 0.0,
                "surcharge_rate": 0.06 if enterprise else 0.0,
                "cit_filing_frequency": "按季",
                "stamp_duty_filing_frequency": "按季",
                "cit_rate": 0.05 if enterprise else 0.0,
                "cit_taxable_income_limit": 3000000.0 if enterprise else 0.0,
                "cit_employee_limit": 300 if enterprise else 0,
                "cit_asset_limit": 50000000.0 if enterprise else 0.0,
                "average_employees": 1 if enterprise else 0,
                "average_assets": 0.0,
                "restricted_industry": False,
                "small_low_profit": bool(enterprise),
                "invoice_required": bool(enterprise),
                "input_vat_deductible": False,
                "default_price_tax_mode": "含税",
                "iit_monthly_deduction": 5000.0 if enterprise else 0.0,
                "stamp_duty_relief_rate": 0.5 if enterprise else 1.0,
                "policy_reference_date": POLICY_PRESET_REVIEW_DATE,
                "policy_effective_through": POLICY_EFFECTIVE_THROUGH,
            },
            "accounting": {
                "standard": self.accounting_standard,
                "account_template": "服务业" if enterprise else "完整66科目",
                "fiscal_year_start": "01-01",
                "opening_date": "",
                "default_cash_subject": "1002 银行存款" if enterprise else "1002 银行存款",
                "default_payable_subject": "2202 应付账款" if enterprise else "2302 应付账款",
                "auto_backup": True,
            },
            "export": {
                "default_dir": "exports",
                "include_policy_basis": True,
            },
            "policy_sources": POLICY_SOURCES,
            "updated_at": _now(),
        }

    def _ensure_files(self):
        if not self.settings_path.exists():
            stored_settings = self._read_database_document("settings.json")
            if stored_settings is not None:
                self._write_json_mirror(self.settings_path, stored_settings)
            else:
                self._write_json(self.settings_path, self.default_settings())
        defaults = {
            self.ledger_path: [],
            self.invoices_path: [],
            self.drafts_path: [],
            self.tax_periods_path: {},
            self.tax_adjustments_path: [],
            self.stamp_duty_path: [],
            self.opening_balances_path: [],
            self.bank_transactions_path: [],
            self.payroll_path: [],
            self.fixed_assets_path: [],
            self.data_dir / "operation_log.json": [],
        }
        for path, payload in defaults.items():
            if self._read_database_document(path.name) is None and not path.exists():
                self._write_json(path, payload)
            else:
                self._read_json(path, payload)

    def _connect_database(self, path: Optional[Path] = None) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(path or self.database_path), timeout=30, check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA wal_autocheckpoint=1000")
        return connection

    @staticmethod
    def _database_integrity(connection: sqlite3.Connection) -> List[str]:
        return [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]

    def _initialize_database(self):
        """Open the SQLite vault and migrate readable legacy JSON documents."""
        try:
            self._db = self._connect_database()
            integrity = self._database_integrity(self._db)
            if integrity != ["ok"]:
                raise sqlite3.DatabaseError("；".join(integrity[:5]))
        except sqlite3.DatabaseError as exc:
            self._quarantine_database(exc)
            self._db = self._connect_database()

        with self._db:
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    name TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS posting_requests (
                    request_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    voucher_no TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._db.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_version', '1')"
            )
            self._db.execute(
                "INSERT OR IGNORE INTO metadata(key, value) "
                "VALUES('v1_document_revision', '0')"
            )
            # Operation logs are an append-only signed file stream owned by
            # AuditLogger. Older builds mirrored it into SQLite, which could
            # resurrect a stale list during repair and erase signed entries.
            legacy_audit = self._db.execute(
                "SELECT payload FROM documents "
                "WHERE name='operation_log.json'"
            ).fetchone()
            if legacy_audit:
                try:
                    legacy_payload = json.loads(legacy_audit["payload"])
                except (TypeError, json.JSONDecodeError):
                    legacy_payload = None
                if isinstance(legacy_payload, list) and legacy_payload:
                    archive = (
                        self.data_dir / "operation_log.legacy-sqlite.json"
                    )
                    archived_ok = False
                    try:
                        if archive.exists():
                            existing_legacy = json.loads(
                                archive.read_text(encoding="utf-8")
                            )
                            archived_ok = existing_legacy == legacy_payload
                        else:
                            self._write_json_mirror(archive, legacy_payload)
                            archived_ok = json.loads(
                                archive.read_text(encoding="utf-8")
                            ) == legacy_payload
                    except (OSError, json.JSONDecodeError):
                        archived_ok = False
                    if archived_ok:
                        self._db.execute(
                            "DELETE FROM documents "
                            "WHERE name = 'operation_log.json'"
                        )
                    else:
                        self.recovery_notice = (
                            "检测到旧版SQLite操作日志，但归档核验失败；"
                            "已保留原副本等待人工处理"
                        )
            else:
                self._db.execute(
                    "DELETE FROM documents WHERE name = 'operation_log.json'"
                )

        for name in self.DATA_FILES:
            path = self.data_dir / name
            if self._read_database_document(name) is not None or not path.exists():
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    payload = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            self._write_database_document(name, payload)
        requests_payload = self._read_database_document(
            "posting_requests.json"
        )
        if isinstance(requests_payload, dict):
            with self._db:
                for request_id, meta in requests_payload.items():
                    if not isinstance(meta, dict):
                        continue
                    kind = str(meta.get("kind") or "")
                    fingerprint = str(meta.get("fingerprint") or "")
                    voucher_no = str(meta.get("voucher_no") or "")
                    created_at = str(meta.get("created_at") or "")
                    if not (
                        kind in {"invoice", "voucher"}
                        and fingerprint
                        and voucher_no
                    ):
                        continue
                    self._db.execute(
                        """INSERT OR IGNORE INTO posting_requests(
                               request_id, kind, fingerprint, voucher_no, created_at)
                           VALUES(?,?,?,?,?)""",
                        (
                            str(request_id), kind, fingerprint,
                            voucher_no, created_at or _now(),
                        ),
                    )

    def _quarantine_database(self, error: Exception):
        if self._db is not None:
            try:
                self._db.close()
            except sqlite3.Error:
                pass
            self._db = None
        if self.database_path.exists():
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            quarantine = self.data_dir / f"accounting-corrupt-{timestamp}.db"
            self.database_path.replace(quarantine)
            self.recovery_notice = (
                f"检测到账套数据库异常，已隔离为 {quarantine.name}，"
                "并从可读数据镜像重建。"
            )
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.database_path}{suffix}")
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
        if not self.recovery_notice:
            self.recovery_notice = f"账套数据库已重新初始化：{error}"

    def _read_database_document(self, name: str) -> Optional[Any]:
        if self._db is None or name not in self.DATA_FILES:
            return None
        try:
            row = self._db.execute(
                "SELECT payload, checksum FROM documents WHERE name = ?", (name,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        payload_text, checksum = row
        actual = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
        if actual != checksum:
            raise ValueError(f"账套数据校验失败：{name}")
        return json.loads(payload_text)

    def _write_database_document(self, name: str, payload: Any):
        if self._db is None or name not in self.DATA_FILES:
            return
        payload_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        checksum = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
        with self._db:
            self._db.execute(
                """
                INSERT INTO documents(name, payload, checksum, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    payload=excluded.payload,
                    checksum=excluded.checksum,
                    updated_at=excluded.updated_at
                """,
                (name, payload_text, checksum, _now()),
            )
            self._db.execute(
                "UPDATE metadata SET value=CAST(value AS INTEGER)+1 "
                "WHERE key='v1_document_revision'"
            )

    @staticmethod
    def _write_json_mirror(path: Path, payload: Any):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.tmp")
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)

    def _read_json(self, path: Path, default: Any) -> Any:
        with self._lock:
            database_payload = self._read_database_document(path.name)
            if database_payload is not None:
                try:
                    if not path.exists():
                        self._write_json_mirror(path, database_payload)
                    else:
                        with open(path, encoding="utf-8") as handle:
                            json.load(handle)
                except (OSError, json.JSONDecodeError):
                    self._write_json_mirror(path, database_payload)
                    self.recovery_notice = (
                        f"已从SQLite账套修复损坏的数据镜像：{path.name}"
                    )
                return database_payload
            if not path.exists():
                return default
            try:
                with open(path, encoding="utf-8") as handle:
                    payload = json.load(handle)
                self._write_database_document(path.name, payload)
                return payload
            except (OSError, json.JSONDecodeError):
                return default

    def _write_json(self, path: Path, payload: Any):
        if path.name not in self.DATA_FILES:
            # operation_log.json is owned by the signed AuditLogger stream,
            # never by the generic accounting document vault.
            self._write_json_mirror(path, payload)
            return
        self._write_json_documents({path: payload})

    def _write_json_documents(
        self, documents: Dict[Path, Any], *, advance_revision: bool = True,
    ):
        """Commit related accounting documents in one SQLite transaction."""
        with self._lock:
            needs_sync = advance_revision and not self._document_listener_suspended and (
                self._document_listener is not None or (self.data_dir / self.EVENT_LEDGER_FILE).exists()
            )
            encoded = {}
            for path, payload in documents.items():
                if path.name not in self.DATA_FILES:
                    raise ValueError(f"不支持的账套数据文件：{path.name}")
                payload_text = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                )
                encoded[path] = (
                    payload_text,
                    hashlib.sha256(payload_text.encode("utf-8")).hexdigest(),
                )

            written_revision = None
            if self._db is not None:
                with self._db:
                    if not self._db.in_transaction:
                        self._db.execute("BEGIN IMMEDIATE")
                    for path, (payload_text, checksum) in encoded.items():
                        if path.name == "ledger.json" and advance_revision:
                            previous = self._read_database_document(path.name) or []
                            retained = {r["voucher_no"] for r in documents[path]}
                            removed = {r["voucher_no"]: r.get("ledger_event_id", "")
                                       for r in previous if r["voucher_no"] not in retained}
                            self._db.executemany(
                                "INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                                [("removed_voucher:"+no, eid) for no, eid in removed.items()],
                            )
                        if path.name == "posting_requests.json" and not advance_revision:
                            for rid, meta in documents[path].items():
                                if meta.get("kind") not in {"invoice", "voucher"} or not meta.get("fingerprint"):
                                    raise ValueError("投影的入账请求缺少类型或指纹")
                                self._db.execute(
                                    """INSERT INTO posting_requests VALUES(?,?,?,?,?)
                                       ON CONFLICT(request_id) DO UPDATE SET voucher_no=excluded.voucher_no
                                       WHERE fingerprint=excluded.fingerprint AND kind=excluded.kind""",
                                    (rid, meta["kind"], meta["fingerprint"], meta["voucher_no"], meta["created_at"]))
                                if not self._db.execute("SELECT changes()").fetchone()[0]:
                                    raise ValueError("投影的入账请求与本地历史冲突")
                        self._db.execute(
                            """
                            INSERT INTO documents(name, payload, checksum, updated_at)
                            VALUES(?, ?, ?, ?)
                            ON CONFLICT(name) DO UPDATE SET
                                payload=excluded.payload,
                                checksum=excluded.checksum,
                                updated_at=excluded.updated_at
                            """,
                            (path.name, payload_text, checksum, _now()),
                        )
                    if needs_sync:
                        self._db.execute(
                            "INSERT OR REPLACE INTO metadata(key, value) "
                            "VALUES('v2_sync_pending','1')"
                        )
                    if not advance_revision:
                        self._db.execute("UPDATE metadata SET value='0' WHERE key='v2_sync_pending'")
                    if advance_revision and not self._document_listener_suspended:
                        self._db.execute(
                            "INSERT OR IGNORE INTO metadata(key,value) "
                            "VALUES('v1_document_revision','0')"
                        )
                        self._db.execute(
                            "UPDATE metadata SET value=CAST(value AS INTEGER)+1 "
                            "WHERE key='v1_document_revision'"
                        )
                    row = self._db.execute(
                        "SELECT value FROM metadata "
                        "WHERE key='v1_document_revision'"
                    ).fetchone()
                    written_revision = int(row[0]) if row else 0

            mirror_errors = []
            for path, payload in documents.items():
                try:
                    self._write_json_mirror(path, payload)
                except OSError as exc:
                    mirror_errors.append(f"{path.name}: {exc}")
            if mirror_errors:
                self.recovery_notice = (
                    "账套已写入SQLite，但部分JSON镜像稍后需要自动修复："
                    + "；".join(mirror_errors)
                )
            try:
                self._notify_document_listener(
                    [path.name for path in documents]
                )
                self.last_sync_error = ""
            except Exception as exc:
                # The accounting transaction is already committed.  Never let
                # a projection/listener failure look like a rolled-back write.
                self.last_sync_error = str(exc)
                self.recovery_notice = (
                    "账套已提交，但下游同步失败，需要稍后重试：" + str(exc)
                )
                if needs_sync:
                    self._set_sync_pending(True)

    def _clear_sync_pending_if_revision(self, expected_revision: int) -> bool:
        """Clear pending only when no newer V1 document commit landed."""
        if self._db is None:
            return False
        try:
            cursor = self._db.execute(
                """UPDATE metadata SET value='0'
                    WHERE key='v2_sync_pending'
                      AND CAST(COALESCE(
                            (SELECT value FROM metadata
                              WHERE key='v1_document_revision'), '0')
                          AS INTEGER)=?""",
                (int(expected_revision),),
            )
            self._db.commit()
            return cursor.rowcount == 1
        except sqlite3.Error:
            try:
                self._db.rollback()
            except sqlite3.Error:
                pass
            return False

    def _set_sync_pending(self, pending: bool, *, commit: bool = True) -> None:
        if self._db is None:
            return
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('v2_sync_pending', ?)",
                ("1" if pending else "0",),
            )
            if commit:
                self._db.commit()
        except sqlite3.Error:
            try:
                self._db.rollback()
            except sqlite3.Error:
                pass

    def has_pending_v2_sync(self) -> bool:
        if self._db is None:
            return False
        row = self._db.execute(
            "SELECT value FROM metadata WHERE key='v2_sync_pending'"
        ).fetchone()
        return bool(row and str(row[0]) == "1")

    def document_revision(self) -> int:
        if self._db is None:
            return 0
        row = self._db.execute(
            "SELECT value FROM metadata "
            "WHERE key='v1_document_revision'"
        ).fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    @contextmanager
    def _immediate_transaction(self):
        """Serialize a read-modify-write operation across store instances."""
        with self._lock:
            if self._db is None:
                yield
                return
            started = False
            try:
                if not self._db.in_transaction:
                    self._db.execute("BEGIN IMMEDIATE")
                    started = True
                yield
            except Exception:
                if self._db.in_transaction:
                    self._db.rollback()
                raise
            finally:
                if started and self._db.in_transaction:
                    self._db.rollback()

    def set_document_listener(self, listener):
        """Register a post-commit observer used by the v2 ledger bridge."""
        with self._lock:
            self._document_listener = listener

    def _notify_document_listener(self, names: List[str]):
        if self._document_listener_suspended or self._document_listener is None:
            return None
        return self._document_listener(list(names))

    @contextmanager
    def suspend_document_listener(self):
        """Temporarily suppress external sync observers during atomic updates."""
        with self._lock:
            self._document_listener_suspended += 1
            try:
                yield
            finally:
                self._document_listener_suspended -= 1

    def replace_documents_from_ledger(
        self,
        documents: Dict[str, Any],
        *,
        expected_revision: Optional[int] = None,
    ) -> bool:
        """Replace projected documents without recursively triggering the bridge."""
        with self._immediate_transaction():
            self._document_listener_suspended += 1
            try:
                if (
                    expected_revision is not None
                    and self.document_revision() != int(expected_revision)
                ):
                    return False
                staged = {}
                for name, payload in documents.items():
                    if name not in self.DATA_FILES:
                        continue
                    staged[self.data_dir / name] = payload
                if staged:
                    self._write_json_documents(
                        staged, advance_revision=False
                    )
                return True
            finally:
                self._document_listener_suspended -= 1

    def get_settings(self) -> Dict[str, Any]:
        stored = self._read_json(self.settings_path, {})
        merged = self.default_settings()
        for section, value in stored.items():
            if isinstance(value, dict) and isinstance(merged.get(section), dict):
                merged[section].update(value)
            else:
                merged[section] = value
        export = merged.setdefault("export", {})
        export["default_dir"] = self._portable_export_dir_value(
            export.get("default_dir")
        )
        self._enforce_fixed_scope(merged)
        # Policy sources are maintained with the release, while tax parameters
        # remain editable per account set.
        merged["policy_sources"] = [dict(source) for source in POLICY_SOURCES]
        return merged

    def _enforce_fixed_scope(self, settings: Dict[str, Any]):
        """Keep product-scope choices out of per-company configuration."""
        if not self.is_enterprise:
            return
        company = dict(settings.get("company", {}))
        company["name"] = str(company.get("name", "")).strip()
        company["credit_code"] = "".join(
            str(company.get("credit_code", "")).upper().split()
        )
        company["taxpayer_type"] = "小规模纳税人"
        company["currency"] = "人民币"
        settings["company"] = company

        tax = dict(settings.get("tax", {}))
        tax["small_low_profit"] = True
        tax["invoice_required"] = True
        tax["input_vat_deductible"] = False
        settings["tax"] = tax

        accounting = dict(settings.get("accounting", {}))
        accounting["standard"] = self.accounting_standard
        accounting["fiscal_year_start"] = "01-01"
        accounting["auto_backup"] = True
        settings["accounting"] = accounting

    def enabled_account_codes(self) -> List[str]:
        template = str(
            self.get_settings().get("accounting", {}).get("account_template", "服务业")
        )
        return enabled_account_codes(template, self.account_catalog)

    def enabled_accounts(self) -> List[Dict[str, Any]]:
        enabled = set(self.enabled_account_codes())
        return [
            dict(account) for account in self.account_catalog.get("accounts", [])
            if str(account.get("code", "")) in enabled
        ]

    def all_accounts(self) -> List[Dict[str, Any]]:
        return [dict(account) for account in self.account_catalog.get("accounts", [])]

    @_serialized_store_method
    def save_settings(self, settings: Dict[str, Any]):
        settings = dict(settings)
        self._enforce_fixed_scope(settings)
        accounting = dict(settings.get("accounting", {}))
        accounting["standard"] = self.accounting_standard
        opening_date = str(accounting.get("opening_date", "")).strip()
        if opening_date:
            try:
                opening_period = datetime.strptime(opening_date, "%Y-%m-%d").strftime("%Y-%m")
            except ValueError:
                raise ValueError("开账日期应为 YYYY-MM-DD 格式，例如 2026-01-01")
            existing_periods = {
                str(row.get("period", ""))
                for row in self.list_vouchers(include_unposted=True)
                if len(str(row.get("period", ""))) == 7
            }
            existing_periods.update(
                str(row.get("invoice_date", ""))[:7]
                for row in self.list_invoices()
                if len(str(row.get("invoice_date", ""))) >= 7
            )
            existing_periods.update(
                str(row.get("period", ""))
                for row in self.list_opening_balances()
                if len(str(row.get("period", ""))) == 7
            )
            earlier = sorted(
                period for period in existing_periods
                if _month_index(period) < _month_index(opening_period)
            )
            if earlier:
                raise ValueError(
                    f"开账日期不能晚于现有最早数据期间 {earlier[0]}，请先核对历史账套"
                )
        accounting["opening_date"] = opening_date
        account_template = str(accounting.get("account_template", "服务业")).strip()
        if account_template not in template_labels(self.account_catalog):
            raise ValueError("科目启用模板无效，请选择服务业、商贸业等内置模板")
        accounting["account_template"] = account_template
        settings["accounting"] = accounting
        tax = dict(settings.get("tax", {}))
        for key in ("vat_rate", "surcharge_rate", "cit_rate"):
            try:
                value = float(tax.get(key, 0) or 0)
            except (TypeError, ValueError):
                raise ValueError(f"税务参数 {key} 必须是数字")
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"税务参数 {key} 应在0%至100%之间")
            tax[key] = value
        for key in (
            "vat_monthly_exemption_threshold", "vat_quarterly_exemption_threshold",
            "cit_taxable_income_limit", "cit_asset_limit", "average_assets",
            "iit_monthly_deduction",
        ):
            try:
                value = float(tax.get(key, 0) or 0)
            except (TypeError, ValueError):
                raise ValueError(f"税务参数 {key} 必须是数字")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"税务参数 {key} 不能小于0")
            tax[key] = value
        try:
            employee_limit = int(tax.get("cit_employee_limit", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("小型微利企业从业人数上限必须是整数")
        if employee_limit < 0:
            raise ValueError("小型微利企业从业人数上限不能小于0")
        tax["cit_employee_limit"] = employee_limit
        try:
            average_employees = int(tax.get("average_employees", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("全年季度平均从业人数必须是整数")
        if average_employees < 0:
            raise ValueError("全年季度平均从业人数不能小于0")
        tax["average_employees"] = average_employees
        try:
            stamp_relief = float(tax.get("stamp_duty_relief_rate", 0.5) or 0)
        except (TypeError, ValueError):
            raise ValueError("印花税减征系数必须是数字")
        if not math.isfinite(stamp_relief) or not 0 <= stamp_relief <= 1:
            raise ValueError("印花税减征系数应在0%至100%之间")
        tax["stamp_duty_relief_rate"] = stamp_relief
        price_tax_mode = str(tax.get("default_price_tax_mode", "含税")).strip()
        if price_tax_mode not in {"含税", "不含税"}:
            raise ValueError("默认价税口径只能选择“含税”或“不含税”")
        tax["default_price_tax_mode"] = price_tax_mode
        for key, label in (
            ("vat_filing_frequency", "增值税申报频率"),
            ("cit_filing_frequency", "企业所得税预缴频率"),
            ("stamp_duty_filing_frequency", "印花税申报频率"),
        ):
            value = str(tax.get(key, "按季")).strip()
            if value not in {"按月", "按季"}:
                raise ValueError(f"{label}只能选择按月或按季")
            tax[key] = value
        for key, label in (
            ("policy_reference_date", "政策参数复核日"),
            ("policy_effective_through", "优惠政策截止日"),
        ):
            value = str(tax.get(key, "")).strip()
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"{label}应为 YYYY-MM-DD 格式")
            tax[key] = value
        settings["tax"] = tax
        export = dict(settings.get("export", {}))
        export["default_dir"] = self._portable_export_dir_value(
            export.get("default_dir")
        )
        settings["export"] = export
        settings["policy_sources"] = POLICY_SOURCES
        settings["updated_at"] = _now()
        self._write_json(self.settings_path, settings)

    def _portable_export_dir_value(self, value: Any) -> str:
        """Migrate the old generated absolute default without changing custom paths."""
        text = str(value or "exports").strip() or "exports"
        path = Path(text).expanduser()
        expected_tail = ("data", self.data_dir.name, "exports")
        generated_default = self.data_dir / "exports"
        if path.is_absolute() and (
            path == generated_default or tuple(path.parts[-3:]) == expected_tail
        ):
            return "exports"
        return text

    def resolve_export_dir(self, value: Any = None) -> Path:
        path = Path(self._portable_export_dir_value(value)).expanduser()
        return path if path.is_absolute() else self.data_dir / path

    def list_vouchers(self, source: Optional[str] = None,
                      include_unposted: bool = False) -> List[Dict[str, Any]]:
        records = self._read_json(self.ledger_path, [])
        if not include_unposted:
            records = [
                record for record in records
                if record.get("status") != self.UNPOSTED_STATUS
            ]
        if source:
            records = [record for record in records if record.get("source") == source]
        return [dict(record) for record in records]

    def _assert_period_editable(self, period: str):
        _month_index(period)
        opening_date = str(
            self.get_settings().get("accounting", {}).get("opening_date", "")
        ).strip()
        if opening_date:
            try:
                opening_period = datetime.strptime(opening_date, "%Y-%m-%d").strftime("%Y-%m")
            except ValueError:
                opening_period = ""
            if opening_period and _month_index(period) < _month_index(opening_period):
                raise ValueError(
                    f"期间 {period} 早于开账日期 {opening_date}，不能录入或修改数据"
                )
        status = self.get_tax_periods().get(str(period), {}).get("status", "")
        if status == "已归档":
            raise ValueError(f"期间 {period} 已归档，历史申报数据已锁定，不能修改")

    def next_voucher_no(self, voucher_date: Optional[str] = None) -> str:
        voucher_date = voucher_date or _today()
        period = voucher_date[:7].replace("-", "")
        prefix = f"{period}-"
        numbers = [int(suffix) for (key,) in self._db.execute(
            "SELECT key FROM metadata WHERE key GLOB ?", ("removed_voucher:"+prefix+"*",))
            for suffix in [key.rsplit("-", 1)[-1]] if suffix.isdigit()]
        for record in self.list_vouchers(include_unposted=True):
            value = str(record.get("voucher_no", ""))
            if value.startswith(prefix):
                try:
                    numbers.append(int(value.rsplit("-", 1)[1]))
                except (IndexError, ValueError):
                    pass
        return f"{prefix}{max(numbers, default=0) + 1:04d}"

    def _normalize_voucher_lines(self, lines: Iterable[Dict[str, Any]],
                                 voucher_no: str,
                                 voucher_date: str) -> List[Dict[str, Any]]:
        try:
            datetime.strptime(voucher_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("凭证日期应为 YYYY-MM-DD 格式") from exc
        voucher_period = voucher_date[:7]
        normalized_lines = []
        for line_no, raw in enumerate(lines, start=1):
            line = dict(raw)
            subject = str(line.get("科目", line.get("subject", ""))).strip()
            if not subject:
                raise ValueError("凭证科目不能为空")
            derived_code = subject_code(subject)
            explicit_code = str(line.get("subject_code") or "").strip()
            if derived_code and explicit_code and explicit_code != derived_code:
                raise ValueError(
                    f"凭证科目编码与科目名称不一致：{explicit_code} ≠ {derived_code}"
                )
            debit = _money(line.get("借方", line.get("debit", 0)))
            credit = _money(line.get("贷方", line.get("credit", 0)))
            supplied_amount = _money(line.get("金额", line.get("amount", 0)))
            amount = debit or credit or supplied_amount
            if not debit and not credit:
                direction = line.get("方向", line.get("direction", "借方"))
                if direction not in {"借方", "贷方"}:
                    raise ValueError(f"凭证方向非法：{direction!r}")
                debit = amount if direction == "借方" else 0.0
                credit = amount if direction == "贷方" else 0.0
            if debit and credit:
                raise ValueError("同一凭证分录不能同时填写借方和贷方")
            if (not debit and not credit) or (
                supplied_amount and int(round(supplied_amount * 100))
                != int(round((debit or credit) * 100))
            ):
                raise ValueError("凭证分录金额与借贷方向不一致")
            if amount <= 0:
                raise ValueError("凭证金额必须大于0")
            if not re.fullmatch(r"[0-9]{4}", explicit_code or derived_code):
                raise ValueError("凭证科目必须包含有效会计科目编码")
            supplied_date = str(line.get("date") or line.get("日期") or "").strip()
            supplied_period = str(line.get("period") or "").strip()
            if supplied_date and supplied_date != voucher_date:
                raise ValueError("凭证行日期必须与凭证日期一致")
            if supplied_period and supplied_period != voucher_period:
                raise ValueError("凭证行期间必须与凭证日期期间一致")
            normalized_lines.append({
                "id": line.get("id") or uuid.uuid4().hex,
                "voucher_no": voucher_no,
                "line_no": line_no,
                "date": voucher_date,
                "period": voucher_period,
                "description": str(line.get("摘要", line.get("description", ""))).strip(),
                "subject": subject,
                "subject_code": explicit_code or derived_code,
                "debit": debit,
                "credit": credit,
                "amount": amount,
                "direction": "借方" if debit else "贷方",
                "status": str(line.get("状态", line.get("status", "已记账"))),
                "source": str(line.get("source", "manual")),
                "invoice_no": str(line.get("invoice_no", "")),
                "invoice_code": str(line.get("invoice_code", "")),
                "counterparty": str(line.get("counterparty", "")),
                "tax_amount": _money(line.get("tax_amount", 0)),
                "tax_period_key": str(line.get("tax_period_key", "")),
                "attachment": str(line.get("attachment", line.get("file_path", ""))),
                "cash_flow_category": str(line.get("cash_flow_category", "")),
                "posting_request_id": str(line.get("posting_request_id", "")),
                "created_at": str(line.get("created_at") or _now()),
            })
        if len(normalized_lines) < 2:
            raise ValueError("一张凭证至少需要两条借贷分录")
        statuses = {str(item.get("status") or "") for item in normalized_lines}
        if len(statuses) != 1 or "" in statuses:
            raise ValueError("同一凭证的分录状态必须一致且非空")
        if statuses - {"已记账", "已反过账"}:
            raise ValueError(
                "凭证分录状态非法：" + "、".join(sorted(statuses))
            )
        debit_cents = sum(int(round(_money(line["debit"]) * 100)) for line in normalized_lines)
        credit_cents = sum(int(round(_money(line["credit"]) * 100)) for line in normalized_lines)
        debit_total = debit_cents / 100
        credit_total = credit_cents / 100
        if debit_cents != credit_cents:
            raise ValueError(
                f"凭证借贷不平衡：借方{debit_total:.2f}，贷方{credit_total:.2f}"
            )
        return normalized_lines

    def add_voucher_lines(
        self,
        lines: Iterable[Dict[str, Any]],
        voucher_no: Optional[str] = None,
        voucher_date: Optional[str] = None,
        *,
        request_id: str = "",
        request_fingerprint: str = "",
    ) -> List[Dict[str, Any]]:
        voucher_date = voucher_date or _today()
        raw_lines = [dict(line) for line in lines]
        with self._immediate_transaction():
            self._assert_period_editable(voucher_date[:7])
            ledger = self.list_vouchers(include_unposted=True)
            requests_path = self.data_dir / "posting_requests.json"
            requests = self._read_json(requests_path, {})
            if not isinstance(requests, dict):
                raise ValueError("入账请求登记表损坏，不能安全重试")
            request_id = str(request_id or "").strip()
            if request_id:
                db_request = self._db.execute(
                    "SELECT kind, fingerprint, voucher_no, created_at "
                    "FROM posting_requests WHERE request_id=?",
                    (request_id,),
                ).fetchone() if self._db is not None else None
                if db_request is not None and request_id not in requests:
                    requests[request_id] = {
                        "kind": str(db_request["kind"]),
                        "fingerprint": str(db_request["fingerprint"]),
                        "voucher_no": str(db_request["voucher_no"]),
                        "created_at": str(db_request["created_at"]),
                    }
                conflicting_lines = [
                    str(line.get("posting_request_id") or "").strip()
                    for line in raw_lines
                    if str(line.get("posting_request_id") or "").strip()
                    and str(line.get("posting_request_id") or "").strip()
                    != request_id
                ]
                if conflicting_lines:
                    raise ValueError("凭证分录的入账请求身份不一致")
                if not request_fingerprint:
                    request_fingerprint = hashlib.sha256(
                        json.dumps(
                            {
                                "voucher_date": voucher_date,
                                "voucher_no": str(voucher_no or ""),
                                "lines": raw_lines,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                            default=str,
                        ).encode("utf-8")
                    ).hexdigest()
                previous = requests.get(request_id)
                if isinstance(previous, dict):
                    if previous.get("kind") != "voucher":
                        raise ValueError("同一入账请求已用于有票凭证，不能改为无票提交")
                    if str(previous.get("fingerprint") or "") != request_fingerprint:
                        raise ValueError(
                            "同一入账请求重试时凭证内容不一致，已拒绝重复提交"
                        )
                    previous_voucher = str(previous.get("voucher_no") or "")
                    previous_lines = [
                        dict(row) for row in ledger
                        if str(row.get("voucher_no") or "") == previous_voucher
                    ]
                    if len(previous_lines) < 2:
                        raise ValueError(
                            "入账请求登记存在但凭证分录缺失，请先执行数据修复"
                        )
                    if any(line.get("status") != self.UNPOSTED_STATUS for line in previous_lines):
                        return previous_lines
                if any(
                    str(invoice.get("posting_request_id") or "").strip()
                    == request_id
                    for invoice in self.list_invoices()
                ):
                    raise ValueError(
                        "同一入账请求已用于有票凭证，不能改为无票提交"
                    )
            voucher_no = voucher_no or self.next_voucher_no(voucher_date)
            if self._db.execute("SELECT 1 FROM metadata WHERE key=?", ("removed_voucher:"+voucher_no,)).fetchone() or any(
                str(row.get("voucher_no", "")) == str(voucher_no)
                for row in ledger
            ):
                raise ValueError(f"凭证号 {voucher_no} 已存在，不能重复使用")
            added = self._normalize_voucher_lines(raw_lines, voucher_no, voucher_date)
            if request_id:
                for line in added:
                    line["posting_request_id"] = request_id
            ledger.extend(added)
            if request_id:
                requests[request_id] = {
                    "history": [*previous.get("history", []), previous_voucher] if previous else [],
                    "kind": "voucher",
                    "voucher_date": voucher_date,
                    "voucher_no": voucher_no,
                    "fingerprint": request_fingerprint,
                    "created_at": _now(),
                }
                if self._db is not None:
                    self._db.execute(
                        """INSERT INTO posting_requests(
                               request_id, kind, fingerprint, voucher_no, created_at
                           ) VALUES(?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET
                             voucher_no=excluded.voucher_no,created_at=excluded.created_at
                             WHERE kind=excluded.kind AND fingerprint=excluded.fingerprint""",
                        (
                            request_id, "voucher", request_fingerprint,
                            voucher_no, requests[request_id]["created_at"],
                        ),
                    )
                self._write_json_documents({
                    self.ledger_path: ledger,
                    requests_path: requests,
                })
            else:
                self._write_json(self.ledger_path, ledger)
            return added

    def post_invoice_vouchers(
        self, entries: Iterable[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Atomically add one or more voucher groups and their invoice records."""
        with self._immediate_transaction():
            ledger = self.list_vouchers(include_unposted=True)
            invoices = self.list_invoices()
            invoice_registry = InvoiceIdentityRegistry(invoices)
            voucher_invoice_registry = InvoiceIdentityRegistry(
                row for row in ledger
                if str(row.get("status") or "") != self.UNPOSTED_STATUS
            )
            sequence_by_period: Dict[str, int] = {}
            for record in ledger:
                voucher_no = str(record.get("voucher_no", ""))
                period = str(record.get("date", ""))[:7].replace("-", "")
                prefix = f"{period}-"
                if not voucher_no.startswith(prefix):
                    continue
                try:
                    sequence_by_period[period] = max(
                        sequence_by_period.get(period, 0),
                        int(voucher_no.rsplit("-", 1)[1]),
                    )
                except (IndexError, ValueError):
                    continue

            results = []
            existing_by_id = {
                str(record.get("id") or ""): record
                for record in invoices
                if str(record.get("id") or "")
            }
            used_voucher_numbers = {
                str(record.get("voucher_no") or "")
                for record in ledger
                if str(record.get("voucher_no") or "")
            }
            used_voucher_numbers.update(r[0].split(":", 1)[1] for r in self._db.execute(
                "SELECT key FROM metadata WHERE key GLOB 'removed_voucher:*'"))
            posting_requests = {
                str(record.get("posting_request_id") or ""): record
                for record in invoices
                if str(record.get("posting_request_id") or "")
            }
            request_registry_path = self.data_dir / "posting_requests.json"
            request_registry = self._read_json(request_registry_path, {})
            if not isinstance(request_registry, dict):
                raise ValueError("入账请求登记表损坏，不能安全重试")
            for entry in entries:
                voucher_date = str(entry.get("voucher_date") or _today())
                try:
                    datetime.strptime(voucher_date, "%Y-%m-%d")
                except ValueError as exc:
                    raise ValueError("凭证日期应为 YYYY-MM-DD 格式") from exc
                self._assert_period_editable(voucher_date[:7])
                raw_invoice = dict(entry.get("invoice") or {})
                incoming_id = raw_invoice.get("id")
                if incoming_id is None or not str(incoming_id).strip():
                    raw_invoice.pop("id", None)
                else:
                    raw_invoice["id"] = str(incoming_id).strip()
                request_id = str(raw_invoice.get("posting_request_id") or "").strip()
                request_fingerprint = _posting_request_fingerprint(entry)
                resubmitting_unposted_request = False
                if request_id:
                    db_request = self._db.execute(
                        "SELECT kind, fingerprint, voucher_no, created_at "
                        "FROM posting_requests WHERE request_id=?",
                        (request_id,),
                    ).fetchone() if self._db is not None else None
                    if db_request is not None and request_id not in request_registry:
                        request_registry[request_id] = {
                            "kind": str(db_request["kind"]),
                            "fingerprint": str(db_request["fingerprint"]),
                            "voucher_no": str(db_request["voucher_no"]),
                            "created_at": str(db_request["created_at"]),
                        }
                    registered = request_registry.get(request_id)
                    if isinstance(registered, dict):
                        if str(registered.get("kind") or "") != "invoice":
                            raise ValueError(
                                "同一入账请求已用于无票凭证，不能改为有票提交"
                            )
                        if (
                            str(registered.get("fingerprint") or "")
                            != request_fingerprint
                        ):
                            raise ValueError(
                                "同一入账请求重试时票据及分录内容不一致，已拒绝重复提交"
                            )
                    previous_request = posting_requests.get(request_id)
                    if registered and previous_request is None:
                        raise ValueError("入账请求存在但对应发票已被替代或缺失，请核对历史记录")
                    if previous_request is not None:
                        if str(previous_request.get("posting_request_fingerprint") or "") != request_fingerprint:
                            raise ValueError(
                                "同一入账请求重试时票据内容不一致，已拒绝重复提交"
                            )
                        previous_voucher = str(previous_request.get("voucher_no") or "")
                        previous_lines = [
                            dict(row) for row in ledger
                            if str(row.get("voucher_no") or "") == previous_voucher
                        ]
                        if not previous_lines:
                            raise ValueError("原入账请求对应的凭证分录缺失，请先修复")
                        if all(
                            str(row.get("status") or "") == self.UNPOSTED_STATUS
                            for row in previous_lines
                        ):
                            raw_invoice["id"] = previous_request.get("id")
                            resubmitting_unposted_request = True
                        else:
                            results.append({
                                "voucher_no": previous_voucher,
                                "lines": previous_lines,
                                "invoice": dict(previous_request),
                                "idempotent_replay": True,
                            })
                            continue
                period = voucher_date[:7].replace("-", "")
                sequence_by_period[period] = sequence_by_period.get(period, 0) + 1
                explicit_voucher_no = str(entry.get("voucher_no") or "").strip()
                if explicit_voucher_no:
                    if explicit_voucher_no in used_voucher_numbers:
                        raise ValueError(
                            f"凭证号 {explicit_voucher_no} 已存在，不能重复使用"
                        )
                    voucher_no = explicit_voucher_no
                else:
                    while True:
                        voucher_no = f"{period}-{sequence_by_period[period]:04d}"
                        if voucher_no not in used_voucher_numbers:
                            break
                        sequence_by_period[period] += 1
                added = self._normalize_voucher_lines(
                    entry.get("lines", []), voucher_no, voucher_date
                )
                if request_id:
                    for line in added:
                        line_request = str(
                            line.get("posting_request_id") or ""
                        ).strip()
                        if line_request and line_request != request_id:
                            raise ValueError(
                                "凭证分录的入账请求与发票请求不一致"
                            )
                        line["posting_request_id"] = request_id
                invoice_key = invoice_identity_key(raw_invoice)
                raw_id = str(raw_invoice.get("id") or "")
                if (
                    raw_id and raw_id in existing_by_id
                    and not resubmitting_unposted_request
                ):
                    existing_record = existing_by_id[raw_id]
                    if not invoice_key or not invoice_keys_compatible(
                        invoice_key, invoice_identity_key(existing_record)
                    ):
                        raise ValueError(
                            "发票ID已存在但票据身份不一致，禁止用新票覆盖原发票"
                        )
                if invoice_key:
                    for line in added:
                        line_no = str(line.get("invoice_no") or "").strip()
                        line_code = str(line.get("invoice_code") or "").strip()
                        raw_no = str(raw_invoice.get("invoice_no") or "").strip()
                        raw_code = str(raw_invoice.get("invoice_code") or "").strip()
                        if line_no and raw_no and line_no.upper() != raw_no.upper():
                            raise ValueError("凭证行的发票号码与发票元数据不一致")
                        if line_code and raw_code and line_code.upper() != raw_code.upper():
                            raise ValueError("凭证行的发票代码与发票元数据不一致")
                        if not line_no:
                            line["invoice_no"] = str(raw_invoice.get("invoice_no") or "")
                        if not line_code:
                            line["invoice_code"] = str(raw_invoice.get("invoice_code") or "")
                if invoice_key and voucher_invoice_registry.contains(invoice_key):
                    raise ValueError(
                        f"发票 {invoice_key[1]} 已经入账，"
                        "不能重复写入；如需更正请使用反过账或调整功能"
                    )
                if invoice_key and invoice_registry.contains(invoice_key):
                    matching = [
                        record for record in invoices
                        if invoice_keys_compatible(
                            invoice_key, invoice_identity_key(record)
                        )
                    ]
                    if len(matching) == 0:
                        raise ValueError(
                            f"发票 {invoice_key[1]} 的登记索引与明细不一致，请先修复索引"
                        )
                    if len(matching) > 1:
                        raise ValueError(
                            f"发票 {invoice_key[1]} 存在多条登记记录，请先人工清理后再入账"
                        )
                    # A registered-but-unposted invoice may receive its first
                    # voucher exactly once; retain its stable record ID.
                    raw_invoice["id"] = matching[0].get("id") or raw_invoice.get("id")
                previous_registered_key = (
                    invoice_identity_key(
                        next(
                            (record for record in invoices
                             if str(record.get("id") or "") == str(raw_invoice.get("id") or "")),
                            {},
                        )
                    )
                    if invoice_key and invoice_registry.contains(invoice_key)
                    else None
                )
                if request_id:
                    raw_invoice["posting_request_id"] = request_id
                    raw_invoice["posting_request_fingerprint"] = request_fingerprint
                raw_invoice["voucher_no"] = voucher_no
                normalized_invoice, invoices = self._prepare_invoice_record(
                    raw_invoice, invoices
                )
                settings_company = self.get_settings().get("company", {})
                company_id = normalize_tax_id(
                    settings_company.get("credit_code", "")
                )
                seller_id = normalize_tax_id(
                    normalized_invoice.get("seller_tax_id", "")
                )
                buyer_id = normalize_tax_id(
                    normalized_invoice.get("buyer_tax_id", "")
                )
                if (
                    company_id and seller_id and buyer_id
                    and seller_id != company_id and buyer_id != company_id
                ):
                    expected_confirmation = build_confirmation_snapshot(
                        normalized_invoice,
                        str(settings_company.get("credit_code") or ""),
                        str(settings_company.get("name") or ""),
                    )
                    if (
                        not normalized_invoice.get("manual_direction_confirmed")
                        or normalized_invoice.get("manual_direction_confirmation")
                        != expected_confirmation
                    ):
                        raise ValueError(
                            "购销双方税号均非本企业，缺少与当前交易身份一致的人工方向确认"
                        )
                self._validate_invoice_voucher_consistency(normalized_invoice, added)
                existing_by_id[str(normalized_invoice.get("id") or "")] = normalized_invoice
                if request_id:
                    posting_requests[request_id] = normalized_invoice
                    request_registry[request_id] = {
                        "history": [*(registered or {}).get("history", []), previous_voucher]
                        if resubmitting_unposted_request else [],
                        "kind": "invoice",
                        "voucher_date": voucher_date,
                        "voucher_no": voucher_no,
                        "fingerprint": request_fingerprint,
                        "created_at": _now(),
                    }
                    if self._db is not None:
                        self._db.execute(
                            """INSERT INTO posting_requests(
                                   request_id, kind, fingerprint, voucher_no, created_at
                               ) VALUES(?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET
                                 voucher_no=excluded.voucher_no,created_at=excluded.created_at
                                 WHERE kind=excluded.kind AND fingerprint=excluded.fingerprint""",
                            (
                                request_id, "invoice", request_fingerprint,
                                voucher_no, request_registry[request_id]["created_at"],
                            ),
                        )
                        if not self._db.execute("SELECT changes()").fetchone()[0]:
                            raise ValueError("入账请求指纹或类型与已存历史不一致")
                used_voucher_numbers.add(voucher_no)
                normalized_key = invoice_identity_key(normalized_invoice)
                if previous_registered_key:
                    invoice_registry.replace(previous_registered_key, normalized_key)
                else:
                    invoice_registry.add(normalized_key)
                voucher_invoice_registry.add(normalized_key or invoice_key)
                ledger.extend(added)
                results.append({
                    "voucher_no": voucher_no,
                    "lines": added,
                    "invoice": normalized_invoice,
                })

            if not results:
                return []
            ledger.sort(key=lambda row: (
                str(row.get("date", "")),
                str(row.get("voucher_no", "")),
                int(row.get("line_no", 0)),
            ))
            self._write_json_documents({
                self.ledger_path: ledger,
                self.invoices_path: invoices,
                request_registry_path: request_registry,
            })
            return results

    def _validate_invoice_voucher_consistency(
        self,
        invoice: Dict[str, Any],
        lines: Iterable[Dict[str, Any]],
    ) -> None:
        rows = list(lines)
        total_expected = abs(_money(invoice.get("total_amount")))
        debit_total = sum(_money(row.get("debit")) for row in rows)
        credit_total = sum(_money(row.get("credit")) for row in rows)
        if (
            abs(debit_total - total_expected) >= 0.01
            or abs(credit_total - total_expected) >= 0.01
        ):
            raise ValueError(
                "凭证借贷合计与发票价税合计不一致："
                f"{debit_total:.2f}/{credit_total:.2f} ≠ {total_expected:.2f}"
            )
        revenue_rows = [
            row for row in rows
            if str(row.get("subject_code") or subject_code(row.get("subject")))
            in self.revenue_codes()
        ]
        invoice_type = str(invoice.get("invoice_type") or "")
        document_type = str(invoice.get("document_type") or "")
        if invoice_type == "进项" and revenue_rows:
            raise ValueError("进项发票对应的凭证不能包含收入类科目")
        expected_amount = _money(invoice.get("amount"))
        expected_tax = _money(invoice.get("tax_amount"))
        expected_total = _money(invoice.get("total_amount"))
        if invoice_type == "进项":
            content_codes = {
                str(row.get("subject_code") or subject_code(row.get("subject")))
                for row in rows
            }
            allowed_content = self.purchase_content_codes()
            content_rows = [
                row for row in rows
                if str(row.get("subject_code") or subject_code(row.get("subject")))
                in allowed_content
            ]
            content_net = sum(
                int(round((_money(row.get("debit")) - _money(row.get("credit"))) * 100))
                for row in content_rows
            ) / 100
            if not content_rows:
                raise ValueError("进项发票凭证必须包含成本、费用或资产类科目")
            deductible = bool(invoice.get("deductible"))
            expected_content = expected_amount if deductible else expected_total
            if int(round(content_net * 100)) != int(
                round(expected_content * 100)
            ):
                raise ValueError(
                    "进项发票凭证的成本费用净额与价税合计不一致："
                    f"{content_net:.2f} ≠ {expected_content:.2f}"
                )
            if deductible:
                vat_rows = [
                    row for row in rows
                    if str(
                        row.get("subject_code") or subject_code(row.get("subject"))
                    ).startswith("2221")
                    and "增值税" in str(row.get("subject") or "")
                    and "土地增值税" not in str(row.get("subject") or "")
                ]
                vat_net = sum(
                    int(round((
                        _money(row.get("debit")) - _money(row.get("credit"))
                    ) * 100))
                    for row in vat_rows
                ) / 100
                if int(round(vat_net * 100)) != int(round(expected_tax * 100)):
                    raise ValueError(
                        "进项发票凭证的增值税净额与票面税额不一致："
                        f"{vat_net:.2f} ≠ {expected_tax:.2f}"
                    )
            return
        if invoice_type == "销项":
            revenue_net = sum(
                int(round((_money(row.get("credit")) - _money(row.get("debit"))) * 100))
                for row in revenue_rows
            ) / 100
            revenue_debit = sum(_money(row.get("debit")) for row in revenue_rows)
            revenue_credit = sum(_money(row.get("credit")) for row in revenue_rows)
            if document_type == "红字发票":
                if revenue_debit <= 0 or revenue_credit > 0:
                    raise ValueError("红字销项发票必须冲减收入，收入类科目应出现在借方")
            elif revenue_credit <= 0 or revenue_debit > 0:
                raise ValueError("正常销项发票必须确认收入，收入类科目应出现在贷方")
            if int(round(revenue_net * 100)) != int(round(expected_amount * 100)):
                raise ValueError(
                    "销项发票凭证的收入净额与不含税金额不一致："
                    f"{revenue_net:.2f} ≠ {expected_amount:.2f}"
                )
            vat_rows = [
                row for row in rows
                if str(
                    row.get("subject_code") or subject_code(row.get("subject"))
                ).startswith("2221")
                and "增值税" in str(row.get("subject") or "")
                and "土地增值税" not in str(row.get("subject") or "")
            ]
            vat_net = sum(
                int(round((_money(row.get("credit")) - _money(row.get("debit"))) * 100))
                for row in vat_rows
            ) / 100
            if int(round(vat_net * 100)) != int(round(expected_tax * 100)):
                raise ValueError(
                    "销项发票凭证的增值税净额与票面税额不一致："
                    f"{vat_net:.2f} ≠ {expected_tax:.2f}"
                )

    def replace_voucher_group(self, voucher_no: str,
                              lines: Iterable[Dict[str, Any]],
                              voucher_date: Optional[str] = None) -> List[Dict[str, Any]]:
        voucher_date = voucher_date or _today()
        with self._immediate_transaction():
            self._assert_period_editable(voucher_date[:7])
            existing_rows = self.list_vouchers(include_unposted=True)
            old_rows = [
                record for record in existing_rows
                if str(record.get("voucher_no", "")) == str(voucher_no)
            ]
            if not old_rows:
                raise ValueError("待更正的凭证不存在，请刷新后重试")
            for record in old_rows:
                self._assert_period_editable(str(record.get("period", "")))
            if old_rows and self._group_has_protected_source(
                str(voucher_no), old_rows
            ):
                raise ValueError(
                    "工资、折旧、银行对账或计提凭证不能在通用更正接口直接修改，"
                    "请使用对应撤销/反过账功能"
                )
            replacement = self._normalize_voucher_lines(lines, voucher_no, voucher_date)
            self._validate_voucher_invoice_link(
                replacement, voucher_no=voucher_no
            )
            if old_rows:
                old_candidates = self._invoice_link_candidates(
                    old_rows, voucher_no
                )[-1]
                new_candidates = self._invoice_link_candidates(
                    replacement, voucher_no
                )[-1]
                if {str(row.get("id") or "") for row in old_candidates} != {
                    str(row.get("id") or "") for row in new_candidates
                }:
                    raise ValueError(
                        "凭证更正不能更换其关联的发票身份，请走反过账/重新入账"
                    )
                old_keys = {
                    invoice_identity_key(row) for row in old_rows
                    if invoice_identity_key(row)
                }
                new_keys = {
                    invoice_identity_key(row) for row in replacement
                    if invoice_identity_key(row)
                }
                if old_keys != new_keys:
                    raise ValueError("凭证更正不能改变其关联的发票身份，请走反过账/重新入账")
            ledger = [
                record for record in existing_rows
                if str(record.get("voucher_no", "")) != str(voucher_no)
            ]
            ledger.extend(replacement)
            ledger.sort(key=lambda row: (
                str(row.get("date", "")),
                str(row.get("voucher_no", "")),
                int(row.get("line_no", 0)),
            ))
            self._write_json(self.ledger_path, ledger)
            return replacement

    def update_voucher(self, record_id: str, updates: Dict[str, Any]) -> bool:
        allowed = {
            "description", "摘要", "counterparty", "attachment",
            "cash_flow_category", "updated_at",
        }
        disallowed = set(updates) - allowed
        if disallowed:
            raise ValueError(
                "凭证行只允许修改摘要/往来方/附件/现金流分类等辅助信息；"
                "科目、金额、方向、日期、期间和凭证号必须使用整组更正接口"
            )
        with self._immediate_transaction():
            ledger = self.list_vouchers(include_unposted=True)
            changed = False
            for record in ledger:
                if record.get("id") != record_id:
                    continue
                self._assert_period_editable(str(record.get("period", "")))
                for key, value in updates.items():
                    record[key] = value
                if "摘要" in updates and "description" not in updates:
                    record["description"] = str(updates["摘要"])
                record["updated_at"] = _now()
                changed = True
                break
            if changed:
                self._write_json(self.ledger_path, ledger)
            return changed

    def delete_vouchers(self, record_ids: Iterable[str]):
        ids = set(record_ids)
        with self._immediate_transaction():
            current = self.list_vouchers(include_unposted=True)
            by_group: Dict[str, List[Dict[str, Any]]] = {}
            for record in current:
                by_group.setdefault(str(record.get("voucher_no", "")), []).append(record)
            selected_groups = [
                rows for rows in by_group.values()
                if any(row.get("id") in ids for row in rows)
            ]
            for rows in selected_groups:
                if not all(row.get("id") in ids for row in rows):
                    raise ValueError("禁止只删除半张凭证，必须整组删除或使用整组更正")
                if self._group_has_invoice_link(
                    str(rows[0].get("voucher_no") or ""), rows
                ):
                    raise ValueError("已关联发票的凭证不能直接删除，请使用反过账")
                if self._group_has_protected_source(
                    str(rows[0].get("voucher_no") or ""), rows
                ):
                    raise ValueError(
                        "工资、折旧、银行对账或计提凭证不能直接删除，"
                        "请使用对应撤销/反过账功能"
                    )
                for row in rows:
                    self._assert_period_editable(str(row.get("period", "")))
            ledger = [record for record in current if record.get("id") not in ids]
            self._write_json(self.ledger_path, ledger)

    def delete_voucher_numbers(self, voucher_numbers: Iterable[str]):
        numbers = {str(value) for value in voucher_numbers}
        with self._immediate_transaction():
            current = self.list_vouchers(include_unposted=True)
            for record in current:
                if str(record.get("voucher_no", "")) in numbers:
                    self._assert_period_editable(str(record.get("period", "")))
                    if self._group_has_invoice_link(
                        str(record.get("voucher_no") or ""), [record]
                    ):
                        raise ValueError("已关联发票的凭证不能直接删除，请使用反过账")
                    if self._group_has_protected_source(
                        str(record.get("voucher_no") or ""), [record]
                    ):
                        raise ValueError(
                            "工资、折旧、银行对账或计提凭证不能直接删除，"
                            "请使用对应撤销/反过账功能"
                        )
            ledger = [
                record for record in current
                if str(record.get("voucher_no", "")) not in numbers
            ]
            self._write_json(self.ledger_path, ledger)

    def replace_vouchers(self, records: List[Dict[str, Any]]):
        with self._immediate_transaction():
            old = self.list_vouchers(include_unposted=True)
            old_by_number: Dict[str, List[Dict[str, Any]]] = {}
            for row in old:
                old_by_number.setdefault(
                    str(row.get("voucher_no") or ""), []
                ).append(row)
            old_invoice_numbers = {
                number for number, rows in old_by_number.items()
                if self._group_has_invoice_link(number, rows)
            }
            old_protected_numbers = {
                number for number, rows in old_by_number.items()
                if self._group_has_protected_source(number, rows)
            }
            for row in old:
                self._assert_period_editable(str(row.get("period", "")))
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for raw in records:
                row = dict(raw)
                date_text = str(row.get("date") or "").strip()
                period = str(row.get("period") or date_text[:7]).strip()
                try:
                    datetime.strptime(date_text, "%Y-%m-%d")
                except ValueError as exc:
                    raise ValueError("全量凭证记录的日期必须为有效 YYYY-MM-DD") from exc
                if period != date_text[:7]:
                    raise ValueError("全量凭证记录的日期与期间不一致")
                self._assert_period_editable(period)
                row["date"] = date_text
                row["period"] = period
                row["debit"] = _money(row.get("debit"))
                row["credit"] = _money(row.get("credit"))
                veto = row["debit"] and row["credit"]
                if veto or row["debit"] < 0 or row["credit"] < 0:
                    raise ValueError("全量凭证记录存在非法金额或方向")
                if not row["debit"] and not row["credit"]:
                    raise ValueError("全量凭证记录存在零金额分录")
                if not str(row.get("subject") or "").strip():
                    raise ValueError("全量凭证记录存在空科目")
                grouped.setdefault(str(row.get("voucher_no") or ""), []).append(row)
            seen_row_ids = set()
            for voucher_no, rows in grouped.items():
                seen_line_numbers = set()
                for row in rows:
                    row_id = str(row.get("id") or "").strip()
                    if not row_id:
                        row["id"] = uuid.uuid4().hex
                    elif row_id in seen_row_ids:
                        raise ValueError(f"全量凭证记录存在重复行 ID：{row_id}")
                    seen_row_ids.add(str(row["id"]))
                    try:
                        line_no = int(row.get("line_no") or 0)
                    except (TypeError, ValueError):
                        line_no = 0
                    if line_no <= 0 or line_no in seen_line_numbers:
                        raise ValueError(
                            f"凭证 {voucher_no} 的行号缺失或重复"
                        )
                    seen_line_numbers.add(line_no)
                    status = str(row.get("status") or "")
                    if status not in {"已记账", "已过账", self.UNPOSTED_STATUS}:
                        raise ValueError(
                            f"凭证 {voucher_no} 的行状态非法：{status or '空'}"
                        )
                rows.sort(key=lambda row: int(row.get("line_no") or 0))
                grouped[voucher_no] = self._normalize_voucher_lines(
                    rows, voucher_no, str(rows[0].get("date") or "")
                )
            missing_invoice_groups = sorted(
                old_invoice_numbers - set(grouped)
            )
            if missing_invoice_groups:
                raise ValueError(
                    "全量替换不能删除已关联发票的凭证："
                    + "、".join(missing_invoice_groups[:5])
                )
            missing_protected = sorted(
                old_protected_numbers - set(grouped)
            )
            if missing_protected:
                raise ValueError(
                    "全量替换不能移除工资、折旧、银行对账或计提凭证："
                    + "、".join(missing_protected[:5])
                )
            for protected_number in sorted(
                old_invoice_numbers | old_protected_numbers
            ):
                old_signature = _protected_voucher_signature(
                    old_by_number.get(protected_number, [])
                )
                new_signature = _protected_voucher_signature(
                    grouped.get(protected_number, [])
                )
                if old_signature != new_signature:
                    raise ValueError(
                        f"凭证 {protected_number} 属于受保护来源或已关联发票，"
                        "全量替换不能改写其科目、金额、日期、状态、行身份或来源关系；"
                        "请走对应撤销/反过账功能"
                    )
            invoice_group_usage: Dict[str, str] = {}
            for voucher_no, rows in grouped.items():
                if not voucher_no:
                    raise ValueError("全量凭证记录存在空凭证号")
                debit_cents = sum(int(round(_money(row["debit"]) * 100)) for row in rows)
                credit_cents = sum(int(round(_money(row["credit"]) * 100)) for row in rows)
                if len(rows) < 2 or debit_cents != credit_cents:
                    raise ValueError(f"凭证 {voucher_no} 分录不足或借贷不平衡")
                statuses = {str(row.get("status") or "") for row in rows}
                dates = {str(row.get("date") or "") for row in rows}
                periods = {str(row.get("period") or "") for row in rows}
                if len(statuses) != 1 or len(dates) != 1 or len(periods) != 1:
                    raise ValueError(
                        f"凭证 {voucher_no} 的日期、期间或状态不一致"
                    )
                self._validate_voucher_invoice_link(
                    rows, voucher_no=voucher_no, allow_multiple=True
                )
                new_candidates = self._invoice_link_candidates(
                    rows, voucher_no
                )[-1]
                old_candidates = self._invoice_link_candidates(
                    old_by_number.get(voucher_no, []), voucher_no
                )[-1]
                if {str(item.get("id") or "") for item in old_candidates} != {
                    str(item.get("id") or "") for item in new_candidates
                }:
                    raise ValueError(
                        f"凭证 {voucher_no} 的全量替换不能更换关联发票"
                    )
                for invoice in new_candidates:
                    invoice_id = str(invoice.get("id") or "")
                    if not invoice_id:
                        continue
                    prior = invoice_group_usage.get(invoice_id)
                    if prior and prior != voucher_no:
                        raise ValueError(
                            f"同一发票同时关联了多个凭证组：{prior} / {voucher_no}"
                        )
                    invoice_group_usage[invoice_id] = voucher_no
            normalized_records = [
                row
                for rows in grouped.values()
                for row in rows
            ]
            normalized_records.sort(key=lambda row: (
                str(row.get("date", "")),
                str(row.get("voucher_no", "")),
                int(row.get("line_no", 0)),
            ))
            self._write_json_documents({self.ledger_path: normalized_records})

    def _validate_voucher_invoice_link(
        self,
        rows: List[Dict[str, Any]],
        *,
        voucher_no: str = "",
        allow_multiple: bool = False,
    ) -> None:
        keys, request_ids, key_matches, request_matches, candidates = (
            self._invoice_link_candidates(rows, voucher_no)
        )
        request_kinds = {}
        for request_id in request_ids:
            row = (
                self._db.execute(
                    "SELECT kind FROM posting_requests WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                if self._db is not None else None
            )
            if row is not None:
                request_kinds[request_id] = str(row["kind"])
        voucher_only_requests = request_ids and all(
            request_kinds.get(request_id) == "voucher"
            for request_id in request_ids
        )
        if voucher_only_requests and not keys and not candidates:
            # A request-backed no-invoice voucher is a formal voucher group,
            # not an invoice attachment. The request registry is its authority.
            return
        if voucher_only_requests and candidates:
            raise ValueError(
                "无票请求凭证不得关联发票台账中的票据"
            )
        if not keys and not request_ids and not candidates:
            return
        if len(keys) > 1 and not allow_multiple:
            raise ValueError("单张凭证更正不支持同时关联多张发票，请走批量导入/反过账流程")
        if any(len(matches) != 1 for matches in key_matches.values()):
            raise ValueError("凭证关联的发票身份无法唯一匹配，请先核对票据登记")
        if any(len(matches) != 1 for matches in request_matches.values()):
            raise ValueError("凭证关联的入账请求无法唯一匹配，请先核对票据台账")
        if (not allow_multiple and not keys and len(candidates) != 1) or (
            allow_multiple and not candidates
        ):
            raise ValueError("凭证关联的发票身份无法唯一匹配，请先核对票据登记")
        if allow_multiple and len(candidates) > 1:
            raise ValueError(
                "一张凭证关联多张发票时无法逐票核对金额，请拆分凭证后再入账"
            )
        if request_ids and len(candidates) == 1:
            invoice_request = str(
                candidates[0].get("posting_request_id") or ""
            ).strip()
            if invoice_request and request_ids != {invoice_request}:
                raise ValueError(
                    "凭证的入账请求身份与关联发票不一致，禁止混合两笔业务"
                )
        self._validate_invoice_voucher_consistency(candidates[0], rows)

    def _invoice_link_candidates(
        self,
        rows: List[Dict[str, Any]],
        voucher_no: str = "",
    ):
        keys = {
            key for row in rows
            for key in [invoice_identity_key(row)] if key
        }
        request_ids = {
            str(row.get("posting_request_id") or "").strip()
            for row in rows
            if str(row.get("posting_request_id") or "").strip()
        }
        invoices = self.list_invoices()
        key_matches = {
            key: [
                invoice for invoice in invoices
                if invoice_keys_compatible(key, invoice_identity_key(invoice))
            ]
            for key in keys
        }
        request_matches = {
            request_id: [
                invoice for invoice in invoices
                if str(invoice.get("posting_request_id") or "") == request_id
            ]
            for request_id in request_ids
        }
        voucher_matches = [
            invoice for invoice in invoices
            if voucher_no and str(invoice.get("voucher_no") or "") == str(voucher_no)
        ]
        candidates = []
        for group in (
            list(key_matches.values()) + list(request_matches.values())
            + [voucher_matches]
        ):
            for invoice in group:
                if invoice not in candidates:
                    candidates.append(invoice)
        return keys, request_ids, key_matches, request_matches, candidates

    def voucher_balance_issues(self, period: str) -> List[Dict[str, Any]]:
        """Return voucher-level differences for the forced close check."""
        _month_index(period)
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for record in self.list_vouchers():
            if record.get("period") == period:
                grouped.setdefault(str(record.get("voucher_no", "未编号")), []).append(record)
        issues = []
        for voucher_no, lines in sorted(grouped.items()):
            debit_cents = sum(int(round(_money(line.get("debit")) * 100)) for line in lines)
            credit_cents = sum(int(round(_money(line.get("credit")) * 100)) for line in lines)
            debit = debit_cents / 100
            credit = credit_cents / 100
            difference = (debit_cents - credit_cents) / 100
            if debit_cents != credit_cents:
                issues.append({
                    "voucher_no": voucher_no,
                    "date": min(str(line.get("date", "")) for line in lines),
                    "description": str(lines[0].get("description", "")),
                    "debit": debit,
                    "credit": credit,
                    "difference": difference,
                })
        return issues

    def unpost_voucher(self, voucher_no: str) -> Dict[str, Any]:
        """Reverse posting without deleting the voucher or its audit trail."""
        voucher_no = str(voucher_no).strip()
        self.create_backup("反过账前自动备份")
        with self._immediate_transaction():
            ledger = self.list_vouchers(include_unposted=True)
            group = [row for row in ledger if str(row.get("voucher_no", "")) == voucher_no]
            if not group:
                raise ValueError(f"未找到凭证 {voucher_no}")
            if all(row.get("status") == self.UNPOSTED_STATUS for row in group):
                raise ValueError(f"凭证 {voucher_no} 已经反过账")
            period = str(group[0].get("period", ""))
            self._assert_period_editable(period)
            if any(row.get("source") == "period_close" for row in group):
                raise ValueError("损益结转凭证请使用“撤销结转”功能")
            if any(row.get("source") == "tax_accrual" for row in group):
                raise ValueError("税费计提凭证请在财税工作台使用“撤销税费计提凭证”")
            for row in ledger:
                if str(row.get("voucher_no", "")) == voucher_no:
                    row["status"] = self.UNPOSTED_STATUS
                    row["unposted_at"] = _now()
            documents = self._detach_generated_voucher(voucher_no, period, group)
            documents[self.ledger_path] = ledger
            self._write_json_documents(documents)
            return {
                "voucher_no": voucher_no,
                "period": period,
                "line_count": len(group),
                "status": self.UNPOSTED_STATUS,
            }

    def _detach_generated_voucher(self, voucher_no: str, period: str,
                                  group: List[Dict[str, Any]]):
        documents: Dict[Path, Any] = {}
        sources = {str(row.get("source", "")) for row in group}
        bank_rows = self.list_bank_transactions()
        bank_changed = False
        for row in bank_rows:
            if str(row.get("voucher_no", "")) == voucher_no:
                row["voucher_no"] = ""
                row["voucher_line_id"] = ""
                row["status"] = "未匹配"
                row["matched_at"] = ""
                bank_changed = True
        if bank_changed:
            documents[self.bank_transactions_path] = bank_rows

        if "payroll" in sources:
            payroll = self.list_payroll()
            for row in payroll:
                if str(row.get("voucher_no", "")) == voucher_no:
                    row["voucher_no"] = ""
                    row["status"] = "未计提"
                    row["updated_at"] = _now()
            documents[self.payroll_path] = payroll

        if "depreciation" in sources:
            assets = self.list_fixed_assets()
            for asset in assets:
                vouchers = dict(asset.get("depreciation_vouchers", {}))
                if vouchers.get(period) != voucher_no:
                    continue
                vouchers.pop(period, None)
                asset["depreciation_vouchers"] = vouchers
                asset["posted_periods"] = [
                    value for value in asset.get("posted_periods", []) if value != period
                ]
                asset["updated_at"] = _now()
            documents[self.fixed_assets_path] = assets
        return documents

    def _remove_generated_voucher_group(
        self,
        voucher_no: str,
        *,
        expected_source: str = "",
        expected_period: str = "",
        expected_line_ids: Iterable[str] = (),
    ) -> None:
        """Controlled removal for tax accrual / period close workflows."""
        with self._immediate_transaction():
            ledger = self.list_vouchers(include_unposted=True)
            group = [
                row for row in ledger
                if str(row.get("voucher_no") or "") == str(voucher_no)
            ]
            if not group:
                raise ValueError(f"未找到凭证 {voucher_no}")
            period = str(group[0].get("period") or "")
            self._assert_period_editable(period)
            self._assert_no_later_archived_period(period)
            wanted_ids = sorted(str(value) for value in expected_line_ids if value)
            actual_ids = sorted(str(row.get("id") or "") for row in group)
            if (
                (expected_source and any(
                    str(row.get("source") or "") != expected_source
                    for row in group
                ))
                or (expected_period and period != expected_period)
                or (wanted_ids and actual_ids != wanted_ids)
            ):
                raise ValueError(
                    f"凭证 {voucher_no} 已变化或被重新用于其他业务，"
                    "撤销操作已中止，请重新查看后再执行"
                )
            documents = self._detach_generated_voucher(
                voucher_no, period, group
            )
            documents[self.ledger_path] = [
                row for row in ledger
                if str(row.get("voucher_no") or "") != str(voucher_no)
            ]
            self._write_json_documents(documents)

    def list_invoices(self) -> List[Dict[str, Any]]:
        rows = []
        for record in self._read_json(self.invoices_path, []):
            copied = dict(record)
            copied["version"] = int(copied.get("version") or 1)
            rows.append(copied)
        return rows

    def invoice_registration_registry(self) -> InvoiceIdentityRegistry:
        return InvoiceIdentityRegistry(self.list_invoices())

    def posted_invoice_registry(self) -> InvoiceIdentityRegistry:
        return InvoiceIdentityRegistry(
            row for row in self.list_vouchers(include_unposted=True)
            if str(row.get("status") or "") != self.UNPOSTED_STATUS
        )

    def _group_has_invoice_link(
        self, voucher_no: str, rows: Iterable[Dict[str, Any]],
    ) -> bool:
        row_list = list(rows)
        if any(invoice_identity_key(row) for row in row_list):
            return True
        if any(
            str(row.get("posting_request_id") or "").strip()
            for row in row_list
        ):
            return True
        return any(
            str(invoice.get("voucher_no") or "") == str(voucher_no)
            for invoice in self.list_invoices()
        )

    def _group_has_protected_source(
        self, voucher_no: str, rows: Iterable[Dict[str, Any]],
    ) -> bool:
        row_list = list(rows)
        if any(
            str(row.get("source") or "")
            in {"payroll", "depreciation", "tax_accrual", "period_close"}
            for row in row_list
        ):
            return True
        return any(
            str(txn.get("voucher_no") or "") == str(voucher_no)
            for txn in self.list_bank_transactions()
        )

    def invoice_posting_state(self, item: Dict[str, Any]) -> str:
        key = invoice_identity_key(item)
        if not key:
            return "缺少发票号码"
        if self.posted_invoice_registry().contains(key):
            return "已入账"
        if self.invoice_registration_registry().contains(key):
            return "已登记待入账"
        return "未登记"

    def _prepare_invoice_record(
        self, invoice: Dict[str, Any], records: List[Dict[str, Any]],
    ) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
        records = [dict(record) for record in records]
        normalized = dict(invoice)
        incoming_id = normalized.get("id")
        if incoming_id is None or not str(incoming_id).strip():
            normalized["id"] = uuid.uuid4().hex
        else:
            normalized["id"] = str(incoming_id).strip()
        normalized.setdefault("invoice_type", "进项")
        normalized.setdefault("document_type", "正常发票")
        normalized.setdefault("invoice_form", "普通发票")
        normalized.setdefault(
            "price_tax_mode",
            self.get_settings().get("tax", {}).get("default_price_tax_mode", "含税"),
        )
        normalized.setdefault("tax_treatment", "自动判断")
        normalized.setdefault("deductible", False)
        normalized.setdefault("status", "已确认")
        normalized.setdefault("version", 1)
        normalized.setdefault("created_at", _now())
        if normalized["invoice_type"] not in {"进项", "销项"}:
            raise ValueError("发票方向只能选择“进项”或“销项”")
        if normalized["document_type"] not in {"正常发票", "红字发票", "未开票收入"}:
            raise ValueError("业务单据类型只能选择正常发票、红字发票或未开票收入")
        if normalized["price_tax_mode"] not in {"含税", "不含税"}:
            raise ValueError("价税口径只能选择“含税”或“不含税”")
        if normalized["tax_treatment"] not in {"自动判断", "不得免税", "免税项目", "不征税"}:
            raise ValueError("税务处理只能选择自动判断、不得免税、免税项目或不征税")
        if normalized["document_type"] == "未开票收入":
            normalized["invoice_type"] = "销项"
            normalized["invoice_form"] = "无票"
            normalized["invoice_code"] = ""
            normalized["invoice_no"] = ""
        if normalized.get("manual_direction_confirmed"):
            company = self.get_settings().get("company", {})
            expected_confirmation = build_confirmation_snapshot(
                normalized,
                str(company.get("credit_code") or ""),
                str(company.get("name") or ""),
            )
            if (
                normalized.get("manual_direction_confirmation")
                != expected_confirmation
            ):
                raise ValueError(
                    "人工票据方向确认与当前企业或票据交易身份不一致，"
                    "请重新确认票据方向"
                )
        invoice_date = str(normalized.get("invoice_date", "") or "").strip()
        if not invoice_date:
            raise ValueError(
                "开票日期不能为空；资料不全的票据请先保存为草稿，补全后再登记"
            )
        try:
            datetime.strptime(invoice_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("开票日期应为 YYYY-MM-DD 格式") from exc
        normalized["invoice_date"] = invoice_date
        self._assert_period_editable(invoice_date[:7])
        def raw_amount(field: str):
            value = normalized.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                return None
            return _money(value)

        raw_amount_value = raw_amount("amount")
        raw_tax_value = raw_amount("tax_amount")
        raw_total_value = raw_amount("total_amount")
        supplied_values = [
            value for value in (raw_amount_value, raw_tax_value, raw_total_value)
            if value is not None
        ]
        has_positive = any(value > 0 for value in supplied_values)
        has_negative = any(value < 0 for value in supplied_values)
        if has_positive and has_negative:
            raise ValueError("价款、税额和价税合计的正负号必须一致")
        if normalized["document_type"] != "红字发票" and has_negative:
            raise ValueError("正常发票金额不能为负数，请将单据类型选择为红字发票")
        sign = -1 if normalized["document_type"] == "红字发票" else 1
        split = price_tax_split(
            amount=abs(raw_amount_value) if raw_amount_value is not None else None,
            tax_amount=abs(raw_tax_value) if raw_tax_value is not None else None,
            total_amount=abs(raw_total_value) if raw_total_value is not None else None,
            rate=self.get_settings().get("tax", {}).get("vat_rate", 0.01),
            price_tax_mode=normalized["price_tax_mode"],
        )
        normalized.update({key: round(value * sign, 2) for key, value in split.items()})
        normalized["sign"] = sign
        if abs(normalized["total_amount"]) < 0.01:
            raise ValueError("发票或未开票收入的价税合计必须大于0")
        if normalized["invoice_type"] == "销项":
            normalized["deductible"] = False
        if self.is_enterprise and normalized["invoice_type"] == "进项":
            normalized["deductible"] = False
        normalized["original_invoice_no"] = str(
            normalized.get("original_invoice_no", "")
        ).strip()
        if normalized["document_type"] == "红字发票" and not normalized["original_invoice_no"]:
            normalized["review_note"] = "红字发票未填写原蓝字发票号码，请人工核对"
        key = (
            str(normalized.get("invoice_code", "")),
            str(normalized.get("invoice_no", "")),
        )
        normalized_key = invoice_identity_key(normalized)
        same_id_index = next(
            (
                index for index, record in enumerate(records)
                if normalized["id"] == record.get("id")
            ),
            None,
        )
        same_key_index = next(
            (
                index for index, record in enumerate(records)
                if normalized_key and invoice_keys_compatible(
                    normalized_key, invoice_identity_key(record)
                )
            ),
            None,
        )
        if (
            same_id_index is not None
            and same_key_index is not None
            and same_id_index != same_key_index
        ):
            raise ValueError(
                "发票ID与另一条登记记录的身份冲突，禁止合并两条不同发票"
            )
        replaced = False
        index = same_id_index if same_id_index is not None else same_key_index
        if index is not None:
            record = records[index]
            existing_version = int(record.get("version") or 1)
            old_invoice_period = str(record.get("invoice_date", ""))[:7]
            if len(old_invoice_period) == 7:
                self._assert_period_editable(old_invoice_period)
            existing_key = invoice_identity_key(record)
            if same_id_index is not None:
                if existing_key is not None and not invoice_keys_compatible(
                    normalized_key, existing_key
                ):
                    raise ValueError("发票ID已存在但票据身份不一致，禁止覆盖原发票")
                if existing_key is not None and normalized_key is None:
                    raise ValueError("已登记发票号码不能被清空，禁止覆盖原发票")
            normalized["id"] = record.get("id", normalized["id"])
            normalized["version"] = existing_version + 1
            records[index] = normalized
            replaced = True
        if not replaced:
            records.append(normalized)
        records.sort(key=lambda row: (
            str(row.get("invoice_date", "")), str(row.get("invoice_type", "")),
            str(row.get("invoice_no", "")),
        ))
        return normalized, records

    def upsert_invoice(self, invoice: Dict[str, Any]) -> Dict[str, Any]:
        with self._immediate_transaction():
            records = self.list_invoices()
            normalized_input = dict(invoice)
            raw_id = normalized_input.get("id")
            normalized_input["id"] = (
                str(raw_id).strip()
                if raw_id is not None and str(raw_id).strip()
                else ""
            )
            if not normalized_input["id"]:
                normalized_input.pop("id", None)
            incoming_key = invoice_identity_key(normalized_input)
            incoming_id = str(normalized_input.get("id") or "")
            posted = self.posted_invoice_registry()
            for record in records:
                matches_id = incoming_id and str(record.get("id") or "") == incoming_id
                matches_key = incoming_key and invoice_keys_compatible(
                    incoming_key, invoice_identity_key(record)
                )
                if not (matches_id or matches_key):
                    continue
                old_key = invoice_identity_key(record)
                if old_key and posted.contains(old_key):
                    raise ValueError(
                        "该发票已经入账，不能通过登记接口直接修改；请先反过账"
                    )
                if matches_id and (
                    str(record.get("voucher_no") or "").strip()
                    or str(record.get("posting_request_id") or "").strip()
                ):
                    raise ValueError(
                        "该发票已经入账，不能通过登记接口直接修改；请先反过账"
                    )
                supplied_version = normalized_input.get("version")
                expected_version = int(record.get("version") or 1)
                if (
                    supplied_version is None
                    or isinstance(supplied_version, bool)
                    or int(supplied_version) != expected_version
                ):
                    raise ValueError(
                        "修改未入账发票登记必须携带当前 version，"
                        f"当前版本为 {expected_version}"
                    )
            normalized, records = self._prepare_invoice_record(
                normalized_input, records
            )
            self._write_json(self.invoices_path, records)
            return normalized

    def delete_invoice(self, record_id: str):
        with self._immediate_transaction():
            records = self.list_invoices()
            target = next(
                (record for record in records if record.get("id") == record_id),
                None,
            )
            if target is not None:
                period = str(target.get("invoice_date", ""))[:7]
                if len(period) == 7:
                    self._assert_period_editable(period)
                key = invoice_identity_key(target)
                if (
                    (key and self.posted_invoice_registry().contains(key))
                    or str(target.get("voucher_no") or "").strip()
                    or str(target.get("posting_request_id") or "").strip()
                ):
                    raise ValueError(
                        "该发票已经入账或存在入账请求历史，不能直接删除；请先走反过账/更正流程"
                    )
            self._write_json(
                self.invoices_path,
                [record for record in records if record.get("id") != record_id],
            )

    def list_tax_adjustments(self, periods: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        records = [dict(row) for row in self._read_json(self.tax_adjustments_path, [])]
        if periods is not None:
            allowed = {str(value) for value in periods}
            records = [row for row in records if str(row.get("period", "")) in allowed]
        return records

    @_serialized_store_method
    def upsert_tax_adjustment(self, adjustment: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(adjustment)
        period = str(row.get("period", "")).strip()
        _month_index(period)
        self._assert_period_editable(period)
        direction = str(row.get("direction", "调增")).strip()
        if direction not in {"调增", "调减", "弥补以前年度亏损", "已预缴所得税"}:
            raise ValueError("纳税调整方向无效")
        amount = abs(_money(row.get("amount")))
        if amount <= 0:
            raise ValueError("纳税调整金额必须大于0")
        normalized = {
            "id": row.get("id") or uuid.uuid4().hex,
            "period": period,
            "tax_type": str(row.get("tax_type", "企业所得税")).strip(),
            "category": str(row.get("category", "其他调整")).strip() or "其他调整",
            "direction": direction,
            "amount": amount,
            "basis": str(row.get("basis", "")).strip(),
            "note": str(row.get("note", "")).strip(),
            "updated_at": _now(),
        }
        records = self.list_tax_adjustments()
        for index, existing in enumerate(records):
            if existing.get("id") == normalized["id"]:
                self._assert_period_editable(str(existing.get("period", "")))
                records[index] = normalized
                break
        else:
            records.append(normalized)
        records.sort(key=lambda item: (item.get("period", ""), item.get("direction", "")))
        self._write_json(self.tax_adjustments_path, records)
        return normalized

    @_serialized_store_method
    def delete_tax_adjustment(self, record_id: str):
        records = self.list_tax_adjustments()
        for record in records:
            if record.get("id") == record_id:
                self._assert_period_editable(str(record.get("period", "")))
        self._write_json(
            self.tax_adjustments_path,
            [record for record in records if record.get("id") != record_id],
        )

    def list_stamp_duty_items(self, periods: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        records = [dict(row) for row in self._read_json(self.stamp_duty_path, [])]
        if periods is not None:
            allowed = {str(value) for value in periods}
            records = [row for row in records if str(row.get("period", "")) in allowed]
        return records

    @_serialized_store_method
    def upsert_stamp_duty_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(item)
        period = str(row.get("period", "")).strip()
        _month_index(period)
        self._assert_period_editable(period)
        taxable_amount = abs(_money(row.get("taxable_amount", row.get("amount"))))
        try:
            rate = float(row.get("rate", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("印花税税率必须是数字")
        if taxable_amount <= 0 or rate <= 0 or rate > 1:
            raise ValueError("印花税计税金额必须大于0，税率应在0%至100%之间")
        normalized = {
            "id": row.get("id") or uuid.uuid4().hex,
            "period": period,
            "item": str(row.get("item", "买卖合同")).strip() or "买卖合同",
            "taxable_amount": taxable_amount,
            "amount": taxable_amount,
            "rate": rate,
            "counterparty": str(row.get("counterparty", "")).strip(),
            "contract_no": str(row.get("contract_no", "")).strip(),
            "note": str(row.get("note", "")).strip(),
            "updated_at": _now(),
        }
        records = self.list_stamp_duty_items()
        for index, existing in enumerate(records):
            if existing.get("id") == normalized["id"]:
                self._assert_period_editable(str(existing.get("period", "")))
                records[index] = normalized
                break
        else:
            records.append(normalized)
        records.sort(key=lambda value: (value.get("period", ""), value.get("item", "")))
        self._write_json(self.stamp_duty_path, records)
        return normalized

    @_serialized_store_method
    def delete_stamp_duty_item(self, record_id: str):
        records = self.list_stamp_duty_items()
        for record in records:
            if record.get("id") == record_id:
                self._assert_period_editable(str(record.get("period", "")))
        self._write_json(
            self.stamp_duty_path,
            [record for record in records if record.get("id") != record_id],
        )

    def list_drafts(self) -> List[Dict[str, Any]]:
        return [dict(record) for record in self._read_json(self.drafts_path, [])]

    def add_draft(self, draft: Dict[str, Any]) -> Dict[str, Any]:
        return self.add_drafts([draft])[0]

    @_serialized_store_method
    def add_drafts(self, records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Atomically upsert multiple drafts with one data-file write."""
        drafts = self.list_drafts()
        index_by_id = {
            str(existing.get("id", "")): index
            for index, existing in enumerate(drafts)
            if existing.get("id")
        }
        saved = []
        saved_at = _now()
        for draft in records:
            record = dict(draft)
            record.setdefault("id", uuid.uuid4().hex)
            record["saved_at"] = saved_at
            record_id = str(record["id"])
            if record_id in index_by_id:
                drafts[index_by_id[record_id]] = record
            else:
                index_by_id[record_id] = len(drafts)
                drafts.append(record)
            saved.append(record)
        if saved:
            self._write_json(self.drafts_path, drafts)
        return saved

    def delete_draft(self, draft_id: str):
        self.delete_drafts([draft_id])

    @_serialized_store_method
    def delete_drafts(self, draft_ids: Iterable[str]):
        ids = {str(draft_id) for draft_id in draft_ids if draft_id}
        if not ids:
            return
        self._write_json(
            self.drafts_path,
            [draft for draft in self.list_drafts() if str(draft.get("id")) not in ids],
        )

    def list_opening_balances(self, period: Optional[str] = None) -> List[Dict[str, Any]]:
        records = [dict(row) for row in self._read_json(self.opening_balances_path, [])]
        if period:
            records = [row for row in records if row.get("period") == period]
        return records

    @_serialized_store_method
    def upsert_opening_balance(self, balance: Dict[str, Any]) -> Dict[str, Any]:
        record = dict(balance)
        period = str(record.get("period", "")).strip()
        _month_index(period)
        self._assert_period_editable(period)
        subject = str(record.get("subject", "")).strip()
        if not subject:
            raise ValueError("期初余额科目不能为空")
        debit = _money(record.get("debit_balance"))
        credit = _money(record.get("credit_balance"))
        if debit and credit:
            raise ValueError("同一科目期初余额不能同时在借方和贷方")
        if not debit and not credit:
            raise ValueError("期初余额必须大于0")
        normalized = {
            "id": record.get("id") or uuid.uuid4().hex,
            "period": period,
            "subject": subject,
            "subject_code": subject_code(subject),
            "debit_balance": debit,
            "credit_balance": credit,
            "note": str(record.get("note", "")).strip(),
            "updated_at": _now(),
        }
        records = self.list_opening_balances()
        other_periods = sorted({
            str(row.get("period") or "")
            for row in records
            if str(row.get("period") or "") != period
            and (
                _money(row.get("debit_balance")) != 0
                or _money(row.get("credit_balance")) != 0
            )
        })
        if other_periods:
            raise ValueError(
                "当前版本仅支持一个正式开账期间的期初余额；"
                f"已存在 {other_periods[0]}，请先清空原期初再设置 {period}"
            )
        for index, existing in enumerate(records):
            same_id = existing.get("id") == normalized["id"]
            same_key = existing.get("period") == period and existing.get("subject") == subject
            if same_id or same_key:
                self._assert_period_editable(str(existing.get("period", "")))
                normalized["id"] = existing.get("id", normalized["id"])
                records[index] = normalized
                break
        else:
            records.append(normalized)
        records.sort(key=lambda row: (row.get("period", ""), row.get("subject_code", ""), row.get("subject", "")))
        self._write_json(self.opening_balances_path, records)
        return normalized

    @_serialized_store_method
    def delete_opening_balance(self, record_id: str):
        records = self.list_opening_balances()
        for record in records:
            if record.get("id") == record_id:
                self._assert_period_editable(str(record.get("period", "")))
        self._write_json(
            self.opening_balances_path,
            [record for record in records if record.get("id") != record_id],
        )

    def opening_balance_totals(self, period: str) -> Dict[str, float]:
        records = self.list_opening_balances(period)
        debit = sum(_money(row.get("debit_balance")) for row in records)
        credit = sum(_money(row.get("credit_balance")) for row in records)
        return {
            "debit": round(debit, 2),
            "credit": round(credit, 2),
            "difference": round(debit - credit, 2),
        }

    def opening_balances_for_period(self, report_period: str) -> List[Dict[str, Any]]:
        target = _month_index(report_period)
        available = sorted({
            row.get("period", "") for row in self.list_opening_balances()
            if row.get("period") and _month_index(row["period"]) <= target
        })
        return self.list_opening_balances(available[-1]) if available else []

    def list_bank_transactions(self, period: Optional[str] = None) -> List[Dict[str, Any]]:
        records = [dict(row) for row in self._read_json(self.bank_transactions_path, [])]
        if period:
            records = [row for row in records if str(row.get("date", ""))[:7] == period]
        return records

    @staticmethod
    def _bank_fingerprint(record: Dict[str, Any]) -> str:
        raw = "|".join((
            str(record.get("date", "")), str(record.get("direction", "")),
            f"{_money(record.get('amount')):.2f}", str(record.get("summary", "")).strip(),
            str(record.get("counterparty", "")).strip(),
            str(record.get("account", "")).strip(),
        ))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @_serialized_store_method
    def import_bank_transactions(self, transactions: Iterable[Dict[str, Any]]) -> Dict[str, int]:
        records = self.list_bank_transactions()
        fingerprints = {row.get("fingerprint") for row in records}
        imported = 0
        skipped = 0
        for raw in transactions:
            row = dict(raw)
            transaction_date = str(row.get("date", "")).strip()
            try:
                datetime.strptime(transaction_date, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"银行流水日期格式错误：{transaction_date}")
            self._assert_period_editable(transaction_date[:7])
            direction = str(row.get("direction", "")).strip()
            if direction not in ("收入", "支出"):
                raise ValueError("银行流水方向必须为“收入”或“支出”")
            amount = _money(row.get("amount"))
            if amount <= 0:
                raise ValueError("银行流水金额必须大于0")
            normalized = {
                "id": row.get("id") or uuid.uuid4().hex,
                "date": transaction_date,
                "direction": direction,
                "amount": amount,
                "summary": str(row.get("summary", "")).strip(),
                "counterparty": str(row.get("counterparty", "")).strip(),
                "account": str(row.get("account", "")).strip(),
                "balance": _money(row.get("balance")),
                "status": str(row.get("status", "未匹配")),
                "voucher_no": str(row.get("voucher_no", "")),
                "voucher_line_id": str(row.get("voucher_line_id", "")),
                "cash_flow_category": str(row.get("cash_flow_category", "")),
                "source_file": str(row.get("source_file", "")),
                "imported_at": str(row.get("imported_at") or _now()),
            }
            normalized["fingerprint"] = self._bank_fingerprint(normalized)
            if normalized["fingerprint"] in fingerprints:
                skipped += 1
                continue
            records.append(normalized)
            fingerprints.add(normalized["fingerprint"])
            imported += 1
        records.sort(key=lambda row: (row.get("date", ""), row.get("imported_at", "")))
        self._write_json(self.bank_transactions_path, records)
        return {"imported": imported, "skipped": skipped}

    @_serialized_store_method
    def delete_bank_transactions(self, record_ids: Iterable[str]):
        ids = set(record_ids)
        records = self.list_bank_transactions()
        for record in records:
            if record.get("id") in ids:
                self._assert_period_editable(str(record.get("date", ""))[:7])
        self._write_json(
            self.bank_transactions_path,
            [record for record in records if record.get("id") not in ids],
        )

    @_serialized_store_method
    def auto_reconcile_bank_transactions(self, period: str,
                                         tolerance_days: int = 3) -> Dict[str, int]:
        _month_index(period)
        self._assert_period_editable(period)
        records = self.list_bank_transactions()
        bank_lines = [
            row for row in self.list_vouchers()
            if row.get("period") == period and "银行存款" in str(row.get("subject", ""))
        ]
        used_line_ids = {
            row.get("voucher_line_id") for row in records if row.get("voucher_line_id")
        }
        matched = 0
        for transaction in records:
            if str(transaction.get("date", ""))[:7] != period or transaction.get("voucher_no"):
                continue
            transaction_date = datetime.strptime(transaction["date"], "%Y-%m-%d").date()
            amount = _money(transaction.get("amount"))
            candidates = []
            for line in bank_lines:
                if line.get("id") in used_line_ids:
                    continue
                ledger_amount = _money(line.get("debit" if transaction["direction"] == "收入" else "credit"))
                if abs(ledger_amount - amount) >= 0.01:
                    continue
                try:
                    ledger_date = datetime.strptime(str(line.get("date", "")), "%Y-%m-%d").date()
                except ValueError:
                    continue
                days = abs((ledger_date - transaction_date).days)
                if days <= tolerance_days:
                    description = str(line.get("description", ""))
                    text_bonus = 0 if (
                        transaction.get("summary") and transaction["summary"] in description
                    ) else 1
                    candidates.append((days, text_bonus, str(line.get("voucher_no", "")), line))
            if not candidates:
                continue
            line = sorted(candidates, key=lambda item: item[:3])[0][3]
            transaction["voucher_no"] = line.get("voucher_no", "")
            transaction["voucher_line_id"] = line.get("id", "")
            transaction["status"] = "自动匹配"
            transaction["matched_at"] = _now()
            used_line_ids.add(line.get("id"))
            matched += 1
        self._write_json(self.bank_transactions_path, records)
        return {
            "matched": matched,
            "unmatched": sum(
                1 for row in records
                if str(row.get("date", ""))[:7] == period and not row.get("voucher_no")
            ),
        }

    @_serialized_store_method
    def set_bank_match(self, transaction_id: str, voucher_no: str = ""):
        records = self.list_bank_transactions()
        voucher_no = str(voucher_no).strip()
        changed = False
        for record in records:
            if record.get("id") != transaction_id:
                continue
            self._assert_period_editable(str(record.get("date", ""))[:7])
            voucher_lines = []
            if voucher_no:
                used_line_ids = {
                    row.get("voucher_line_id") for row in records
                    if row.get("id") != transaction_id and row.get("voucher_line_id")
                }
                amount_key = "debit" if record.get("direction") == "收入" else "credit"
                voucher_lines = [
                    row for row in self.list_vouchers()
                    if row.get("voucher_no") == voucher_no
                    and "银行存款" in str(row.get("subject", ""))
                    and row.get("id") not in used_line_ids
                    and abs(_money(row.get(amount_key)) - _money(record.get("amount"))) < 0.01
                ]
                if not voucher_lines:
                    raise ValueError("所选凭证没有方向和金额一致的可用银行存款分录")
                voucher_lines.sort(key=lambda row: abs(
                    (datetime.strptime(str(row.get("date", "")), "%Y-%m-%d").date()
                     - datetime.strptime(str(record.get("date", "")), "%Y-%m-%d").date()).days
                ))
            record["voucher_no"] = voucher_no
            record["voucher_line_id"] = voucher_lines[0].get("id", "") if voucher_lines else ""
            record["status"] = "手工匹配" if voucher_no else "未匹配"
            record["matched_at"] = _now() if voucher_no else ""
            changed = True
            break
        if not changed:
            raise ValueError("未找到银行流水")
        self._write_json(self.bank_transactions_path, records)

    @_serialized_store_method
    def set_bank_cash_flow_category(self, transaction_id: str, category: str = ""):
        category = str(category).strip()
        if category and category not in CASH_FLOW_CATEGORIES:
            raise ValueError("无效的现金流量项目")
        records = self.list_bank_transactions()
        changed = False
        for record in records:
            if record.get("id") != transaction_id:
                continue
            self._assert_period_editable(str(record.get("date", ""))[:7])
            expected = (
                CASH_FLOW_RECEIPT_CATEGORIES
                if record.get("direction") == "收入"
                else CASH_FLOW_PAYMENT_CATEGORIES
            )
            if category and category not in expected:
                raise ValueError("现金流量项目与银行流水收支方向不一致")
            record["cash_flow_category"] = category
            record["updated_at"] = _now()
            changed = True
            break
        if not changed:
            raise ValueError("未找到银行流水")
        self._write_json(self.bank_transactions_path, records)

    @staticmethod
    def cash_flow_category_options(direction: str = "") -> List[str]:
        if direction == "收入":
            keys = CASH_FLOW_RECEIPT_CATEGORIES
        elif direction == "支出":
            keys = CASH_FLOW_PAYMENT_CATEGORIES
        else:
            keys = CASH_FLOW_CATEGORIES
        return [
            label for key, label in CASH_FLOW_CATEGORIES.items()
            if key in keys
        ]

    @staticmethod
    def cash_flow_category_key(label: str) -> str:
        label = str(label).strip()
        for key, value in CASH_FLOW_CATEGORIES.items():
            if value == label:
                return key
        return label if label in CASH_FLOW_CATEGORIES else ""

    def list_payroll(self, period: Optional[str] = None) -> List[Dict[str, Any]]:
        records = [dict(row) for row in self._read_json(self.payroll_path, [])]
        if period:
            records = [row for row in records if row.get("period") == period]
        return records

    @_serialized_store_method
    def upsert_payroll(self, payroll: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(payroll)
        period = str(row.get("period", "")).strip()
        _month_index(period)
        self._assert_period_editable(period)
        employee = str(row.get("employee_name", "")).strip()
        if not employee:
            raise ValueError("员工姓名不能为空")
        gross = _money(row.get("gross_salary"))
        if gross <= 0:
            raise ValueError("应发工资必须大于0")
        social_personal = _money(row.get("social_personal"))
        housing_personal = _money(row.get("housing_personal"))
        income_tax = _money(row.get("income_tax"))
        deductions = social_personal + housing_personal + income_tax
        if deductions > gross:
            raise ValueError("个人承担社保、公积金和个税合计不能大于应发工资")
        normalized = {
            "id": row.get("id") or uuid.uuid4().hex,
            "period": period,
            "employee_name": employee,
            "gross_salary": gross,
            "social_personal": social_personal,
            "housing_personal": housing_personal,
            "income_tax": income_tax,
            "net_salary": round(gross - deductions, 2),
            "social_company": _money(row.get("social_company")),
            "housing_company": _money(row.get("housing_company")),
            "pay_date": str(row.get("pay_date") or _period_end(period)),
            "status": str(row.get("status", "未计提")),
            "voucher_no": str(row.get("voucher_no", "")),
            "note": str(row.get("note", "")).strip(),
            "updated_at": _now(),
        }
        records = self.list_payroll()
        for index, existing in enumerate(records):
            same_id = existing.get("id") == normalized["id"]
            same_key = existing.get("period") == period and existing.get("employee_name") == employee
            if same_id or same_key:
                self._assert_period_editable(str(existing.get("period", "")))
                if existing.get("voucher_no"):
                    raise ValueError("该工资记录已生成凭证，不能再修改")
                normalized["id"] = existing.get("id", normalized["id"])
                records[index] = normalized
                break
        else:
            records.append(normalized)
        records.sort(key=lambda item: (item.get("period", ""), item.get("employee_name", "")))
        self._write_json(self.payroll_path, records)
        return normalized

    @_serialized_store_method
    def delete_payroll(self, record_id: str):
        records = self.list_payroll()
        for record in records:
            if record.get("id") == record_id:
                self._assert_period_editable(record.get("period", ""))
                if record.get("voucher_no"):
                    raise ValueError("该工资记录已经生成凭证，不能直接删除")
        self._write_json(
            self.payroll_path,
            [record for record in records if record.get("id") != record_id],
        )

    def post_payroll_voucher(self, record_id: str) -> str:
        if self.profile_key != "enterprise":
            raise ValueError("事业单位工资涉及财务会计与预算会计，请使用手工凭证录入")
        with self._immediate_transaction():
            records = self.list_payroll()
            payroll = next((row for row in records if row.get("id") == record_id), None)
            if not payroll:
                raise ValueError("未找到工资记录")
            if payroll.get("voucher_no"):
                raise ValueError(f"已生成凭证：{payroll['voucher_no']}")
            period = payroll["period"]
            self._assert_period_editable(period)
            total_cost = round(
                _money(payroll.get("gross_salary"))
                + _money(payroll.get("social_company"))
                + _money(payroll.get("housing_company")), 2,
            )
            social_housing_payable = round(
                _money(payroll.get("social_personal"))
                + _money(payroll.get("housing_personal"))
                + _money(payroll.get("social_company"))
                + _money(payroll.get("housing_company")), 2,
            )
            income_tax_payable = _money(payroll.get("income_tax"))
            description = f"计提{period}工资社保-{payroll['employee_name']}"
            lines = [
                {"subject": self.management_expense_subject, "debit": total_cost,
                 "description": description, "source": "payroll"},
                {"subject": "2211 应付职工薪酬", "credit": payroll["net_salary"],
                 "description": description, "source": "payroll"},
            ]
            if social_housing_payable > 0:
                lines.append({
                    "subject": "2241 其他应付款", "credit": social_housing_payable,
                    "description": description, "source": "payroll",
                })
            if income_tax_payable > 0:
                lines.append({
                    "subject": "2221 应交税费", "credit": income_tax_payable,
                    "description": description, "source": "payroll",
                })
            voucher_date = payroll.get("pay_date") or _period_end(period)
            try:
                datetime.strptime(voucher_date, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("工资发放日期应为 YYYY-MM-DD 格式") from exc
            self._assert_period_editable(voucher_date[:7])
            ledger = self.list_vouchers(include_unposted=True)
            voucher_no = self.next_voucher_no(voucher_date)
            added = self._normalize_voucher_lines(lines, voucher_no, voucher_date)
            ledger.extend(added)
            ledger.sort(key=lambda row: (
                str(row.get("date", "")), str(row.get("voucher_no", "")),
                int(row.get("line_no", 0)),
            ))
            payroll["voucher_no"] = voucher_no
            payroll["status"] = "已计提"
            payroll["updated_at"] = _now()
            self._write_json_documents({
                self.ledger_path: ledger,
                self.payroll_path: records,
            })
            return voucher_no

    def list_fixed_assets(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self._read_json(self.fixed_assets_path, [])]

    @_serialized_store_method
    def upsert_fixed_asset(self, asset: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(asset)
        name = str(row.get("asset_name", "")).strip()
        if not name:
            raise ValueError("资产名称不能为空")
        purchase_date = str(row.get("purchase_date", "")).strip()
        try:
            datetime.strptime(purchase_date, "%Y-%m-%d")
        except ValueError:
            raise ValueError("购置日期应为 YYYY-MM-DD 格式")
        cost = _money(row.get("original_cost"))
        useful_months = int(row.get("useful_months") or 0)
        residual_rate = float(row.get("residual_rate") or 0)
        if cost <= 0 or useful_months <= 0:
            raise ValueError("资产原值和使用月数必须大于0")
        if not math.isfinite(residual_rate) or not 0 <= residual_rate < 1:
            raise ValueError("预计净残值率应在0%到100%之间")
        start_period = str(row.get("depreciation_start_period", "")).strip()
        _month_index(start_period)
        self._assert_period_editable(purchase_date[:7])
        self._assert_period_editable(start_period)
        normalized = {
            "id": row.get("id") or uuid.uuid4().hex,
            "asset_name": name,
            "category": str(row.get("category", "办公设备")),
            "purchase_date": purchase_date,
            "original_cost": cost,
            "residual_rate": round(residual_rate, 6),
            "useful_months": useful_months,
            "depreciation_start_period": start_period,
            "monthly_depreciation": round(cost * (1 - residual_rate) / useful_months, 2),
            "asset_subject": str(row.get("asset_subject", "1601 固定资产")),
            "depreciation_subject": str(row.get("depreciation_subject", "1602 累计折旧")),
            "expense_subject": str(
                row.get("expense_subject", self.management_expense_subject)
            ),
            "status": str(row.get("status", "使用中")),
            "posted_periods": list(row.get("posted_periods", [])),
            "depreciation_vouchers": dict(row.get("depreciation_vouchers", {})),
            "note": str(row.get("note", "")).strip(),
            "updated_at": _now(),
        }
        records = self.list_fixed_assets()
        for index, existing in enumerate(records):
            if existing.get("id") == normalized["id"]:
                self._assert_period_editable(
                    str(existing.get("purchase_date", ""))[:7]
                )
                old_start = str(existing.get("depreciation_start_period", ""))
                if old_start:
                    self._assert_period_editable(old_start)
                if existing.get("posted_periods"):
                    raise ValueError("该资产已经计提折旧，不能修改折旧参数")
                normalized["posted_periods"] = list(existing.get("posted_periods", []))
                normalized["depreciation_vouchers"] = dict(existing.get("depreciation_vouchers", {}))
                records[index] = normalized
                break
        else:
            records.append(normalized)
        records.sort(key=lambda item: (item.get("purchase_date", ""), item.get("asset_name", "")))
        self._write_json(self.fixed_assets_path, records)
        return normalized

    @_serialized_store_method
    def delete_fixed_asset(self, record_id: str):
        records = self.list_fixed_assets()
        for record in records:
            if record.get("id") != record_id:
                continue
            self._assert_period_editable(str(record.get("purchase_date", ""))[:7])
            if record.get("posted_periods"):
                raise ValueError("该资产已经计提折旧，不能直接删除")
        self._write_json(
            self.fixed_assets_path,
            [record for record in records if record.get("id") != record_id],
        )

    def depreciation_schedule(self, period: str) -> List[Dict[str, Any]]:
        target_index = _month_index(period)
        schedule = []
        for asset in self.list_fixed_assets():
            start_index = _month_index(asset.get("depreciation_start_period", ""))
            month_number = target_index - start_index + 1
            eligible = (
                asset.get("status") == "使用中"
                and 1 <= month_number <= int(asset.get("useful_months", 0))
            )
            monthly = _money(asset.get("monthly_depreciation"))
            accumulated_months = max(0, min(month_number, int(asset.get("useful_months", 0))))
            depreciable = _money(asset.get("original_cost")) * (1 - float(asset.get("residual_rate", 0)))
            previous_months = max(0, min(month_number - 1, int(asset.get("useful_months", 0))))
            previous_accumulated = round(
                min(depreciable, previous_months * monthly), 2
            )
            if eligible and month_number == int(asset.get("useful_months", 0)):
                # The final period absorbs cumulative rounding so the asset
                # reaches exactly depreciable cost (never off by one cent).
                amount = round(depreciable - previous_accumulated, 2)
                accumulated = round(depreciable, 2)
            else:
                amount = monthly if eligible else 0.0
                accumulated = round(
                    previous_accumulated + amount
                    if eligible
                    else min(depreciable, previous_months * monthly),
                    2,
                )
            schedule.append({
                **asset,
                "period": period,
                "month_number": max(0, month_number),
                "depreciation_amount": round(amount, 2),
                "accumulated_depreciation": round(accumulated, 2),
                "net_book_value": round(_money(asset.get("original_cost")) - accumulated, 2),
                "posted": period in asset.get("posted_periods", []),
                "voucher_no": asset.get("depreciation_vouchers", {}).get(period, ""),
            })
        return schedule

    def post_depreciation_voucher(self, period: str) -> str:
        if self.profile_key != "enterprise":
            raise ValueError("事业单位固定资产折旧科目规则不同，请使用手工凭证录入")
        with self._immediate_transaction():
            self._assert_period_editable(period)
            schedule = [
                row for row in self.depreciation_schedule(period)
                if row.get("depreciation_amount", 0) > 0 and not row.get("posted")
            ]
            if not schedule:
                raise ValueError("本期没有待计提的固定资产折旧")
            debits: Dict[str, float] = {}
            credits: Dict[str, float] = {}
            for row in schedule:
                debits[row["expense_subject"]] = round(
                    debits.get(row["expense_subject"], 0)
                    + row["depreciation_amount"], 2
                )
                credits[row["depreciation_subject"]] = round(
                    credits.get(row["depreciation_subject"], 0)
                    + row["depreciation_amount"], 2
                )
            description = f"计提{period}固定资产折旧"
            lines = [
                {"subject": subject, "debit": amount,
                 "description": description, "source": "depreciation"}
                for subject, amount in debits.items()
            ] + [
                {"subject": subject, "credit": amount,
                 "description": description, "source": "depreciation"}
                for subject, amount in credits.items()
            ]
            ledger = self.list_vouchers(include_unposted=True)
            voucher_date = _period_end(period)
            voucher_no = self.next_voucher_no(voucher_date)
            added = self._normalize_voucher_lines(lines, voucher_no, voucher_date)
            ledger.extend(added)
            ledger.sort(key=lambda row: (
                str(row.get("date", "")), str(row.get("voucher_no", "")),
                int(row.get("line_no", 0)),
            ))
            assets = self.list_fixed_assets()
            asset_ids = {row["id"] for row in schedule}
            for asset in assets:
                if asset.get("id") not in asset_ids:
                    continue
                asset.setdefault("posted_periods", []).append(period)
                asset["posted_periods"] = sorted(set(asset["posted_periods"]))
                asset.setdefault("depreciation_vouchers", {})[period] = voucher_no
                asset["updated_at"] = _now()
            self._write_json_documents({
                self.ledger_path: ledger,
                self.fixed_assets_path: assets,
            })
            return voucher_no

    @staticmethod
    def _split_signed_balance(value: float) -> Dict[str, float]:
        return {
            "debit": round(max(value, 0.0), 2),
            "credit": round(max(-value, 0.0), 2),
        }

    def _balance_snapshot(self, report_period: str,
                          include_report_period: bool) -> Dict[tuple, float]:
        _month_index(report_period)
        opening = self.opening_balances_for_period(report_period)
        opening_period = opening[0].get("period", "") if opening else ""
        signed: Dict[tuple, float] = {}
        for row in opening:
            key = (str(row.get("subject_code", "")), str(row.get("subject", "")))
            signed[key] = signed.get(key, 0.0) + _money(row.get("debit_balance"))
            signed[key] -= _money(row.get("credit_balance"))
        for row in self.list_vouchers():
            voucher_period = str(row.get("period", ""))
            if opening_period and voucher_period < opening_period:
                continue
            if voucher_period > report_period:
                continue
            if not include_report_period and voucher_period == report_period:
                continue
            key = (str(row.get("subject_code", "")), str(row.get("subject", "")))
            signed[key] = signed.get(key, 0.0) + _money(row.get("debit"))
            signed[key] -= _money(row.get("credit"))
        return {key: round(value, 2) for key, value in signed.items()}

    def account_balances(self, report_period: str) -> List[Dict[str, Any]]:
        """Return report-period, year-to-date, and balance-sheet audit data."""
        _month_index(report_period)
        year_start = f"{report_period[:4]}-01"
        period_opening = self._balance_snapshot(report_period, False)
        year_opening = self._balance_snapshot(year_start, False)
        ending = self._balance_snapshot(report_period, True)
        current_moves: Dict[tuple, Dict[str, float]] = {}
        ytd_moves: Dict[tuple, Dict[str, float]] = {}
        for row in self.list_vouchers():
            voucher_period = str(row.get("period", ""))
            if row.get("source") == "period_close":
                continue
            key = (str(row.get("subject_code", "")), str(row.get("subject", "")))
            if voucher_period == report_period:
                movement = current_moves.setdefault(key, {"debit": 0.0, "credit": 0.0})
                movement["debit"] += _money(row.get("debit"))
                movement["credit"] += _money(row.get("credit"))
            if year_start <= voucher_period <= report_period:
                movement = ytd_moves.setdefault(key, {"debit": 0.0, "credit": 0.0})
                movement["debit"] += _money(row.get("debit"))
                movement["credit"] += _money(row.get("credit"))

        keys = set(period_opening) | set(year_opening) | set(ending)
        keys.update(current_moves)
        keys.update(ytd_moves)
        rows = []
        for code, subject in sorted(keys, key=lambda item: (item[0], item[1])):
            key = (code, subject)
            year_balance = self._split_signed_balance(year_opening.get(key, 0.0))
            opening_balance = self._split_signed_balance(period_opening.get(key, 0.0))
            ending_balance = self._split_signed_balance(ending.get(key, 0.0))
            current = current_moves.get(key, {})
            ytd = ytd_moves.get(key, {})
            rows.append({
                "subject_code": code,
                "subject": subject,
                "year_opening_debit": year_balance["debit"],
                "year_opening_credit": year_balance["credit"],
                "opening_debit": opening_balance["debit"],
                "opening_credit": opening_balance["credit"],
                "period_debit": round(current.get("debit", 0.0), 2),
                "period_credit": round(current.get("credit", 0.0), 2),
                "ytd_debit": round(ytd.get("debit", 0.0), 2),
                "ytd_credit": round(ytd.get("credit", 0.0), 2),
                "ending_debit": ending_balance["debit"],
                "ending_credit": ending_balance["credit"],
            })
        return rows

    @staticmethod
    def _is_cash_line(row: Dict[str, Any]) -> bool:
        code = str(row.get("subject_code", ""))
        subject = str(row.get("subject", ""))
        return code in ("1001", "1002", "1012") or any(
            name in subject for name in ("库存现金", "银行存款", "其他货币资金")
        )

    def _infer_cash_flow_category(self, direction: str,
                                  counterparts: List[Dict[str, Any]]) -> tuple:
        categories = set()
        for row in counterparts:
            code = str(row.get("subject_code", ""))
            subject = str(row.get("subject", ""))
            if direction == "收入":
                if "投资收益" in subject:
                    categories.add("investing_income_receipt")
                elif code in ("1101", "1501", "1511") or "投资" in subject:
                    categories.add("investing_recovery_receipt")
                elif code in ("1606", "1701", "1801") or "固定资产清理" in subject:
                    categories.add("investing_disposal_receipt")
                elif code in ("2001", "2501") or "借款" in subject:
                    categories.add("financing_borrowing_receipt")
                elif code in ("3001", "3002", "4001", "4002") or any(
                    word in subject for word in ("实收资本", "资本公积")
                ):
                    categories.add("financing_capital_receipt")
                elif (
                    "收入" in subject
                    or code in self.standard_code_set["operating_revenue"]
                ):
                    categories.add("operating_sales_receipt")
                else:
                    categories.add("operating_other_receipt")
            else:
                if code == "2211" or "职工薪酬" in subject:
                    categories.add("operating_payroll_payment")
                elif code == "2221" or "应交税费" in subject:
                    categories.add("operating_tax_payment")
                elif code in ("1101", "1501", "1511") or "投资" in subject:
                    categories.add("investing_investment_payment")
                elif code in ("1601", "1604", "1701", "1801") or any(
                    word in subject for word in ("固定资产", "在建工程", "无形资产")
                ):
                    categories.add("investing_asset_payment")
                elif code in ("2231",) or "利息" in subject:
                    categories.add("financing_interest_payment")
                elif code in ("2001", "2501") or "借款" in subject:
                    categories.add("financing_principal_payment")
                elif code in ("2232", "3104", "4104") or any(
                    word in subject for word in ("应付利润", "利润分配")
                ):
                    categories.add("financing_distribution_payment")
                elif code.startswith("14") or code in (
                    {"1123", "2202", "2203", "5401", "6401"}
                    | set(self.standard_code_set["production_cost"])
                ) or any(
                    word in subject for word in ("存货", "原材料", "库存商品", "营业成本", "应付账款", "预付账款")
                ):
                    categories.add("operating_purchase_payment")
                else:
                    categories.add("operating_other_payment")
        fallback = (
            "operating_other_receipt" if direction == "收入"
            else "operating_other_payment"
        )
        if (
            direction == "收入"
            and "operating_sales_receipt" in categories
            and not (
                categories
                & {
                    "investing_income_receipt",
                    "investing_recovery_receipt",
                    "investing_disposal_receipt",
                    "financing_borrowing_receipt",
                    "financing_capital_receipt",
                }
            )
        ):
            # A platform net settlement contains sales revenue together with
            # fees/tax/prepayments. The cash that actually entered the wallet
            # is still an operating sales receipt, not a mixed-to-other cash
            # flow item that should block period close.
            return "operating_sales_receipt", False
        if len(categories) == 1:
            return next(iter(categories)), False
        return fallback, True

    def _cash_flow_entries_between(self, start_period: str,
                                   end_period: str) -> List[Dict[str, Any]]:
        overrides = {
            str(row.get("voucher_line_id")): str(row.get("cash_flow_category", ""))
            for row in self.list_bank_transactions()
            if row.get("voucher_line_id") and row.get("cash_flow_category")
        }
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.list_vouchers():
            period = str(row.get("period", ""))
            if start_period <= period <= end_period:
                grouped.setdefault(str(row.get("voucher_no", "")), []).append(row)
        entries = []
        for voucher_no, lines in grouped.items():
            cash_lines = [row for row in lines if self._is_cash_line(row)]
            counterparts = [row for row in lines if not self._is_cash_line(row)]
            if cash_lines and not counterparts:
                continue
            for line in cash_lines:
                direction = "收入" if _money(line.get("debit")) > 0 else "支出"
                category = str(
                    line.get("cash_flow_category")
                    or overrides.get(str(line.get("id", "")), "")
                )
                needs_review = False
                source = "手工" if category else "自动"
                if not category:
                    category, needs_review = self._infer_cash_flow_category(
                        direction, counterparts
                    )
                if category not in CASH_FLOW_CATEGORIES:
                    category = (
                        "operating_other_receipt" if direction == "收入"
                        else "operating_other_payment"
                    )
                    needs_review = True
                expected = (
                    CASH_FLOW_RECEIPT_CATEGORIES if direction == "收入"
                    else CASH_FLOW_PAYMENT_CATEGORIES
                )
                if category not in expected:
                    needs_review = True
                entries.append({
                    "line_id": line.get("id", ""),
                    "voucher_no": voucher_no,
                    "date": line.get("date", ""),
                    "period": line.get("period", ""),
                    "description": line.get("description", ""),
                    "direction": direction,
                    "amount": _money(line.get("debit") or line.get("credit")),
                    "category": category,
                    "category_label": CASH_FLOW_CATEGORIES[category],
                    "classification_source": source,
                    "needs_review": needs_review,
                })
        entries.sort(key=lambda row: (row["date"], row["voucher_no"], row["line_id"]))
        return entries

    def cash_flow_summary(self, period: str) -> Dict[str, Any]:
        _month_index(period)
        year_start = f"{period[:4]}-01"
        month_entries = self._cash_flow_entries_between(period, period)
        ytd_entries = self._cash_flow_entries_between(year_start, period)

        def totals(entries):
            result = {key: 0.0 for key in CASH_FLOW_CATEGORIES}
            for entry in entries:
                result[entry["category"]] += _money(entry.get("amount"))
            return {key: round(value, 2) for key, value in result.items()}

        balances = self.account_balances(period)
        cash_rows = [row for row in balances if self._is_cash_line(row)]
        month_opening = sum(
            row["opening_debit"] - row["opening_credit"] for row in cash_rows
        )
        year_opening = sum(
            row["year_opening_debit"] - row["year_opening_credit"] for row in cash_rows
        )
        ending = sum(row["ending_debit"] - row["ending_credit"] for row in cash_rows)
        month = totals(month_entries)
        ytd = totals(ytd_entries)

        def net(values):
            receipts = sum(values[key] for key in CASH_FLOW_RECEIPT_CATEGORIES)
            payments = sum(values[key] for key in CASH_FLOW_PAYMENT_CATEGORIES)
            return round(receipts - payments, 2)

        month_net = net(month)
        ytd_net = net(ytd)
        return {
            "month": month,
            "ytd": ytd,
            "month_entries": month_entries,
            "period_opening_cash": round(month_opening, 2),
            "year_opening_cash": round(year_opening, 2),
            "ending_cash": round(ending, 2),
            "month_net_change": month_net,
            "ytd_net_change": ytd_net,
            "month_cash_difference": round(ending - month_opening - month_net, 2),
            "ytd_cash_difference": round(ending - year_opening - ytd_net, 2),
            "needs_review_count": sum(
                1 for entry in month_entries if entry.get("needs_review")
            ),
        }

    def profit_close_preview(self, period: str) -> Dict[str, Any]:
        """Return the reversible period-close voucher without mutating the ledger."""
        if self.profile_key != "enterprise":
            raise ValueError("事业单位账套不使用企业损益结转流程")
        _month_index(period)
        posted_lines = [
            row for row in self.list_vouchers()
            if row.get("period") == period and row.get("source") == "period_close"
        ]
        closing_lines = []
        income_total = 0.0
        expense_total = 0.0
        profit_income_codes = (
            set(self.standard_code_set["operating_revenue"])
            | set(self.standard_code_set["other_income"])
        )
        profit_expense_codes = set(self.standard_code_set["profit_expense"])
        description = f"结转截至{period}的损益"
        for row in self.account_balances(period):
            code = str(row.get("subject_code", ""))
            if code not in profit_income_codes and code not in profit_expense_codes:
                continue
            debit_balance = _money(row.get("ending_debit"))
            credit_balance = _money(row.get("ending_credit"))
            if debit_balance <= 0 and credit_balance <= 0:
                continue
            line = {
                "subject": row.get("subject", ""),
                "subject_code": code,
                "description": description,
                "source": "period_close",
            }
            if debit_balance > 0:
                line["credit"] = debit_balance
            else:
                line["debit"] = credit_balance
            closing_lines.append(line)
            if code in profit_income_codes:
                income_total += credit_balance - debit_balance
            else:
                expense_total += debit_balance - credit_balance

        income_total = round(income_total, 2)
        expense_total = round(expense_total, 2)
        net_profit = round(income_total - expense_total, 2)
        if closing_lines and abs(net_profit) >= 0.01:
            profit_subject = self.profit_subject
            profit_line = {
                "subject": profit_subject,
                "subject_code": subject_code(profit_subject),
                "description": description,
                "source": "period_close",
            }
            if net_profit > 0:
                profit_line["credit"] = net_profit
            else:
                profit_line["debit"] = abs(net_profit)
            closing_lines.append(profit_line)
        if posted_lines:
            profit_lines = [
                row for row in posted_lines
                if str(row.get("subject_code", "")) in ("3103", "4103")
            ]
            closed_net_profit = round(sum(
                _money(row.get("credit")) - _money(row.get("debit"))
                for row in profit_lines
            ), 2)
            return {
                "period": period,
                "posted": True,
                "complete": not closing_lines,
                "stale": bool(closing_lines),
                "voucher_no": str(posted_lines[0].get("voucher_no", "")),
                "net_profit": closed_net_profit,
                "residual_net_profit": net_profit,
                "income_total": income_total,
                "expense_total": expense_total,
                "lines": [dict(row) for row in posted_lines],
                "pending_lines": closing_lines,
            }
        return {
            "period": period,
            "posted": False,
            "complete": False,
            "stale": False,
            "voucher_no": "",
            "net_profit": net_profit,
            "income_total": income_total,
            "expense_total": expense_total,
            "lines": closing_lines,
            "pending_lines": closing_lines,
        }

    def _assert_no_later_archived_period(self, period: str):
        later_archived = sorted(
            key for key, value in self.get_tax_periods().items()
            if key > period and value.get("status") == "已归档"
        )
        if later_archived:
            raise ValueError(
                f"后续期间 {later_archived[0]} 已归档，不能修改 {period} 的损益结转"
            )

    def post_profit_close_voucher(self, period: str) -> str:
        with self._immediate_transaction():
            self._assert_period_editable(period)
            self._assert_no_later_archived_period(period)
            tax_preview = self.tax_accrual_preview(period)
            if tax_preview.get("stale") or (
                tax_preview.get("can_post")
                and tax_preview.get("lines")
                and (
                    not tax_preview.get("posted")
                    or tax_preview.get("stale")
                    or not tax_preview.get("complete", True)
                )
            ):
                raise ValueError("当前为税务申报期末，请先生成税费计提凭证，再结转损益")
            preview = self.profit_close_preview(period)
            if preview["posted"]:
                raise ValueError(f"{period} 已生成损益结转凭证 {preview['voucher_no']}")
            if not preview["lines"]:
                raise ValueError(f"{period} 没有需要结转的损益科目余额")
            added = self.add_voucher_lines(
                preview["lines"], voucher_date=_period_end(period)
            )
            return str(added[0].get("voucher_no", ""))

    def unpost_profit_close_voucher(self, period: str) -> str:
        self._assert_period_editable(period)
        self._assert_no_later_archived_period(period)
        preview = self.profit_close_preview(period)
        if not preview["posted"]:
            raise ValueError(f"{period} 尚未生成损益结转凭证")
        voucher_no = preview["voucher_no"]
        self.create_backup(f"撤销{period}损益结转前自动备份")
        self._remove_generated_voucher_group(
            voucher_no,
            expected_source="period_close",
            expected_period=period,
            expected_line_ids=[
                str(row.get("id") or "")
                for row in preview.get("lines") or []
            ],
        )
        return voucher_no

    def get_tax_periods(self) -> Dict[str, Dict[str, Any]]:
        return self._read_json(self.tax_periods_path, {})

    def set_period_status(self, period: str, status: str, note: str = ""):
        _month_index(period)
        with self._immediate_transaction():
            periods = self.get_tax_periods()
            current_status = periods.get(period, {}).get("status", "")
            if current_status == "已归档" and status != "已归档":
                raise ValueError("已归档期间不能直接改回其他状态，请使用“重新打开归档期”")
            if status == "已归档":
                checklist = self.month_end_checklist(period)
                blocking = [
                    item for item in checklist.get("items", [])
                    if item.get("blocking")
                ]
                if blocking:
                    raise ValueError(
                        "关账前检查未通过：" + "；".join(
                            f"{item.get('item')}：{item.get('detail')}"
                            for item in blocking[:4]
                        )
                    )
            periods[period] = {
                "status": status,
                "note": note,
                "updated_at": _now(),
            }
            self._write_json(self.tax_periods_path, periods)

    def reopen_archived_period(self, period: str, note: str = ""):
        _month_index(period)
        periods = self.get_tax_periods()
        if periods.get(period, {}).get("status") != "已归档":
            raise ValueError(f"期间 {period} 当前不是已归档状态")
        self.create_backup(f"重新打开{period}前自动备份")
        with self._immediate_transaction():
            periods = self.get_tax_periods()
            if periods.get(period, {}).get("status") != "已归档":
                raise ValueError(f"期间 {period} 已不是已归档状态")
            periods[period] = {
                "status": "待复核",
                "note": note or "用户确认重新打开已归档期间",
                "updated_at": _now(),
                "reopened_at": _now(),
            }
            self._write_json(self.tax_periods_path, periods)

    def _profit_components(self, periods: Iterable[str]) -> Dict[str, float]:
        allowed_periods = {str(value) for value in periods}
        vouchers = [
            row for row in self.list_vouchers()
            if row.get("period") in allowed_periods
            and row.get("source") not in {"period_close", "tax_accrual"}
        ]
        revenue = 0.0
        other_income = 0.0
        expenses = 0.0
        operating_revenue_codes = set(self.standard_code_set["operating_revenue"])
        other_income_codes = set(self.standard_code_set["other_income"])
        profit_expense_codes = set(self.standard_code_set["profit_expense"])
        for record in vouchers:
            name = str(record.get("subject", ""))
            code = str(record.get("subject_code") or subject_code(name))
            debit = _money(record.get("debit"))
            credit = _money(record.get("credit"))
            if code in operating_revenue_codes:
                revenue += credit - debit
            elif code in other_income_codes:
                other_income += credit - debit
            elif code in profit_expense_codes:
                expenses += debit - credit
            elif not code:
                if "收入" in name:
                    revenue += credit - debit
                elif any(word in name for word in ("费用", "成本", "支出")):
                    expenses += debit - credit
        return {
            "revenue": round(revenue, 2),
            "other_income": round(other_income, 2),
            "expenses": round(expenses, 2),
            "profit": round(revenue + other_income - expenses, 2),
        }

    def tax_summary(self, period: Optional[str] = None) -> Dict[str, Any]:
        anchor = period or date.today().strftime("%Y-%m")
        settings = self.get_settings()
        tax = settings["tax"]
        vat_period = resolve_tax_period(anchor, tax.get("vat_filing_frequency", "按季"))
        cit_period = resolve_tax_period(anchor, tax.get("cit_filing_frequency", "按季"))
        components = self._profit_components(vat_period.months)
        invoices = [
            record for record in self.list_invoices()
            if str(record.get("invoice_date", ""))[:7] in set(vat_period.months)
        ]

        taxpayer_type = settings.get("company", {}).get("taxpayer_type", "")
        input_vat = 0.0 if taxpayer_type == "小规模纳税人" else sum(
            _money(invoice.get("tax_amount"))
            for invoice in invoices
            if invoice.get("invoice_type") == "进项" and invoice.get("deductible")
        )
        output_vat = sum(
            _money(invoice.get("tax_amount"))
            for invoice in invoices
            if invoice.get("invoice_type") == "销项"
        )
        output_records = [
            invoice for invoice in invoices
            if invoice.get("invoice_type") == "销项"
        ]
        invoice_total_sales = round(sum(
            _money(invoice.get("amount"))
            for invoice in output_records
            if invoice.get("tax_treatment", "自动判断") != "不征税"
        ), 2)
        invoice_non_exempt = round(sum(
            _money(invoice.get("amount"))
            for invoice in output_records
            if invoice.get("tax_treatment") != "不征税"
            and (
                invoice.get("tax_treatment") == "不得免税"
                or invoice.get("invoice_form") in {"专用发票", "增值税专用发票"}
            )
        ), 2)
        invoice_non_exempt_tax = round(sum(
            _money(invoice.get("tax_amount"))
            for invoice in output_records
            if invoice.get("tax_treatment") != "不征税"
            and (
                invoice.get("tax_treatment") == "不得免税"
                or invoice.get("invoice_form") in {"专用发票", "增值税专用发票"}
            )
        ), 2)
        exempt_project_sales = round(sum(
            _money(invoice.get("amount"))
            for invoice in output_records
            if invoice.get("tax_treatment") == "免税项目"
        ), 2)
        # 用凭证明细的业务身份做并集，而不是拿票面与账面取 max：
        # 已开票凭证按 voucher_no 或发票身份去重，剩余无票账簿收入才计入增量。
        output_invoice_vouchers = {
            str(invoice.get("voucher_no") or "")
            for invoice in output_records
            if str(invoice.get("voucher_no") or "")
        }
        output_keys = {
            key for invoice in output_records
            for key in [invoice_identity_key(invoice)]
            if key
        }
        unbilled_ledger_revenue = 0.0
        revenue_codes = set(self.standard_code_set["operating_revenue"])
        vat_months = set(vat_period.months)
        for record in self.list_vouchers():
            if (
                record.get("period") not in vat_months
                or record.get("source") in {"period_close", "tax_accrual"}
            ):
                continue
            code = str(
                record.get("subject_code")
                or subject_code(record.get("subject"))
            )
            if code not in revenue_codes:
                continue
            voucher_no = str(record.get("voucher_no") or "")
            if voucher_no in output_invoice_vouchers:
                continue
            row_key = invoice_identity_key(record)
            if row_key and any(
                invoice_keys_compatible(row_key, key)
                for key in output_keys
            ):
                continue
            unbilled_ledger_revenue += (
                _money(record.get("credit")) - _money(record.get("debit"))
            )
        unbilled_ledger_revenue = round(unbilled_ledger_revenue, 2)
        vat_sales = max(
            0.0, round(invoice_total_sales + unbilled_ledger_revenue, 2)
        )
        # 小规模普通发票在免税额度内即使票面价税分离显示税额，也不形成
        # 应纳税额；只有不得免税/专票金额进入非免税额。
        non_exempt_sales = max(0.0, round(invoice_non_exempt, 2))

        scope_settings = dict(tax)
        scope_settings["taxpayer_type"] = settings.get("company", {}).get(
            "taxpayer_type", ""
        )
        scope = supported_scope(scope_settings)
        if scope_settings["taxpayer_type"] == "小规模纳税人":
            vat_result = calculate_small_scale_vat(
                sales=max(0.0, vat_sales),
                non_exempt_sales=max(0.0, non_exempt_sales),
                exempt_project_sales=max(0.0, exempt_project_sales),
                settings=tax,
                period=vat_period,
            )
        else:
            vat_result = {
                "supported": False,
                "period_key": vat_period.key,
                "frequency": vat_period.frequency,
                "sales": max(0.0, vat_sales),
                "threshold": 0.0,
                "threshold_eligible": False,
                "taxable_sales": 0.0,
                "exempt_sales": 0.0,
                "vat_payable": 0.0,
                "message": "非小规模纳税人，已停止自动计算增值税",
            }
        vat_payable = _money(vat_result.get("vat_payable"))
        surcharge = round(vat_payable * float(tax.get("surcharge_rate", 0)), 2)
        vat_reconciliation = {
            "invoice_output_tax": round(output_vat, 2),
            "non_exempt_invoice_tax": round(invoice_non_exempt_tax, 2),
            "computed_payable": round(vat_payable, 2),
            "difference": round(
                (
                    output_vat if not vat_result.get("threshold_eligible")
                    else invoice_non_exempt_tax
                ) - vat_payable,
                2,
            ),
            "invoice_sales": round(invoice_total_sales, 2),
            "unbilled_ledger_revenue": round(unbilled_ledger_revenue, 2),
            "needs_review": bool(
                taxpayer_type == "小规模纳税人"
                and output_records
                and (
                    (
                        not vat_result.get("threshold_eligible")
                        and abs(round(output_vat - vat_payable, 2)) >= 0.01
                    )
                    or (
                        vat_result.get("threshold_eligible")
                        and abs(round(invoice_non_exempt_tax - vat_payable, 2)) >= 0.01
                    )
                )
            ),
        }

        end_year, end_month = map(int, cit_period.end_month.split("-"))
        ytd_months = tuple(
            f"{end_year:04d}-{value:02d}" for value in range(1, end_month + 1)
        )
        ytd_components = self._profit_components(ytd_months)
        adjustments = self.list_tax_adjustments(ytd_months)
        increase = sum(
            _money(row.get("amount")) for row in adjustments
            if row.get("tax_type") == "企业所得税" and row.get("direction") == "调增"
        )
        decrease = sum(
            _money(row.get("amount")) for row in adjustments
            if row.get("tax_type") == "企业所得税" and row.get("direction") == "调减"
        )
        prior_losses = sum(
            _money(row.get("amount")) for row in adjustments
            if row.get("tax_type") == "企业所得税"
            and row.get("direction") == "弥补以前年度亏损"
        )
        prepaid_tax = sum(
            _money(row.get("amount")) for row in adjustments
            if row.get("tax_type") == "企业所得税"
            and row.get("direction") == "已预缴所得税"
        )
        cit_result = calculate_cit(
            accounting_profit=ytd_components["profit"],
            increase=increase,
            decrease=decrease,
            prior_losses=prior_losses,
            prepaid_tax=prepaid_tax,
            settings=tax,
        )
        cit_result["period"] = {
            "anchor": anchor,
            "key": cit_period.key,
            "frequency": cit_period.frequency,
            "start_month": cit_period.start_month,
            "end_month": cit_period.end_month,
            "months": list(cit_period.months),
        }
        return {
            "period": {
                "anchor": anchor,
                "key": vat_period.key,
                "frequency": vat_period.frequency,
                "start_month": vat_period.start_month,
                "end_month": vat_period.end_month,
                "months": list(vat_period.months),
            },
            "scope": scope,
            "vat": vat_result,
            "cit": cit_result,
            "adjustments": adjustments,
            "revenue": components["revenue"],
            "other_income": components["other_income"],
            "expenses": components["expenses"],
            "profit": components["profit"],
            "input_vat": round(input_vat, 2),
            "output_vat": round(output_vat, 2),
            "vat_payable": round(vat_payable, 2),
            "vat_reconciliation": vat_reconciliation,
            "surcharge": round(surcharge, 2),
            "cit_payable": _money(cit_result.get("cit_payable")),
        }

    def cit_prepayment_summary(self, period: str) -> Dict[str, Any]:
        summary = self.tax_summary(period)
        result = dict(summary["cit"])
        result.update({
            "period": dict(result.get("period") or summary["cit"].get("period") or {}),
            "scope": dict(summary["scope"]),
            "adjustments": [dict(row) for row in summary["adjustments"]],
        })
        return result

    def annual_cit_summary(self, year: Any) -> Dict[str, Any]:
        try:
            year_number = int(str(year)[:4])
        except (TypeError, ValueError):
            raise ValueError("汇算年度应为四位年份")
        settings = self.get_settings()["tax"]
        months = tuple(f"{year_number:04d}-{month:02d}" for month in range(1, 13))
        components = self._profit_components(months)
        adjustments = self.list_tax_adjustments(months)
        direction_total = lambda direction: sum(
            _money(row.get("amount")) for row in adjustments
            if row.get("tax_type") == "企业所得税"
            and row.get("direction") == direction
        )
        result = calculate_cit(
            accounting_profit=components["profit"],
            increase=direction_total("调增"),
            decrease=direction_total("调减"),
            prior_losses=direction_total("弥补以前年度亏损"),
            prepaid_tax=direction_total("已预缴所得税"),
            settings=settings,
        )
        result.update({
            "year": year_number,
            "adjustments": adjustments,
            "revenue": components["revenue"],
            "other_income": components["other_income"],
            "expenses": components["expenses"],
        })
        return result

    def individual_income_tax_summary(self, period: str) -> Dict[str, Any]:
        _month_index(period)
        year, month = map(int, period.split("-"))
        settings = self.get_settings()["tax"]
        basic_deduction = _money(settings.get("iit_monthly_deduction", 5000))
        employees = sorted({
            str(row.get("employee_name", "")).strip()
            for row in self.list_payroll()
            if str(row.get("period", "")).startswith(f"{year:04d}-")
            and str(row.get("period", "")) <= period
            and str(row.get("employee_name", "")).strip()
        })
        rows = []
        for employee in employees:
            payroll = [
                row for row in self.list_payroll()
                if row.get("employee_name") == employee
                and str(row.get("period", "")).startswith(f"{year:04d}-")
                and str(row.get("period", "")) <= period
            ]
            cumulative_income = sum(_money(row.get("gross_salary")) for row in payroll)
            personal_deductions = sum(
                _money(row.get("social_personal")) + _money(row.get("housing_personal"))
                for row in payroll
            )
            prior_withheld = sum(
                _money(row.get("income_tax")) for row in payroll
                if str(row.get("period", "")) < period
            )
            calculated = cumulative_iit(
                cumulative_income=cumulative_income,
                cumulative_deductions=basic_deduction * month + personal_deductions,
                prior_withheld=prior_withheld,
            )
            current_recorded = sum(
                _money(row.get("income_tax")) for row in payroll
                if str(row.get("period", "")) == period
            )
            rows.append({
                "employee_name": employee,
                "cumulative_income": round(cumulative_income, 2),
                "basic_deduction": round(basic_deduction * month, 2),
                "other_deductions": round(personal_deductions, 2),
                **calculated,
                "current_recorded": round(current_recorded, 2),
                "difference": round(current_recorded - calculated["current_withholding"], 2),
            })
        return {
            "period": period,
            "rows": rows,
            "current_withholding": round(sum(row["current_withholding"] for row in rows), 2),
            "current_recorded": round(sum(row["current_recorded"] for row in rows), 2),
        }

    def stamp_duty_summary(self, period: str) -> Dict[str, Any]:
        settings = self.get_settings()["tax"]
        tax_period = resolve_tax_period(
            period, settings.get("stamp_duty_filing_frequency", "按季")
        )
        result = stamp_duty(
            self.list_stamp_duty_items(tax_period.months),
            relief_rate=float(settings.get("stamp_duty_relief_rate", 0.5)),
        )
        result["period"] = {
            "key": tax_period.key,
            "frequency": tax_period.frequency,
            "months": list(tax_period.months),
        }
        return result

    def tax_accrual_preview(self, period: str) -> Dict[str, Any]:
        summary = self.tax_summary(period)
        vat_period = summary["period"]
        cit_period = summary["cit"]["period"]
        period_keys = []
        if period == vat_period["end_month"]:
            period_keys.append(f"增值税{vat_period['key']}")
        if period == cit_period["end_month"]:
            period_keys.append(f"所得税{cit_period['key']}")
        period_key = "/".join(period_keys) or f"{period}-非申报期末"
        existing = [
            row for row in self.list_vouchers()
            if row.get("source") == "tax_accrual"
            and row.get("tax_period_key") == period_key
        ]
        lines: List[Dict[str, Any]] = []
        description = f"计提{period_key}税费"
        common = {
            "description": description,
            "source": "tax_accrual",
            "tax_period_key": period_key,
        }
        if period == vat_period["end_month"] and summary["surcharge"] > 0:
            surcharge_subject = (
                "5403 营业税金及附加"
                if self.accounting_standard == SMALL_ENTERPRISE_STANDARD
                else "6403 税金及附加"
            )
            lines.extend([
                {**common, "subject": surcharge_subject, "debit": summary["surcharge"]},
                {**common, "subject": "2221 应交税费-附加税费", "credit": summary["surcharge"]},
            ])
        if (
            period == cit_period["end_month"]
            and summary["cit"].get("supported")
        ):
            cit_subject = (
                "5801 所得税费用"
                if self.accounting_standard == SMALL_ENTERPRISE_STANDARD
                else "6801 所得税费用"
            )
            cit_code = subject_code(cit_subject)
            prior_cit_expense = 0.0
            year_prefix = f"{cit_period['end_month'][:4]}-"
            for row in self.list_vouchers():
                if (
                    row.get("source") != "tax_accrual"
                    or not str(row.get("period", "")).startswith(year_prefix)
                    or str(row.get("period", "")) >= cit_period["end_month"]
                ):
                    continue
                code = str(row.get("subject_code") or subject_code(row.get("subject")))
                if code == cit_code:
                    prior_cit_expense += (
                        _money(row.get("debit")) - _money(row.get("credit"))
                    )
            cit_incremental = round(
                _money(
                    summary["cit"].get(
                        "current_tax", summary["cit_payable"]
                    )
                ) - prior_cit_expense,
                2,
            )
            if cit_incremental >= 0.01:
                lines.extend([
                    {**common, "subject": cit_subject, "debit": cit_incremental},
                    {**common, "subject": "2221 应交税费-企业所得税",
                     "credit": cit_incremental},
                ])
            elif cit_incremental <= -0.01:
                reversal = abs(cit_incremental)
                lines.extend([
                    {**common, "subject": "2221 应交税费-企业所得税",
                     "debit": reversal},
                    {**common, "subject": cit_subject, "credit": reversal},
                ])
        def tax_line_signature(rows):
            return sorted(
                (
                    str(row.get("subject_code") or subject_code(row.get("subject"))),
                    re.sub(
                        r"\s+", "",
                        str(row.get("subject") or row.get("科目") or ""),
                    ),
                    int(round(_money(row.get("借方", row.get("debit", 0))) * 100)),
                    int(round(_money(row.get("贷方", row.get("credit", 0))) * 100)),
                    str(row.get("tax_period_key") or ""),
                )
                for row in rows
            )
        current = (
            bool(existing)
            and tax_line_signature(lines) == tax_line_signature(existing)
        )
        return {
            "period_key": period_key,
            "voucher_date": _period_end(period),
            "can_post": bool(period_keys),
            "posted": bool(existing),
            "complete": bool(existing) and current,
            "stale": bool(existing) and not current,
            "voucher_no": str(existing[0].get("voucher_no", "")) if existing else "",
            "posted_lines": [dict(row) for row in existing],
            "lines": lines,
            "summary": summary,
        }

    def post_tax_accrual_voucher(self, period: str) -> str:
        with self._immediate_transaction():
            preview = self.tax_accrual_preview(period)
            if preview["posted"]:
                raise ValueError(f"{preview['period_key']} 已生成税费计提凭证")
            if not preview["can_post"]:
                raise ValueError("当前月份不是税务申报期末，默认按季时请在3、6、9、12月生成计提凭证")
            if not preview["lines"]:
                raise ValueError("本期没有需要计提的附加税费或企业所得税")
            added = self.add_voucher_lines(
                preview["lines"], voucher_date=preview["voucher_date"]
            )
            return str(added[0].get("voucher_no", ""))

    def unpost_tax_accrual_voucher(self, period: str) -> str:
        preview = self.tax_accrual_preview(period)
        if not preview["posted"]:
            raise ValueError(f"{preview['period_key']} 尚未生成税费计提凭证")
        self.create_backup(f"撤销{preview['period_key']}税费计提前自动备份")
        self._remove_generated_voucher_group(
            preview["voucher_no"],
            expected_source="tax_accrual",
            expected_period=str(
                (preview.get("posted_lines") or [{}])[0].get("period") or ""
            ),
            expected_line_ids=[
                str(row.get("id") or "")
                for row in preview.get("posted_lines") or []
            ],
        )
        return preview["voucher_no"]

    def validate(self, period: Optional[str] = None) -> List[Dict[str, Any]]:
        issues = []
        settings = self.get_settings()
        company = settings["company"]
        if self.profile_key == "enterprise":
            missing = [
                label for key, label in (
                    ("name", "企业名称"),
                    ("credit_code", "统一社会信用代码"),
                    ("taxpayer_type", "纳税人类型"),
                ) if not str(company.get(key, "")).strip()
            ]
            if missing:
                issues.append({
                    "level": "错误",
                    "code": "COMPANY_PROFILE",
                    "message": f"企业资料未完整：{'、'.join(missing)}",
                    "count": len(missing),
                })
            policy_end = str(settings["tax"].get("policy_effective_through", "")).strip()
            try:
                policy_expired = date.today() > datetime.strptime(
                    policy_end, "%Y-%m-%d"
                ).date()
            except ValueError:
                policy_expired = True
            if policy_expired:
                issues.append({
                    "level": "警告",
                    "code": "POLICY_REVIEW",
                    "message": "税务优惠政策预设已到期或日期无效，请核对现行政策并更新系统设置",
                    "count": 1,
                })
            if period:
                tax_view = self.tax_summary(period)
                if not tax_view.get("scope", {}).get("supported"):
                    issues.append({
                        "level": "错误",
                        "code": "UNSUPPORTED_TAX_SCOPE",
                        "message": tax_view.get("scope", {}).get(
                            "message", "当前纳税人资格超出工具支持范围"
                        ),
                        "count": 1,
                    })
                if not tax_view.get("cit", {}).get("supported"):
                    issues.append({
                        "level": "错误",
                        "code": "SMALL_PROFIT_QUALIFICATION",
                        "message": tax_view.get("cit", {}).get("eligibility", {}).get(
                            "message", "未通过小型微利企业资格检查"
                        ),
                        "count": 1,
                    })
                reconciliation = tax_view.get("vat_reconciliation") or {}
                if reconciliation.get("needs_review"):
                    issues.append({
                        "level": "错误",
                        "code": "VAT_RECONCILIATION",
                        "message": (
                            "票面销项税额与按当前预设测算的应纳增值税不一致"
                            f"（票面 {reconciliation.get('invoice_output_tax', 0):.2f}，"
                            f"测算 {reconciliation.get('computed_payable', 0):.2f}）；"
                            "请核对税率、免征额、红字发票及税务处理后再申报"
                        ),
                        "count": 1,
                    })

        all_vouchers = self.list_vouchers(include_unposted=True)
        posted_groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in all_vouchers:
            if str(row.get("status") or "") != self.UNPOSTED_STATUS:
                posted_groups.setdefault(
                    str(row.get("voucher_no") or "未编号"), []
                ).append(row)
        posted_invoice_keys = {
            key for rows in posted_groups.values() for row in rows
            for key in [invoice_identity_key(row)] if key
        }
        posted_request_ids = {
            str(row.get("posting_request_id") or "")
            for rows in posted_groups.values() for row in rows
            if str(row.get("posting_request_id") or "")
        }
        unposted_by_group: Dict[str, List[Dict[str, Any]]] = {}
        for row in all_vouchers:
            if (
                str(row.get("status") or "") == self.UNPOSTED_STATUS
                and (not period or row.get("period") == period)
            ):
                unposted_by_group.setdefault(
                    str(row.get("voucher_no") or "未编号"), []
                ).append(row)
        unposted = []
        for rows in unposted_by_group.values():
            identities = set()
            identity_valid = True
            for row in rows:
                request_key = str(row.get("posting_request_id") or "")
                invoice_key = invoice_identity_key(row)
                if invoice_key:
                    identities.add(("invoice", invoice_key))
                elif request_key:
                    identities.add(("request", request_key))
                else:
                    identity_valid = False
            replaced = bool(identities) and identity_valid and all(
                (
                    kind == "request" and token in posted_request_ids
                ) or (
                    kind == "invoice"
                    and any(
                        invoice_keys_compatible(token, posted_key)
                        for posted_key in posted_invoice_keys
                    )
                )
                for kind, token in identities
            )
            if not replaced:
                unposted.extend(rows)
        if unposted:
            voucher_numbers = sorted({str(row.get("voucher_no", "")) for row in unposted})
            issues.append({
                "level": "错误",
                "code": "UNPOSTED_VOUCHER",
                "message": f"存在尚未重新入账的反过账凭证：{', '.join(voucher_numbers[:8])}",
                "count": len(voucher_numbers),
            })

        vouchers = self.list_vouchers()
        if period:
            vouchers = [record for record in vouchers if record.get("period") == period]
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for record in vouchers:
            grouped.setdefault(str(record.get("voucher_no", "未编号")), []).append(record)
        unbalanced = []
        for voucher_no, lines in grouped.items():
            debit_cents = sum(int(round(_money(line.get("debit")) * 100)) for line in lines)
            credit_cents = sum(int(round(_money(line.get("credit")) * 100)) for line in lines)
            if debit_cents != credit_cents:
                unbalanced.append(voucher_no)
        if unbalanced:
            issues.append({
                "level": "错误",
                "code": "UNBALANCED",
                "message": f"存在借贷不平衡凭证：{', '.join(unbalanced[:8])}",
                "count": len(unbalanced),
            })

        all_invoices = self.list_invoices()
        invoices = all_invoices
        if period:
            invoices = [
                record for record in invoices
                if str(record.get("invoice_date", ""))[:7] == period
            ]
        invoice_buckets: Dict[str, List[tuple[Dict[str, Any], str]]] = {}
        for invoice in all_invoices:
            number = str(invoice.get("invoice_no") or "").strip().upper()
            code = str(invoice.get("invoice_code") or "").strip().upper()
            if not number:
                continue
            invoice_buckets.setdefault(number, []).append((invoice, code))
        duplicate_objects = set()
        for number, bucket in invoice_buckets.items():
            for left in range(len(bucket)):
                for right in range(left + 1, len(bucket)):
                    code_left = bucket[left][1]
                    code_right = bucket[right][1]
                    if not code_left or not code_right or code_left == code_right:
                        duplicate_objects.add(id(bucket[left][0]))
                        duplicate_objects.add(id(bucket[right][0]))
        duplicates = sorted({
            f"{str(invoice.get('invoice_code') or '').strip()}/"
            f"{str(invoice.get('invoice_no') or '').strip()}"
            for invoice in invoices
            if id(invoice) in duplicate_objects
        })
        if duplicates:
            issues.append({
                "level": "错误",
                "code": "DUPLICATE_INVOICE",
                "message": f"存在重复发票：{', '.join(duplicates[:8])}",
                "count": len(duplicates),
            })
        red_without_original = [
            invoice for invoice in invoices
            if invoice.get("document_type") == "红字发票"
            and not str(invoice.get("original_invoice_no", "")).strip()
        ]
        if red_without_original:
            issues.append({
                "level": "警告",
                "code": "RED_INVOICE_REFERENCE",
                "message": "存在未填写原蓝字发票号码的红字发票，请补充后再申报",
                "count": len(red_without_original),
            })
        unreconciled_tax = [
            invoice for invoice in invoices
            if abs(
                _money(invoice.get("amount")) + _money(invoice.get("tax_amount"))
                - _money(invoice.get("total_amount"))
            ) >= 0.01
        ]
        if unreconciled_tax:
            issues.append({
                "level": "错误",
                "code": "PRICE_TAX_MISMATCH",
                "message": "存在价款、税额与价税合计不一致的发票记录",
                "count": len(unreconciled_tax),
            })

        direction_conflicts, _ = find_invoice_mismatches(
            invoices,
            company_tax_id=str(company.get("credit_code", "") or ""),
            company_name=str(company.get("name", "") or ""),
            revenue_codes=self.revenue_codes(),
        )
        if direction_conflicts:
            issues.append({
                "level": "错误",
                "code": "INVOICE_DIRECTION_CONFLICT",
                "message": (
                    "存在购销方与本企业关系冲突的票据方向："
                    + "；".join(
                        f"{row.get('invoice_no') or row.get('invoice_code')}：{row.get('_conflict')}"
                        for row in direction_conflicts[:5]
                    )
                ),
                "count": len(direction_conflicts),
            })

        invoice_by_pair: Dict[tuple[str, str], Dict[str, Any]] = {}
        invoices_by_no: Dict[str, List[Dict[str, Any]]] = {}
        for invoice in all_invoices:
            number = str(invoice.get("invoice_no") or "").strip().upper()
            if not number:
                continue
            code = str(invoice.get("invoice_code") or "").strip().upper()
            invoice_by_pair[(code, number)] = invoice
            invoices_by_no.setdefault(number, []).append(invoice)

        def resolve_invoice(invoice_no: str, invoice_code: str = ""):
            number = str(invoice_no or "").strip().upper()
            code = str(invoice_code or "").strip().upper()
            if not number:
                return None, False
            if code and (code, number) in invoice_by_pair:
                return invoice_by_pair[(code, number)], False
            candidates = invoices_by_no.get(number, [])
            if code:
                compatible = [
                    row for row in candidates
                    if not str(row.get("invoice_code") or "").strip()
                ]
                if len(compatible) == 1:
                    return compatible[0], False
                return None, len(candidates) > 0
            if len(candidates) == 1:
                return candidates[0], False
            return None, len(candidates) > 1

        voucher_groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in vouchers:
            voucher_groups.setdefault(str(row.get("voucher_no", "")), []).append(row)

        revenue_debit_rows = []
        negative_revenue_rows = []
        ambiguous_invoice_links = []
        invoice_voucher_errors = []
        for group_rows in voucher_groups.values():
            group_voucher_no = str(group_rows[0].get("voucher_no", ""))
            voucher_invoices = [
                invoice for invoice in all_invoices
                if group_voucher_no
                and str(invoice.get("voucher_no") or "") == group_voucher_no
            ]
            reference_rows = [
                (
                    str(row.get("invoice_code") or "").strip().upper(),
                    str(row.get("invoice_no") or "").strip().upper(),
                )
                for row in group_rows
                if str(row.get("invoice_no") or "").strip()
            ]
            unique_numbers = {number for _code, number in reference_rows}
            unique_codes = {code for code, _number in reference_rows}
            shared_identity = (
                bool(reference_rows)
                and len(unique_numbers) == 1
                and len(unique_codes) == 1
            )
            group_number = next(iter(unique_numbers)) if shared_identity else ""
            group_code = next(iter(unique_codes)) if shared_identity else ""
            for row in group_rows:
                code = str(row.get("subject_code") or subject_code(row.get("subject")))
                if code not in self.revenue_codes():
                    continue
                debit = _money(row.get("debit"))
                credit = _money(row.get("credit"))
                if debit < 0 or credit < 0:
                    negative_revenue_rows.append(row)
                row_number = str(row.get("invoice_no") or "").strip().upper()
                if debit > 0:
                    row_code = str(row.get("invoice_code") or "").strip().upper()
                    if row_number:
                        effective_number = row_number
                        effective_code = row_code
                    elif shared_identity:
                        effective_number = group_number
                        effective_code = group_code
                    else:
                        if reference_rows:
                            ambiguous_invoice_links.append(row)
                        continue
                    invoice, ambiguous = resolve_invoice(
                        effective_number,
                        effective_code,
                    )
                    if ambiguous:
                        ambiguous_invoice_links.append(row)
                    elif invoice and invoice.get("document_type") != "红字发票":
                        revenue_debit_rows.append(row)
            if len(voucher_invoices) > 1:
                invoice_voucher_errors.append(
                    f"凭证 {group_voucher_no} 关联了多张发票，无法逐票核对金额"
                )
            elif len(voucher_invoices) == 1:
                try:
                    self._validate_invoice_voucher_consistency(
                        voucher_invoices[0], group_rows
                    )
                except ValueError as exc:
                    invoice_voucher_errors.append(str(exc))
            elif shared_identity and group_number:
                linked_invoice, _ambiguous = resolve_invoice(
                    group_number, group_code
                )
                if linked_invoice:
                    try:
                        self._validate_invoice_voucher_consistency(
                            linked_invoice, group_rows
                        )
                    except ValueError as exc:
                        invoice_voucher_errors.append(str(exc))
        if invoice_voucher_errors:
            issues.append({
                "level": "错误",
                "code": "INVOICE_VOUCHER_MISMATCH",
                "message": "；".join(dict.fromkeys(invoice_voucher_errors[:5])),
                "count": len(invoice_voucher_errors),
            })
        if ambiguous_invoice_links:
            issues.append({
                "level": "错误",
                "code": "INVOICE_LINK_AMBIGUOUS",
                "message": (
                    "存在同号码不同代码的发票，且凭证没有写入发票代码，"
                    "无法判断收入借方对应红字还是正常发票"
                ),
                "count": len(ambiguous_invoice_links),
            })
        if revenue_debit_rows:
            issues.append({
                "level": "错误",
                "code": "FORWARD_SALE_REVENUE_DEBIT",
                "message": (
                    "正常销项票对应的收入科目出现在借方："
                    + "、".join(
                        f"{row.get('voucher_no')}/{row.get('subject', '')}"
                        for row in revenue_debit_rows[:6]
                    )
                ),
                "count": len(revenue_debit_rows),
            })
        if negative_revenue_rows:
            issues.append({
                "level": "错误",
                "code": "NEGATIVE_REVENUE_AMOUNT",
                "message": "收入类科目存在负数发生额，请使用红字发票/销售退回事件处理",
                "count": len(negative_revenue_rows),
            })

        if settings["tax"].get("invoice_required"):
            missing_invoice = [
                record for record in vouchers
                if record.get("debit", 0) > 0
                and any(word in str(record.get("subject", "")) for word in ("费用", "成本", "支出", "费"))
                and not record.get("invoice_no")
                and record.get("source") not in ("payroll", "depreciation", "period_close")
            ]
            if missing_invoice:
                issues.append({
                    "level": "警告",
                    "code": "MISSING_INVOICE",
                    "message": "部分成本费用凭证未关联发票或合规税前扣除凭证",
                    "count": len(missing_invoice),
                })

        if period:
            opening = self.opening_balances_for_period(period)
            if opening:
                opening_debit = sum(_money(row.get("debit_balance")) for row in opening)
                opening_credit = sum(_money(row.get("credit_balance")) for row in opening)
                if abs(opening_debit - opening_credit) >= 0.01:
                    issues.append({
                        "level": "错误",
                        "code": "OPENING_UNBALANCED",
                        "message": (
                            f"期初余额借贷不平衡：借方{opening_debit:.2f}，"
                            f"贷方{opening_credit:.2f}"
                        ),
                        "count": len(opening),
                    })

            unmatched_bank = [
                row for row in self.list_bank_transactions(period)
                if not row.get("voucher_no")
            ]
            if unmatched_bank:
                issues.append({
                    "level": "警告",
                    "code": "BANK_UNRECONCILED",
                    "message": "本期存在尚未匹配凭证的银行流水",
                    "count": len(unmatched_bank),
                })

            active_voucher_numbers = {
                str(row.get("voucher_no") or "") for row in vouchers
            }
            unposted_payroll = [
                row for row in self.list_payroll(period)
                if not row.get("voucher_no")
                or str(row.get("voucher_no")) not in active_voucher_numbers
            ]
            if unposted_payroll:
                issues.append({
                    "level": "警告",
                    "code": "PAYROLL_UNPOSTED",
                    "message": "本期工资社保记录尚未生成计提凭证",
                    "count": len(unposted_payroll),
                })

            unposted_depreciation = [
                row for row in self.depreciation_schedule(period)
                if row.get("depreciation_amount", 0) > 0
                and (
                    not row.get("posted")
                    or str(row.get("voucher_no") or "")
                    not in active_voucher_numbers
                )
            ]
            if unposted_depreciation:
                issues.append({
                    "level": "警告",
                    "code": "DEPRECIATION_UNPOSTED",
                    "message": "本期存在尚未生成凭证的固定资产折旧",
                    "count": len(unposted_depreciation),
                })

            if self.profile_key == "enterprise":
                cash_flow = self.cash_flow_summary(period)
                if cash_flow["needs_review_count"]:
                    issues.append({
                        "level": "警告",
                        "code": "CASH_FLOW_REVIEW",
                        "message": "本期存在需要人工确认的现金流量项目分类",
                        "count": cash_flow["needs_review_count"],
                    })
                cash_difference = max(
                    abs(cash_flow["month_cash_difference"]),
                    abs(cash_flow["ytd_cash_difference"]),
                )
                if cash_difference >= 0.01:
                    issues.append({
                        "level": "警告",
                        "code": "CASH_FLOW_TIE",
                        "message": (
                            "现金流量净额与货币资金变动未勾稽："
                            f"本月差额{cash_flow['month_cash_difference']:.2f}，"
                            f"本年差额{cash_flow['ytd_cash_difference']:.2f}"
                        ),
                        "count": 1,
                    })

                balances = self.account_balances(period)
                trial_difference = round(
                    sum(row["ending_debit"] for row in balances)
                    - sum(row["ending_credit"] for row in balances),
                    2,
                )
                if abs(trial_difference) >= 0.01:
                    issues.append({
                        "level": "错误",
                        "code": "TRIAL_BALANCE",
                        "message": f"科目期末借贷余额不平衡，差额{trial_difference:.2f}",
                        "count": 1,
                    })

        if not issues:
            issues.append({
                "level": "通过",
                "code": "OK",
                "message": "未发现阻断申报的基础数据问题",
                "count": 0,
            })
        return issues

    def month_end_checklist(self, period: str) -> Dict[str, Any]:
        """Return one shared close-readiness view for UI and exports."""
        _month_index(period)
        issues = self.validate(period)
        issue_codes = {row.get("code"): row for row in issues}
        vouchers = [
            row for row in self.list_vouchers() if row.get("period") == period
        ]
        bank_rows = self.list_bank_transactions(period)
        payroll_rows = self.list_payroll(period)
        depreciation_rows = [
            row for row in self.depreciation_schedule(period)
            if row.get("depreciation_amount", 0) > 0
        ]
        opening_rows = self.opening_balances_for_period(period)
        balances = self.account_balances(period)
        trial_difference = round(
            sum(row["ending_debit"] for row in balances)
            - sum(row["ending_credit"] for row in balances),
            2,
        )
        items: List[Dict[str, Any]] = []
        active_voucher_numbers = {
            str(row.get("voucher_no") or "") for row in vouchers
        }

        def add(name: str, status: str, detail: str, blocking: bool = False):
            items.append({
                "item": name,
                "status": status,
                "detail": detail,
                "blocking": bool(blocking),
            })

        if self.profile_key == "enterprise":
            company_issue = issue_codes.get("COMPANY_PROFILE")
            add(
                "企业资料",
                "待处理" if company_issue else "通过",
                company_issue["message"] if company_issue else "企业名称、信用代码和纳税人类型已填写",
                bool(company_issue),
            )
        else:
            add("企业资料", "不适用", "事业单位账套不执行企业资料检查")

        opening_issue = issue_codes.get("OPENING_UNBALANCED")
        if opening_issue:
            add("期初余额", "待处理", opening_issue["message"], True)
        elif opening_rows:
            source_period = str(opening_rows[0].get("period", ""))
            add("期初余额", "通过", f"采用 {source_period} 期初余额，借贷平衡")
        else:
            add("期初余额", "提示", "未录入期初余额；新设企业零期初时可忽略")

        voucher_issues = [
            issue_codes[code] for code in ("UNBALANCED", "UNPOSTED_VOUCHER")
            if code in issue_codes
        ]
        if voucher_issues:
            add(
                "记账凭证", "待处理",
                "；".join(issue["message"] for issue in voucher_issues), True,
            )
        elif vouchers:
            voucher_count = len({row.get("voucher_no") for row in vouchers})
            add("记账凭证", "通过", f"本期 {voucher_count} 张凭证借贷平衡")
        else:
            add("记账凭证", "提示", "本期尚无记账凭证")

        business_quality_issues = [
            issue_codes[code] for code in (
                "INVOICE_DIRECTION_CONFLICT",
                "FORWARD_SALE_REVENUE_DEBIT",
                "NEGATIVE_REVENUE_AMOUNT",
                "DUPLICATE_INVOICE",
                "PRICE_TAX_MISMATCH",
                "INVOICE_LINK_AMBIGUOUS",
            ) if code in issue_codes
        ]
        if business_quality_issues:
            add(
                "票据方向与收入合理性",
                "待处理",
                "；".join(issue["message"] for issue in business_quality_issues),
                True,
            )
        elif vouchers:
            add("票据方向与收入合理性", "通过", "未发现反向销售或票据方向冲突")

        unmatched_bank = [row for row in bank_rows if not row.get("voucher_no")]
        if unmatched_bank:
            add("银行对账", "待处理", f"尚有 {len(unmatched_bank)} 条银行流水未匹配", True)
        elif bank_rows:
            add("银行对账", "通过", f"本期 {len(bank_rows)} 条银行流水已全部匹配")
        else:
            add("银行对账", "无需处理", "本期未导入银行流水")

        unposted_payroll = [
            row for row in payroll_rows
            if not row.get("voucher_no")
            or str(row.get("voucher_no")) not in active_voucher_numbers
        ]
        if unposted_payroll:
            add("工资社保", "待处理", f"尚有 {len(unposted_payroll)} 条工资记录未生成凭证", True)
        elif payroll_rows:
            add("工资社保", "通过", f"本期 {len(payroll_rows)} 条工资记录已入账")
        else:
            add("工资社保", "无需处理", "本期未录入工资社保")

        unposted_depreciation = [
            row for row in depreciation_rows
            if not row.get("posted")
            or str(row.get("voucher_no") or "") not in active_voucher_numbers
        ]
        if unposted_depreciation:
            add("固定资产折旧", "待处理", f"尚有 {len(unposted_depreciation)} 项折旧未生成凭证", True)
        elif depreciation_rows:
            add("固定资产折旧", "通过", f"本期 {len(depreciation_rows)} 项折旧已入账")
        else:
            add("固定资产折旧", "无需处理", "本期无应计提折旧")

        if self.profile_key == "enterprise":
            scope_issues = [
                issue_codes[code] for code in (
                    "UNSUPPORTED_TAX_SCOPE", "SMALL_PROFIT_QUALIFICATION",
                    "VAT_RECONCILIATION",
                ) if code in issue_codes
            ]
            if scope_issues:
                add(
                    "税务资格与期间", "待处理",
                    "；".join(issue["message"] for issue in scope_issues), True,
                )
            else:
                tax_view = self.tax_summary(period)
                add(
                    "税务资格与期间", "通过",
                    f"增值税 {tax_view['period']['key']}，所得税 {tax_view['cit']['period']['key']}，支持范围校验通过",
                )
            accrual = self.tax_accrual_preview(period)
            if not accrual.get("can_post"):
                add("税费计提", "无需处理", "当前月份不是税务申报期末")
            elif accrual.get("posted") and accrual.get("complete"):
                add("税费计提", "通过", f"已生成凭证 {accrual['voucher_no']}")
            elif accrual.get("posted") and accrual.get("stale"):
                add(
                    "税费计提", "待处理",
                    f"已生成凭证 {accrual['voucher_no']}，但后续业务或纳税调整已变化，"
                    "请撤销后重新生成",
                    True,
                )
            elif accrual.get("lines"):
                add("税费计提", "待处理", "申报期末尚未生成附加税费或所得税计提凭证", True)
            else:
                add("税费计提", "无需处理", "本期没有需要计提的税费")
        else:
            add("税务资格与期间", "不适用", "事业单位账套不使用企业税务引擎")
            add("税费计提", "不适用", "事业单位账套使用独立税务流程")

        if self.profile_key == "enterprise":
            cash_flow = self.cash_flow_summary(period)
            cash_issues = [
                issue_codes[code] for code in ("CASH_FLOW_REVIEW", "CASH_FLOW_TIE")
                if code in issue_codes
            ]
            if cash_issues:
                add(
                    "现金流量分类",
                    "待处理",
                    "；".join(issue["message"] for issue in cash_issues),
                    True,
                )
            else:
                add(
                    "现金流量分类",
                    "通过",
                    f"本月现金净变动 {cash_flow['month_net_change']:.2f}，与账面勾稽",
                )
        else:
            add("现金流量分类", "不适用", "事业单位账套使用独立报表口径")

        if self.profile_key == "enterprise":
            close_preview = self.profit_close_preview(period)
            if close_preview["posted"] and close_preview.get("complete"):
                add(
                    "损益结转", "通过",
                    f"已生成凭证 {close_preview['voucher_no']}，净利润 {close_preview['net_profit']:.2f}",
                )
            elif close_preview["posted"] and close_preview.get("stale"):
                add(
                    "损益结转", "待处理",
                    f"已生成凭证 {close_preview['voucher_no']}，但后续仍有损益余额 "
                    f"{close_preview.get('residual_net_profit', 0):.2f}，"
                    "请先撤销结转后重新生成",
                    True,
                )
            elif close_preview["lines"]:
                add(
                    "损益结转", "待处理",
                    f"待结转净利润 {close_preview['net_profit']:.2f}", True,
                )
            else:
                add("损益结转", "无需处理", "本期没有待结转的损益余额")
        else:
            add("损益结转", "不适用", "事业单位账套使用独立结转流程")

        add(
            "试算平衡与报表勾稽",
            "通过" if abs(trial_difference) < 0.01 else "待处理",
            (
                "期末借贷余额平衡"
                if abs(trial_difference) < 0.01
                else f"期末借贷余额差额 {trial_difference:.2f}"
            ),
            abs(trial_difference) >= 0.01,
        )
        handled_error_codes = {
            "COMPANY_PROFILE", "OPENING_UNBALANCED", "UNBALANCED",
            "UNPOSTED_VOUCHER", "INVOICE_DIRECTION_CONFLICT",
            "FORWARD_SALE_REVENUE_DEBIT", "NEGATIVE_REVENUE_AMOUNT",
            "DUPLICATE_INVOICE", "PRICE_TAX_MISMATCH",
            "INVOICE_LINK_AMBIGUOUS", "UNSUPPORTED_TAX_SCOPE",
            "SMALL_PROFIT_QUALIFICATION", "TRIAL_BALANCE", "VAT_RECONCILIATION",
        }
        unhandled_errors = [
            issue for issue in issues
            if issue.get("level") == "错误"
            and issue.get("code") not in handled_error_codes
        ]
        if unhandled_errors:
            add(
                "其他校验错误",
                "待处理",
                "；".join(str(issue.get("message") or issue.get("code")) for issue in unhandled_errors),
                True,
            )
        blocking_count = sum(1 for item in items if item["blocking"])
        return {
            "period": period,
            "items": items,
            "blocking_count": blocking_count,
            "ready": blocking_count == 0,
        }

    def list_backups(self) -> List[Dict[str, Any]]:
        backups = []
        for path in sorted(self.backup_dir.glob("*.zip"), reverse=True):
            try:
                with zipfile.ZipFile(path) as archive:
                    manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
                manifest["path"] = str(path)
                manifest["size"] = path.stat().st_size
                backups.append(manifest)
            except (OSError, KeyError, zipfile.BadZipFile, json.JSONDecodeError):
                backups.append({
                    "name": path.stem,
                    "created_at": "损坏或未知",
                    "path": str(path),
                    "size": path.stat().st_size,
                })
        return backups

    def integrity_check(self) -> Dict[str, Any]:
        """Run SQLite integrity_check and validate every mirrored JSON document."""
        problems = []
        sqlite_result = []
        journal_mode = "unknown"
        with self._lock:
            try:
                sqlite_result = self._database_integrity(self._db)
                journal_mode = str(self._db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if sqlite_result != ["ok"]:
                    problems.append("SQLite完整性检查未通过：" + "；".join(sqlite_result[:5]))
                if journal_mode != "wal":
                    problems.append(f"SQLite日志模式异常：{journal_mode}")
                rows = self._db.execute(
                    "SELECT name, payload, checksum FROM documents ORDER BY name"
                ).fetchall()
                for name, payload_text, expected in rows:
                    actual = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
                    if actual != expected:
                        problems.append(f"数据校验码不一致：{name}")
                    try:
                        json.loads(payload_text)
                    except json.JSONDecodeError:
                        problems.append(f"SQLite数据无法解析：{name}")
            except (sqlite3.Error, AttributeError) as exc:
                problems.append(f"SQLite无法读取：{exc}")

            for name in self.DATA_FILES:
                path = self.data_dir / name
                if not path.exists():
                    if (
                        name in self.OPTIONAL_EMPTY_FILES
                        and self._read_database_document(name) is None
                    ):
                        continue
                    problems.append(f"数据镜像缺失：{name}")
                    continue
                try:
                    with open(path, encoding="utf-8") as handle:
                        mirror_payload = json.load(handle)
                except (OSError, json.JSONDecodeError):
                    problems.append(f"数据镜像损坏：{name}")
                    continue
                database_payload = self._read_database_document(name)
                if database_payload is not None and mirror_payload != database_payload:
                    problems.append(f"数据镜像与SQLite不一致：{name}")
        return {
            "ok": not problems,
            "sqlite": sqlite_result,
            "journal_mode": journal_mode,
            "problems": problems,
        }

    def repair_data(self) -> Dict[str, Any]:
        """Repair JSON mirrors from SQLite, or rebuild SQLite from readable mirrors."""
        repaired = []
        with self._lock:
            try:
                database_ok = self._database_integrity(self._db) == ["ok"]
            except (sqlite3.Error, AttributeError):
                database_ok = False
            if not database_ok:
                self._quarantine_database(sqlite3.DatabaseError("integrity_check失败"))
                self._initialize_database()
                repaired.append("已从JSON镜像重建SQLite账套")

            for name in self.DATA_FILES:
                payload = self._read_database_document(name)
                if payload is None:
                    path = self.data_dir / name
                    try:
                        with open(path, encoding="utf-8") as handle:
                            payload = json.load(handle)
                    except (OSError, json.JSONDecodeError):
                        if name in self.OPTIONAL_EMPTY_FILES:
                            payload = {}
                        else:
                            continue
                    self._write_database_document(name, payload)
                self._write_json_mirror(self.data_dir / name, payload)
                repaired.append(f"已修复{name}")
        result = self.integrity_check()
        result["repaired"] = repaired
        if not result["ok"]:
            raise ValueError("自动修复后仍有问题：" + "；".join(result["problems"][:5]))
        return result

    def startup_safety_check(self, keep: int = 5) -> Dict[str, Any]:
        integrity = self.integrity_check()
        if not integrity["ok"]:
            integrity = self.repair_data()
        backup = None
        if self.get_settings().get("accounting", {}).get("auto_backup", True):
            backup = self.create_backup("启动自动备份", kind="auto_startup")
            self._prune_startup_backups(keep)
        return {
            "integrity": integrity,
            "backup": str(backup) if backup else "",
            "recovery_notice": self.recovery_notice,
        }

    def _prune_startup_backups(self, keep: int):
        automatic = [
            row for row in self.list_backups()
            if row.get("kind") == "auto_startup" and row.get("files")
        ]
        for row in automatic[max(1, int(keep)):]:
            try:
                Path(row["path"]).unlink(missing_ok=True)
            except OSError:
                pass

    def create_backup(
        self, label: str = "手工备份", kind: str = "manual",
        *, allow_pending: bool = False,
    ) -> Path:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        safe_label = "".join(char for char in label if char not in '<>:"/\\|?*').strip()
        path = self.backup_dir / f"{timestamp}-{safe_label or '备份'}.zip"
        counter = 2
        while path.exists():
            path = self.backup_dir / f"{timestamp}-{safe_label or '备份'}-{counter}.zip"
            counter += 1
        manifest = {
            "name": safe_label or "备份",
            "created_at": _now(),
            "profile_key": self.profile_key,
            "profile_label": self.profile_label,
            "kind": kind,
            "storage": "sqlite_wal_with_json_mirror",
            "files": {},
        }
        with self._lock, tempfile.TemporaryDirectory() as temp_dir:
            if self._db is not None and self._db.in_transaction:
                raise ValueError(
                    "当前连接存在未提交事务，请完成或回滚后再创建备份"
                )
            accounting_lock = sqlite3.connect(
                str(self.database_path), timeout=30
            )
            accounting_lock.execute("BEGIN IMMEDIATE")
            if self.has_pending_v2_sync() and not allow_pending:
                accounting_lock.rollback()
                accounting_lock.close()
                raise ValueError("V1业务尚未同步完成到V2事件账本，请先完成同步再创建统一备份")
            event_ledger_path = self.data_dir / self.EVENT_LEDGER_FILE
            event_lock = None
            if event_ledger_path.exists():
                event_lock = sqlite3.connect(
                    str(event_ledger_path), timeout=30
                )
                try:
                    event_lock.execute("BEGIN IMMEDIATE")
                    projection_row = event_lock.execute(
                        "SELECT value FROM schema_meta "
                        "WHERE key='v1_projection_revision'"
                    ).fetchone()
                    if (
                        not allow_pending
                        and
                        projection_row is not None
                        and str(projection_row[0]) != str(self.document_revision())
                    ):
                        raise ValueError(
                            "V1与V2账本不在同一业务版本，请先同步后再备份"
                        )
                except Exception:
                    if event_lock is not None:
                        event_lock.close()
                    if accounting_lock is not None:
                        accounting_lock.rollback()
                        accounting_lock.close()
                    raise
            snapshot_path = Path(temp_dir) / self.DATABASE_FILE
            try:
                source = sqlite3.connect(
                    str(self.database_path), timeout=30
                )
                snapshot = sqlite3.connect(str(snapshot_path))
                try:
                    source.backup(snapshot)
                finally:
                    snapshot.close()
                    source.close()
                database_content = snapshot_path.read_bytes()
                event_ledger_content = None
                if event_ledger_path.exists():
                    event_snapshot_path = Path(temp_dir) / self.EVENT_LEDGER_FILE
                    source = sqlite3.connect(
                        str(event_ledger_path), timeout=30
                    )
                    target = sqlite3.connect(str(event_snapshot_path))
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                        source.close()
                    event_ledger_content = event_snapshot_path.read_bytes()
                document_contents: Dict[str, bytes] = {}
                snapshot_connection = sqlite3.connect(str(snapshot_path))
                try:
                    stored_documents = {
                        str(row[0]): str(row[1])
                        for row in snapshot_connection.execute(
                            "SELECT name, payload FROM documents"
                        )
                    }
                finally:
                    snapshot_connection.close()
                for name in self.DATA_FILES:
                    if name in stored_documents:
                        document_contents[name] = stored_documents[name].encode(
                            "utf-8"
                        )
                    else:
                        file_path = self.data_dir / name
                        if file_path.exists():
                            document_contents[name] = file_path.read_bytes()
                for name in self.AUDIT_FILES:
                    file_path = self.data_dir / name
                    if file_path.exists():
                        document_contents[name] = file_path.read_bytes()
            finally:
                for lock in (event_lock, accounting_lock):
                    if lock is None:
                        continue
                    try:
                        lock.rollback()
                    finally:
                        lock.close()
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(self.DATABASE_FILE, database_content)
                manifest["files"][self.DATABASE_FILE] = hashlib.sha256(
                    database_content
                ).hexdigest()
                if event_ledger_content is not None:
                    archive.writestr(self.EVENT_LEDGER_FILE, event_ledger_content)
                    manifest["files"][self.EVENT_LEDGER_FILE] = hashlib.sha256(
                        event_ledger_content
                    ).hexdigest()
                for name, content in document_contents.items():
                    archive.writestr(name, content)
                    manifest["files"][name] = hashlib.sha256(content).hexdigest()
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                )
        return path

    def validate_backup(self, path: Path) -> Dict[str, Any]:
        path = Path(path)
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            if manifest.get("profile_key") != self.profile_key:
                raise ValueError("备份账套方向与当前账套不一致")
            allowed = set(self.DATA_FILES) | set(self.AUDIT_FILES) | {
                self.DATABASE_FILE,
                self.EVENT_LEDGER_FILE,
            }
            for name, expected in manifest.get("files", {}).items():
                if name not in allowed:
                    raise ValueError(f"备份包含未知文件：{name}")
                content = archive.read(name)
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError(f"备份校验失败：{name}")
                if name not in {self.DATABASE_FILE, self.EVENT_LEDGER_FILE}:
                    parsed_content = json.loads(content.decode("utf-8"))
                    if name in self.AUDIT_FILES:
                        from logger import AuditLogger
                        verification = AuditLogger.verify_entries(parsed_content)
                        if verification["status"] == "invalid":
                            raise ValueError(
                                "备份中的操作日志签名校验失败："
                                + verification.get("message", "")
                            )
            if self.DATABASE_FILE in manifest.get("files", {}):
                with tempfile.TemporaryDirectory() as temp_dir:
                    database = Path(temp_dir) / self.DATABASE_FILE
                    database.write_bytes(archive.read(self.DATABASE_FILE))
                    connection = sqlite3.connect(str(database))
                    try:
                        if self._database_integrity(connection) != ["ok"]:
                            raise ValueError("备份中的SQLite账套完整性检查未通过")
                    finally:
                        connection.close()
            if self.EVENT_LEDGER_FILE in manifest.get("files", {}):
                with tempfile.TemporaryDirectory() as temp_dir:
                    ledger_file = Path(temp_dir) / self.EVENT_LEDGER_FILE
                    ledger_file.write_bytes(archive.read(self.EVENT_LEDGER_FILE))
                    connection = sqlite3.connect(str(ledger_file))
                    try:
                        try:
                            integrity = self._database_integrity(connection)
                        except sqlite3.DatabaseError as exc:
                            raise ValueError(
                                "备份中的v2事件账本不是有效SQLite数据库"
                            ) from exc
                        if integrity != ["ok"]:
                            raise ValueError(
                                "备份中的v2事件账本完整性检查未通过"
                            )
                    finally:
                        connection.close()
                    from ledger import Ledger

                    ledger = Ledger(ledger_file, device="backup-validator")
                    try:
                        ledger.rebuild_balances()
                        violations = ledger.invariants()
                        if violations:
                            raise ValueError(
                                "备份中的v2事件账本不变量检查未通过："
                                + "；".join(violations[:3])
                            )
                    finally:
                        ledger.close()
            return manifest

    def restore_backup(self, path: Path):
        self.validate_backup(path)
        # This rollback safety copy must preserve even a deliberately
        # unsynchronised V1 edit made while the bridge was closed.
        self.create_backup("恢复前自动备份", allow_pending=True)
        self._document_listener_suspended += 1
        listener_suspended = True

        def release_listener_suspension():
            nonlocal listener_suspended
            if listener_suspended:
                self._document_listener_suspended -= 1
                listener_suspended = False

        restored_database = False
        restored_had_ledger = False
        backup_audit: Dict[str, bytes] = {}
        with tempfile.TemporaryDirectory(prefix="accounting-restore-rollback-") as rollback_dir:
            rollback_root = Path(rollback_dir)
            accounting_before = rollback_root / self.DATABASE_FILE
            event_before = rollback_root / self.EVENT_LEDGER_FILE
            with self._lock:
                if self._db is not None:
                    target = sqlite3.connect(str(accounting_before))
                    try:
                        self._db.backup(target)
                    finally:
                        target.close()
            event_path = self.data_dir / self.EVENT_LEDGER_FILE
            if event_path.exists():
                source = sqlite3.connect(str(event_path), timeout=30)
                target = sqlite3.connect(str(event_before))
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
            original_audit = {
                name: (self.data_dir / name).read_bytes()
                if (self.data_dir / name).exists() else None
                for name in self.AUDIT_FILES
            }
            try:
                with zipfile.ZipFile(path) as archive:
                    manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
                    for audit_name in self.AUDIT_FILES:
                        if audit_name in manifest.get("files", {}):
                            backup_audit[audit_name] = archive.read(audit_name)
                    if self.DATABASE_FILE in manifest.get("files", {}):
                        restored = self.database_path.with_name(".accounting.db.restore")
                        restored.write_bytes(archive.read(self.DATABASE_FILE))
                        with self._lock:
                            self.close()
                            for suffix in ("-wal", "-shm"):
                                Path(f"{self.database_path}{suffix}").unlink(missing_ok=True)
                            restored.replace(self.database_path)
                            self._initialize_database()
                        restored_database = True
                    if self.EVENT_LEDGER_FILE in manifest.get("files", {}):
                        restored_had_ledger = True
                        restored_ledger = rollback_root / "incoming-v2.db"
                        restored_ledger.write_bytes(
                            archive.read(self.EVENT_LEDGER_FILE)
                        )
                        source = sqlite3.connect(str(restored_ledger))
                        target = sqlite3.connect(str(event_path), timeout=30)
                        try:
                            source.backup(target)
                        finally:
                            target.close()
                            source.close()
                    if not restored_database:
                        for name in manifest.get("files", {}):
                            if (
                                name in {self.DATABASE_FILE, self.EVENT_LEDGER_FILE}
                                or name in self.AUDIT_FILES
                            ):
                                continue
                            target = self.data_dir / name
                            payload = json.loads(archive.read(name).decode("utf-8"))
                            self._write_json(target, payload)
            except Exception as exc:
                # Both databases are part of one accounting unit.  If any
                # stage fails, restore the pre-operation SQLite snapshots and
                # derived mirrors so a half-restored ledger is never exposed.
                try:
                    with self._lock:
                        self.close()
                        if accounting_before.exists():
                            for suffix in ("-wal", "-shm"):
                                Path(f"{self.database_path}{suffix}").unlink(
                                    missing_ok=True
                                )
                            shutil.copy2(accounting_before, self.database_path)
                            self._initialize_database()
                    if event_before.exists():
                        source = sqlite3.connect(str(event_before))
                        target = sqlite3.connect(str(event_path), timeout=30)
                        try:
                            source.backup(target)
                        finally:
                            target.close()
                            source.close()
                    for name, content in original_audit.items():
                        path = self.data_dir / name
                        if content is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.write_bytes(content)
                    if accounting_before.exists():
                        self.repair_data()
                except Exception as rollback_exc:
                    release_listener_suspension()
                    raise ValueError(
                        f"备份恢复失败且回退原账套失败：{rollback_exc}"
                    ) from exc
                release_listener_suspension()
                raise
            finally:
                release_listener_suspension()
        if restored_database:
            # SQLite is authoritative.  Rebuild mirrors from it instead of
            # trusting possibly stale JSON snapshots carried in the archive.
            self.repair_data()
        archived_audit = ""
        for audit_name, content in backup_audit.items():
            if not content:
                continue
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            archive_path = (
                self.backup_dir
                / f"audit-from-restore-{stamp}-{audit_name}.json"
            )
            counter = 2
            while archive_path.exists():
                archive_path = (
                    self.backup_dir
                    / f"audit-from-restore-{stamp}-{counter}-{audit_name}.json"
                )
                counter += 1
            archive_path.write_bytes(content)
            archived_audit = str(archive_path)
        integrity = self.integrity_check()
        if not integrity["ok"]:
            raise ValueError("恢复后的账套未通过完整性检查")
        try:
            from logger import AuditLogger
            AuditLogger(
                self.data_dir / "operation_log.json",
                default_operator="系统",
            ).log(
                "备份恢复",
                f"从备份 {Path(path).name} 恢复会计数据；"
                f"备份内审计副本={archived_audit or '无'}",
            )
        except Exception as exc:
            self.recovery_notice = (
                "账套数据已恢复，但恢复审计记录写入失败：" + str(exc)
            )
        try:
            self._notify_document_listener([
                "__restore_v2_pair__"
                if restored_had_ledger else "__restore_v1_only__"
            ])
        except Exception as exc:
            self.recovery_notice = (
                "账套数据已恢复，但V1/V2账本对齐失败；"
                "系统已保留待同步标记：" + str(exc)
            )
            self._set_sync_pending(True)

    def import_backup(self, source: Path) -> Path:
        source = Path(source)
        self.validate_backup(source)
        target = self.backup_dir / source.name
        if target.resolve() != source.resolve():
            stem = target.stem
            counter = 2
            while target.exists():
                target = self.backup_dir / f"{stem}-{counter}.zip"
                counter += 1
            shutil.copy2(source, target)
        return target

    def delete_backup(self, path: Path):
        target = Path(path).resolve()
        if target.parent != self.backup_dir.resolve():
            raise ValueError("只能删除当前账套的备份")
        target.unlink(missing_ok=True)

    def close(self):
        with self._lock:
            if self._db is None:
                return
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._db.close()
            finally:
                self._db = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
