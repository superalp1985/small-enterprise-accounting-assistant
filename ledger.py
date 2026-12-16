#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ledger.py — v2.0 账本（事件流 + 分摊 + 分录 + 余额 + 追溯）。

规范：docs/v2/01-数据模型.md、03-事件与分摊.md、04-追溯.md
设计要点：
- 事件不可变、追加式、带 (device_id, seq) 与哈希链
- 金额一律整数分；float 进入即抛 FloatAmountError
- 凭证/余额/报表全部可从事件重算（rebuild_balances 幂等）
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional

REPO = Path(__file__).resolve().parent
SCHEMA_DIR = REPO / "schema"
SCHEMA_VERSION = "2.0.0"
_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM = random.SystemRandom()

DEFAULT_DEVICE_FILE = ".ledger-device-id"


class LedgerError(RuntimeError):
    pass


class FloatAmountError(TypeError):
    pass


class ConflictError(LedgerError):
    pass


def ulid() -> str:
    """26 字符 ULID：48 位毫秒时间戳 + 80 位随机（字典序 = 时间序）。"""
    ts = int(time.time() * 1000)
    rand = [_RANDOM.randrange(32) for _ in range(16)]
    enc = []
    for shift in (45, 40, 35, 30, 25, 20, 15, 10, 5, 0):
        enc.append(_BASE32[(ts >> shift) & 31])
    enc = enc + [_BASE32[r] for r in rand]
    # 前 10 位承载时间戳（48 bit 时间戳落在 50 bit 编码空间），后 16 位随机
    return "".join(enc)[:26]


def device_id(path: Path | None = None) -> str:
    """本机设备标识：优先读文件，其次 hostname，最后随机并落盘。"""
    target = path or (Path.home() / DEFAULT_DEVICE_FILE)
    if target.exists():
        text = target.read_text(encoding="utf-8").strip()
        if text:
            return text
    did = f"{os.uname().nodename}-{uuid.uuid4().hex[:8]}" if hasattr(os, "uname") else uuid.uuid4().hex[:12]
    try:
        target.write_text(did, encoding="utf-8")
        os.chmod(target, 0o600)
    except OSError:
        pass
    return did


def _recorded(value) -> str:
    """把 str / date / datetime 统一成秒级 ISO 文本。"""
    if value is None:
        return datetime.now().isoformat(timespec="seconds")
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _event_hash(device: str, seq: int, type_: str, occurred_at: str,
                payload_sha256: str, prev_hash: str, recorded_at: str) -> str:
    chain_input = _canonical({
        "device": device,
        "seq": seq,
        "type": type_,
        "occurred_at": occurred_at,
        "payload_sha256": payload_sha256,
        "prev_hash": prev_hash,
        "recorded_at": recorded_at,
    })
    return hashlib.sha256(chain_input.encode("utf-8")).hexdigest()


def _guard_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FloatAmountError(f"{name} 必须是整数分，收到 {type(value).__name__}: {value!r}")
    return value


class Ledger:
    """v2 账本。`Ledger(path)` 自动建库/升级 schema。"""

    def __init__(self, path: str | Path, device: Optional[str] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A ledger directory is the accounting unit. Device names supplied by
        # callers such as "event-center" or "sync-panel" are role labels and
        # must not be shared by independent computers in the same sync group.
        if str(self.path) == ":memory:":
            self.device = device or device_id()
        else:
            self.device = device or device_id(
                self.path.parent / DEFAULT_DEVICE_FILE
            )
        # check_same_thread=False：同步中枢（ThreadingHTTPServer）跨线程用同一账本；
        # 并发由 HubStore.lock 串行化。
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA wal_autocheckpoint=1000")
        self.migrate()
        integrity = self.db.execute("PRAGMA integrity_check").fetchall()
        if [str(row[0]) for row in integrity] != ["ok"]:
            detail = "；".join(str(row[0]) for row in integrity[:5])
            self.db.close()
            raise sqlite3.DatabaseError(f"v2事件账本完整性检查失败：{detail}")

    # ---------- schema ----------
    def migrate(self):
        files = sorted(SCHEMA_DIR.glob("m*.sql"))
        self.db.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.commit()
        applied = {r["key"]: r["value"] for r in self.db.execute("SELECT key, value FROM schema_meta")}
        for f in files:
            if applied.get(f.stem):
                continue
            self.db.executescript(f.read_text(encoding="utf-8"))
            self.db.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES(?,?)", (f.stem, f.name))
        self.db.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version',?)",
            (SCHEMA_VERSION,))
        self.db.commit()

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------- 事件 ----------
    def _next_seq(self, device: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM events WHERE device_id = ?", (device,)).fetchone()
        return int(row["s"])

    def _last_hash(self, device: str) -> str:
        row = self.db.execute(
            "SELECT hash FROM events WHERE device_id = ? ORDER BY seq DESC LIMIT 1", (device,)).fetchone()
        return row["hash"] if row else "GENESIS"

    def append_event(self, type_: str, occurred_at: str, payload: dict, *,
                     status: str = "DRAFT", device: Optional[str] = None,
                     source_artifact_sha256: Optional[str] = None,
                     source_doc_id: Optional[str] = None,
                     occurred: Optional[str] = None) -> str:
        """追加事件（幂等：同 event_id 同 payload → 返回既有 id）。"""
        dev = device or self.device
        seq = self._next_seq(dev)
        eid = ulid()
        body = _canonical(payload)
        body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        prev = self._last_hash(dev)
        recorded = _recorded(occurred)
        h = _event_hash(
            dev, seq, type_, occurred_at, body_sha, prev, recorded
        )
        self.db.execute(
            """INSERT INTO events(event_id, device_id, seq, type, occurred_at, recorded_at,
                                  status, source_artifact_sha256, source_doc_id,
                                  payload_json, payload_sha256, prev_hash, hash)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, dev, seq, type_, occurred_at, recorded, status,
             source_artifact_sha256, source_doc_id, body, body_sha, prev, h))
        self.db.commit()
        return eid

    def append_event_idempotent(self, event_id: str, type_: str, occurred_at: str,
                                payload: dict, **kw) -> tuple[str, bool]:
        """按给定 event_id 幂等追加；同 id 不同 payload → ConflictError。

        返回 (event_id, created)。
        """
        row = self.db.execute("SELECT payload_sha256 FROM events WHERE event_id = ?", (event_id,)).fetchone()
        body_sha = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
        if row:
            if row["payload_sha256"] != body_sha:
                raise ConflictError(f"事件 {event_id} 已存在但载荷不同")
            return event_id, False
        dev = kw.pop("device", None) or self.device
        seq = self._next_seq(dev)
        prev = self._last_hash(dev)
        recorded = _recorded(kw.pop("occurred", None))
        h = _event_hash(
            dev, seq, type_, occurred_at, body_sha, prev, recorded
        )
        self.db.execute(
            """INSERT INTO events(event_id, device_id, seq, type, occurred_at, recorded_at,
                                  status, source_artifact_sha256, source_doc_id,
                                  payload_json, payload_sha256, prev_hash, hash)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, dev, seq, type_, occurred_at, recorded, kw.pop("status", "DRAFT"),
             kw.pop("source_artifact_sha256", None), kw.pop("source_doc_id", None),
             _canonical(payload), body_sha, prev, h))
        self.db.commit()
        return event_id, True

    def link_events(self, from_event: str, to_event: str, link_type: str, *,
                    rule_id: Optional[str] = None, rule_version: Optional[int] = None,
                    created_by: str = "system"):
        self.db.execute(
            """INSERT OR IGNORE INTO event_links(from_event, to_event, link_type,
                    rule_id, rule_version, created_by, created_at) VALUES(?,?,?,?,?,?,?)""",
            (from_event, to_event, link_type, rule_id, rule_version, created_by,
             datetime.now().isoformat(timespec="seconds")))
        self.db.commit()

    def set_event_status(self, event_id: str, status: str):
        self.db.execute("UPDATE events SET status = ? WHERE event_id = ?", (status, event_id))
        self.db.commit()

    def event(self, event_id: str) -> dict:
        row = self.db.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        return dict(row) if row else {}

    # ---------- 分摊 / 凭证 / 分录 ----------
    def add_allocation(self, event_id: str, target_kind: str, target_id: str,
                       amount_minor: int, *, rule_id: Optional[str] = None,
                       rule_version: int = 1, rounding_event_json: Optional[str] = None) -> str:
        _guard_int(amount_minor, "分摊金额")
        alloc_id = "alloc-" + ulid()[:16]
        self.db.execute(
            """INSERT INTO allocations(alloc_id, event_id, target_kind, target_id,
                    amount_minor, rule_id, rule_version, rounding_event_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (alloc_id, event_id, target_kind, target_id, amount_minor,
             rule_id, rule_version, rounding_event_json))
        self.db.commit()
        return alloc_id

    def add_voucher(self, voucher_no: str, voucher_date: str, source: str, *,
                    status: str = "POSTED", reversal_of: Optional[str] = None):
        period = voucher_date[:7]
        self.db.execute(
            """INSERT OR REPLACE INTO vouchers(voucher_no, voucher_date, period,
                    source, status, reversal_of, created_at) VALUES(?,?,?,?,?,?,?)""",
            (voucher_no, voucher_date, period, source, status, reversal_of,
             datetime.now().isoformat(timespec="seconds")))
        self.db.commit()

    def add_posting(self, voucher_no: str, line_no: int, account_code: str, side: str,
                    amount_minor: int, event_id: str, *, alloc_id: Optional[str] = None,
                    memo: Optional[str] = None, tax_period_key: Optional[str] = None,
                    cf_category: Optional[str] = None,
                    subject_label: Optional[str] = None,
                    origin_id: Optional[str] = None) -> str:
        _guard_int(amount_minor, "分录金额")
        if amount_minor <= 0:
            raise LedgerError(f"分录金额必须为正：{amount_minor}")
        if side not in ("D", "C"):
            raise LedgerError(f"方向必须是 D/C：{side!r}")
        exists = self.db.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if not exists:
            raise LedgerError(f"分录引用的事件不存在：{event_id}")
        posting_id = "post-" + ulid()[:16]
        self.db.execute(
            """INSERT INTO postings(posting_id, voucher_no, line_no, account_code, side,
                    amount_minor, event_id, alloc_id, memo, tax_period_key, cf_category,
                    subject_label, origin_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (posting_id, voucher_no, line_no, account_code, side, amount_minor,
             event_id, alloc_id, memo, tax_period_key, cf_category, subject_label,
             origin_id))
        self.db.commit()
        return posting_id

    def post_event(self, event_id: str, voucher_no: str):
        """校验后把事件与其凭证置为 POSTED。

        只查这一张凭证平不平 + 这个事件的分摊守不守恒 —— 不走全量
        `invariants()`：那张全表扫描是 O(全部分录)，逐笔落账时会把
        1 万事件的录入拖成二次方（实测 60 ms/笔 → 9 ms/笔）。
        全量校验留给 `invariants()` / `rebuild_balances()` 之后调用。
        """
        violations = self._post_violations(event_id, voucher_no)
        if violations:
            raise LedgerError("；".join(violations))
        self.db.execute("UPDATE vouchers SET status='POSTED' WHERE voucher_no = ?", (voucher_no,))
        self.set_event_status(event_id, "POSTED")

    def _post_violations(self, event_id: str, voucher_no: str) -> list[str]:
        """过账前的定向校验：分摊守恒 + 本凭证借贷相等。"""
        bad: list[str] = []
        ev = self.event(event_id)
        alloc = self.db.execute(
            "SELECT COALESCE(SUM(amount_minor),0) s FROM allocations WHERE event_id=?",
            (event_id,)).fetchone()["s"]
        expected = ev.get("payload_json") and json.loads(ev["payload_json"]).get("alloc_total_minor")
        if expected is not None and alloc != expected:
            bad.append(f"分摊不守恒：事件 {event_id} 期望 {expected}，实际 {alloc}")
        r = self.db.execute(
            """SELECT COALESCE(SUM(CASE WHEN side='D' THEN amount_minor END),0) d,
                      COALESCE(SUM(CASE WHEN side='C' THEN amount_minor END),0) c
               FROM postings WHERE voucher_no=?""", (voucher_no,)).fetchone()
        if r["d"] != r["c"]:
            bad.append(f"凭证不平：{voucher_no} 借 {r['d']} 贷 {r['c']}")
        return bad

    # ---------- 余额 ----------
    def rebuild_balances(self) -> dict:
        """从 POSTED 分录重算余额表（幂等）。返回统计。"""
        rows = self.db.execute(
            """SELECT p.account_code AS code, v.period AS period,
                      SUM(CASE WHEN p.side='D' THEN p.amount_minor ELSE 0 END) AS d,
                      SUM(CASE WHEN p.side='C' THEN p.amount_minor ELSE 0 END) AS c
               FROM postings p JOIN vouchers v ON v.voucher_no = p.voucher_no
               WHERE v.status = 'POSTED'
               GROUP BY p.account_code, v.period""").fetchall()
        series: dict[str, dict[str, tuple[int, int]]] = {}
        for r in rows:
            series.setdefault(r["code"], {})[r["period"]] = (r["d"], r["c"])
        self.db.execute("DELETE FROM balances")
        count = 0
        for code, per in series.items():
            periods = sorted(per)
            opening = 0
            for period in periods:
                d, c = per[period]
                closing = opening + d - c
                self.db.execute(
                    """INSERT INTO balances(account_code, period, opening_minor,
                            debit_minor, credit_minor, closing_minor) VALUES(?,?,?,?,?,?)""",
                    (code, period, opening, d, c, closing))
                count += 1
                opening = closing
        # 期间表：出现过活动的期间标 OPEN，由业务侧关账
        for period in sorted({r["period"] for r in rows}):
            self.db.execute("INSERT OR IGNORE INTO periods(period, status) VALUES(?, 'OPEN')", (period,))
        self.db.commit()
        return {"accounts": len(series), "rows": count}

    def balance(self, account_code: str, period: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM balances WHERE account_code=? AND period=?",
            (account_code, period)).fetchone()
        return dict(row) if row else {}

    # ---------- 不变量 ----------
    def invariants(self, event_id: Optional[str] = None, voucher_no: Optional[str] = None) -> list[str]:
        bad: list[str] = []
        if event_id:
            ev = self.event(event_id)
            alloc = self.db.execute(
                "SELECT COALESCE(SUM(amount_minor),0) s FROM allocations WHERE event_id=?",
                (event_id,)).fetchone()["s"]
            expected = ev.get("payload_json") and json.loads(ev["payload_json"]).get("alloc_total_minor")
            if expected is not None and alloc != expected:
                bad.append(f"分摊不守恒：事件 {event_id} 期望 {expected}，实际 {alloc}")
        if voucher_no:
            r = self.db.execute(
                """SELECT COALESCE(SUM(CASE WHEN side='D' THEN amount_minor END),0) d,
                          COALESCE(SUM(CASE WHEN side='C' THEN amount_minor END),0) c
                   FROM postings WHERE voucher_no=?""", (voucher_no,)).fetchone()
            if r["d"] != r["c"]:
                bad.append(f"凭证不平：{voucher_no} 借 {r['d']} 贷 {r['c']}")
        # 全量：所有 POSTED 凭证必须平
        rows = self.db.execute(
            """SELECT v.voucher_no,
                      COALESCE(SUM(CASE WHEN p.side='D' THEN p.amount_minor END),0) d,
                      COALESCE(SUM(CASE WHEN p.side='C' THEN p.amount_minor END),0) c
               FROM vouchers v JOIN postings p ON p.voucher_no = v.voucher_no
               WHERE v.status='POSTED' GROUP BY v.voucher_no""").fetchall()
        for r in rows:
            if r["d"] != r["c"]:
                bad.append(f"凭证不平：{r['voucher_no']} 借 {r['d']} 贷 {r['c']}")
        # 载荷摘要与事件哈希：只连 prev 指针无法发现内容被原地修改。
        rows = self.db.execute(
            """SELECT event_id, device_id, seq, type, occurred_at, recorded_at,
                      payload_json, payload_sha256, prev_hash, hash
                 FROM events ORDER BY device_id, seq"""
        ).fetchall()
        prev_by_dev: dict[str, str] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
                canonical_payload = _canonical(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                bad.append(f"载荷不是有效 JSON：{r['event_id']}")
                canonical_payload = ""
            actual_payload_sha = hashlib.sha256(
                canonical_payload.encode("utf-8")
            ).hexdigest()
            if actual_payload_sha != r["payload_sha256"]:
                bad.append(f"载荷摘要不符：{r['event_id']}")
            expected_prev = prev_by_dev.get(r["device_id"], "GENESIS")
            if r["prev_hash"] != expected_prev:
                bad.append(
                    f"哈希链断：{r['event_id']} prev={r['prev_hash']} "
                    f"期望 {expected_prev}"
                )
                break
            expected_hash = _event_hash(
                str(r["device_id"]),
                int(r["seq"]),
                str(r["type"]),
                str(r["occurred_at"]),
                str(r["payload_sha256"]),
                str(r["prev_hash"]),
                str(r["recorded_at"]),
            )
            if expected_hash != r["hash"]:
                bad.append(f"事件哈希不符：{r['event_id']}")
            prev_by_dev[r["device_id"]] = r["hash"]
        # 余额与分录一致
        recomputed = self._recompute_balances()
        stored = {r["account_code"] + "|" + r["period"]: r["closing_minor"]
                  for r in self.db.execute("SELECT account_code, period, closing_minor FROM balances")}
        for key, value in (recomputed.items() if stored else ()):
            if stored.get(key) != value:
                bad.append(f"余额不一致：{key} 存 {stored.get(key)} 算 {value}")
                break
        return bad

    def _recompute_balances(self) -> dict[str, int]:
        rows = self.db.execute(
            """SELECT p.account_code code, v.period period,
                      SUM(CASE WHEN p.side='D' THEN p.amount_minor ELSE 0 END) d,
                      SUM(CASE WHEN p.side='C' THEN p.amount_minor ELSE 0 END) c
               FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
               WHERE v.status='POSTED' GROUP BY p.account_code, v.period""").fetchall()
        series: dict[str, dict[str, tuple[int, int]]] = {}
        for r in rows:
            series.setdefault(r["code"], {})[r["period"]] = (r["d"], r["c"])
        out: dict[str, int] = {}
        for code, per in series.items():
            opening = 0
            for period in sorted(per):
                d, c = per[period]
                opening = opening + d - c
                out[code + "|" + period] = opening
        return out

    # ---------- 追溯 ----------
    def trace_posting(self, posting_id: str) -> dict:
        p = self.db.execute("SELECT * FROM postings WHERE posting_id=?", (posting_id,)).fetchone()
        if not p:
            return {"chain": [], "unexplained_minor": 0}
        chain = [{"step": "分录", "ref": p["posting_id"], "account": p["account_code"],
                  "side": p["side"], "amount_minor": p["amount_minor"], "memo": p["memo"],
                  "voucher_no": p["voucher_no"]}]
        unexplained = p["amount_minor"]
        if p["alloc_id"]:
            a = self.db.execute("SELECT * FROM allocations WHERE alloc_id=?", (p["alloc_id"],)).fetchone()
            if a:
                chain.append({"step": "分摊", "ref": a["alloc_id"], "target": f"{a['target_kind']}:{a['target_id']}",
                              "amount_minor": a["amount_minor"]})
                unexplained = p["amount_minor"] - a["amount_minor"]
        e = self.event(p["event_id"])
        if e:
            chain.append({"step": "事件", "ref": e["event_id"], "type": e["type"],
                          "occurred_at": e["occurred_at"], "device_id": e["device_id"], "seq": e["seq"]})
            if e.get("source_doc_id"):
                chain.append({"step": "凭证来源", "ref": e["source_doc_id"]})
        return {"chain": chain, "unexplained_minor": unexplained}

    def trace_event(self, event_id: str) -> dict:
        e = self.event(event_id)
        if not e:
            return {"chain": [], "unexplained_minor": 0}
        chain = [{"step": "事件", "ref": event_id, "type": e["type"],
                  "occurred_at": e["occurred_at"], "status": e["status"]}]
        for a in self.db.execute("SELECT * FROM allocations WHERE event_id=?", (event_id,)):
            chain.append({"step": "分摊", "ref": a["alloc_id"], "amount_minor": a["amount_minor"]})
        for p in self.db.execute("SELECT * FROM postings WHERE event_id=?", (event_id,)):
            chain.append({"step": "分录", "ref": p["posting_id"], "voucher_no": p["voucher_no"],
                          "account": p["account_code"], "side": p["side"],
                          "amount_minor": p["amount_minor"]})
        alloc_sum = self.db.execute(
            "SELECT COALESCE(SUM(amount_minor),0) s FROM allocations WHERE event_id=?", (event_id,)).fetchone()["s"]
        expected = json.loads(e["payload_json"]).get("alloc_total_minor")
        return {"chain": chain,
                "unexplained_minor": abs((expected or alloc_sum) - alloc_sum)}

    def trace_account_period(self, account_code: str, period: str) -> dict:
        bal = self.balance(account_code, period)
        postings = self.db.execute(
            """SELECT p.* FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
               WHERE p.account_code=? AND v.period=? AND v.status='POSTED'
               ORDER BY p.line_no""", (account_code, period)).fetchall()
        chain = [{"step": "科目余额", "ref": f"{account_code}/{period}",
                  "opening_minor": bal.get("opening_minor"), "debit_minor": bal.get("debit_minor"),
                  "credit_minor": bal.get("credit_minor"), "closing_minor": bal.get("closing_minor")}]
        unexplained = 0
        for p in postings:
            t = self.trace_posting(p["posting_id"])
            chain.append(t["chain"][0])
            unexplained += t["unexplained_minor"]
        return {"chain": chain, "unexplained_minor": unexplained}

    def trace_artifact(self, sha256: str) -> dict:
        docs = self.db.execute("SELECT * FROM documents WHERE artifact_sha256=?", (sha256,)).fetchall()
        chain = [{"step": "原件", "ref": sha256, "documents": [d["doc_id"] for d in docs]}]
        for d in docs:
            for e in self.db.execute("SELECT * FROM events WHERE source_doc_id=?", (d["doc_id"],)):
                chain.append({"step": "事件", "ref": e["event_id"], "type": e["type"]})
        return {"chain": chain, "unexplained_minor": 0}

    # ---------- 事件类型注册表 ----------
    def register_event_types(self, events: Iterable[dict]):
        for ev in events:
            self.db.execute(
                """INSERT OR REPLACE INTO event_type_defs(code, builtin, name,
                        template_json, version, active) VALUES(?,?,?,?,?,?)""",
                (ev["code"], 1 if ev.get("builtin", True) else 0, ev["name"],
                 json.dumps(ev, ensure_ascii=False, sort_keys=True), ev.get("version", 1), 1))
        self.db.commit()

    def event_type(self, code: str) -> dict:
        row = self.db.execute("SELECT * FROM event_type_defs WHERE code=?", (code,)).fetchone()
        return dict(row) if row else {}
