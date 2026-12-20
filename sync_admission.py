"""Safe event admission for cross-device synchronization.

Formal events are admitted in per-device sequence order.  Events that arrive
before their predecessor, a parent voucher, or a complete correction branch
remain in ``sync_inbox`` and never create formal postings.  Economic invoice
identity is claimed in the same transaction as the event so two offline
devices cannot both post the same numbered invoice.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict
from typing import Any, Dict, Iterable, Optional

from events import EventEngine
from ledger import Ledger, LedgerError


def _sp():
    import sync_pack
    return sync_pack


def _now() -> str:
    return _sp()._now()


def _payload(row: dict) -> dict:
    try:
        value = json.loads(str(row.get("payload_json") or "{}"))
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _canonical_row(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _event_row_from_db(ledger: Ledger, event_id: str) -> Optional[dict]:
    row = ledger.db.execute(
        """SELECT event_id, device_id, seq, type, occurred_at, recorded_at,
                  status, source_artifact_sha256, source_doc_id,
                  payload_json, payload_sha256, prev_hash, hash
             FROM events WHERE event_id=?""",
        (event_id,),
    ).fetchone()
    return dict(row) if row else None


def _load_inbox_rows(ledger: Ledger) -> list[dict]:
    out = []
    for row in ledger.db.execute(
        "SELECT row_json FROM sync_inbox ORDER BY device_id, seq, event_id"
    ):
        try:
            item = json.loads(row["row_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def _stage_rows(ledger: Ledger, rows: Iterable[dict], reason: str) -> None:
    for row in rows:
        ledger.db.execute(
            """INSERT INTO sync_inbox(event_id, device_id, seq, row_json,
                                      reason, updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(event_id) DO UPDATE SET
                 device_id=excluded.device_id,
                 seq=excluded.seq,
                 row_json=excluded.row_json,
                 reason=excluded.reason,
                 updated_at=excluded.updated_at""",
            (
                str(row.get("event_id") or ""),
                str(row.get("device_id") or ""),
                int(row.get("seq") or 0),
                _canonical_row(row),
                reason,
                _now(),
            ),
        )


def _unstage_rows(ledger: Ledger, rows: Iterable[dict]) -> None:
    for row in rows:
        ledger.db.execute(
            "DELETE FROM sync_inbox WHERE event_id=?",
            (str(row.get("event_id") or ""),),
        )


def _make_units(rows: list[dict]) -> list[dict]:
    """Group correction members and sort each device's formal sequence."""
    groups: dict[str, list[dict]] = defaultdict(list)
    singles: list[dict] = []
    for row in rows:
        payload = _payload(row)
        cid = str(payload.get("runtime_v1_correction_id") or "")
        if cid and payload.get("runtime_v1_sync"):
            groups[cid].append(row)
        else:
            singles.append(row)
    units: list[dict] = []
    for row in singles:
        units.append({
            "rows": [row],
            "device_id": str(row.get("device_id") or ""),
            "start": int(row.get("seq") or 0),
            "end": int(row.get("seq") or 0),
            "correction_id": "",
            "invalid": "",
        })
    for cid, members in groups.items():
        parsed = [_payload(row) for row in members]
        parts = int(parsed[0].get("runtime_v1_correction_parts") or 0)
        indexes = sorted(int(item.get("runtime_v1_correction_index") or 0)
                         for item in parsed)
        devices = {str(row.get("device_id") or "") for row in members}
        ordered = sorted(
            members,
            key=lambda row: int(_payload(row).get("runtime_v1_correction_index") or 0),
        )
        seqs = sorted(int(row.get("seq") or 0) for row in ordered)
        invalid = ""
        if parts < 1 or indexes != list(range(1, parts + 1)):
            invalid = (
                f"更正事务 {cid} 不完整：期望 {parts} 条，收到 {indexes}"
            )
        elif len(devices) != 1:
            invalid = f"更正事务 {cid} 跨来源设备，拒绝合并为同一原子版本"
        elif len({(p.get("runtime_v1_target_event_id"), p.get("adjusted_voucher_no"),
                   p.get("runtime_v1_parent_revision"), p.get("runtime_v1_revision"),
                   p.get("runtime_v1_correction_parts")) for p in parsed}) != 1:
            invalid = f"更正事务 {cid} 目标或父版本不一致"
        elif any(r.get("type") != "ADJUSTMENT" or r.get("status") != "POSTED" for r in ordered):
            invalid = f"更正事务 {cid} 存在非法成员"
        elif [r["seq"] for r in ordered] != list(range(seqs[0], seqs[0] + len(seqs))):
            invalid = f"更正事务 {cid} 的来源事件序号不连续：{seqs}"
        units.append({
            "rows": ordered,
            "device_id": next(iter(devices)) if len(devices) == 1 else "",
            "start": seqs[0] if seqs else 0,
            "end": seqs[-1] if seqs else 0,
            "correction_id": cid,
            "invalid": invalid,
        })
    units.sort(key=lambda unit: (unit["device_id"], unit["start"], unit["correction_id"]))
    return units


def _target_state(
    ledger: Ledger,
    target: str,
    *,
    require_postings: bool = True,
    target_id: str = "",
) -> dict:
    """Return whether a logical voucher exists and its current effective revision."""
    target = str(target or "")
    actual_vouchers = set()
    target_events = set()
    if require_postings:
        candidates = ledger.db.execute(
            """SELECT DISTINCT e.event_id, e.type, e.payload_json,
                              p.voucher_no, v.status AS voucher_status
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE UPPER(v.status)='POSTED'"""
        )
    else:
        candidates = ledger.db.execute(
            """SELECT e.event_id, e.type, e.payload_json,
                      p.voucher_no, 'EVENT' AS voucher_status
                 FROM events e
                 LEFT JOIN postings p ON p.event_id=e.event_id
                WHERE UPPER(e.status)='POSTED'"""
        )
    for row in candidates:
        payload = _payload({"payload_json": row["payload_json"]})
        logical = str(payload.get("v1_voucher_no") or "")
        actual = str(row["voucher_no"] or "")
        if payload.get("adjusted_voucher_no"):
            continue
        if (row["event_id"] == target_id if target_id else target and target in (actual, logical)):
            actual_vouchers.add(actual or logical)
            target_events.add(str(row["event_id"]))
    if len(target_events) != 1:
        return {"exists": False, "revision": -1, "vouchers": set(), "events": set()}
    if not require_postings:
        actual_vouchers.add(target)
    revision = 0
    if require_postings:
        adjustment_candidates = ledger.db.execute(
            """SELECT e.event_id, e.payload_json, p.voucher_no
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'
                  AND UPPER(v.status)='POSTED'"""
        )
    else:
        adjustment_candidates = ledger.db.execute(
            """SELECT e.event_id, e.payload_json, p.voucher_no
                 FROM events e
                 LEFT JOIN postings p ON p.event_id=e.event_id
                WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'"""
        )
    for row in adjustment_candidates:
        payload = _payload({"payload_json": row["payload_json"]})
        adjusted = str(payload.get("adjusted_voucher_no") or "")
        target_event = str(payload.get("runtime_v1_target_event_id") or "")
        if (target_event in target_events if target_event else adjusted in actual_vouchers or adjusted == target):
            revision = max(revision, int(payload.get("runtime_v1_revision") or 0))
    return {
        "exists": True,
        "revision": revision,
        "vouchers": actual_vouchers,
        "events": target_events,
    }


def _parent_branch_conflict(
    ledger: Ledger,
    target: str,
    parent_revision: int,
    correction_id: str,
    state: dict,
    *,
    require_postings: bool = True,
) -> Optional[dict]:
    """Find another posted correction from the same parent version."""
    if not correction_id:
        return None
    if require_postings:
        candidates = ledger.db.execute(
            """SELECT e.event_id, e.payload_json, p.voucher_no
                 FROM events e JOIN postings p ON p.event_id=e.event_id
                 JOIN vouchers v ON v.voucher_no=p.voucher_no
                WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'
                  AND UPPER(v.status)='POSTED'"""
        )
    else:
        candidates = ledger.db.execute(
            """SELECT e.event_id, e.payload_json, p.voucher_no
                 FROM events e
                 LEFT JOIN postings p ON p.event_id=e.event_id
                WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'"""
        )
    for row in candidates:
        payload = _payload({"payload_json": row["payload_json"]})
        adjusted = str(payload.get("adjusted_voucher_no") or "")
        target_event = str(payload.get("runtime_v1_target_event_id") or "")
        if not (target_event in state["events"] if target_event else
                adjusted in state["vouchers"] or adjusted == target):
            continue
        if int(payload.get("runtime_v1_parent_revision", -1)) != int(parent_revision):
            continue
        other_cid = str(payload.get("runtime_v1_correction_id") or "")
        if other_cid and other_cid != correction_id:
            return {
                "event_id": str(row["event_id"]),
                "correction_id": other_cid,
                "payload": payload,
            }
    return None


def _invoice_identities(payload: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen = set()
    for line in payload.get("lines") or []:
        if not isinstance(line, dict):
            continue
        number = str(line.get("invoice_no") or "").strip().upper()
        if not number:
            continue
        code = str(line.get("invoice_code") or "").strip().upper()
        key = (code, number)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _economic_conflict(
    ledger: Ledger,
    row: dict,
    payload: dict,
) -> Optional[dict]:
    if row.get("status") != "POSTED" or payload.get("adjusted_voucher_no") or payload.get("opening") is not None:
        return None
    keys = _invoice_identities(payload)
    if not keys:
        return None
    sp = _sp()
    for existing in ledger.db.execute(
        """SELECT claim_key, event_id, device_id, claim_json
             FROM sync_economic_claims
            WHERE active=1 AND claim_type='INVOICE'"""
    ):
        try:
            old = json.loads(existing["claim_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        old_key = (
            str(old.get("invoice_code") or "").upper(),
            str(old.get("invoice_no") or "").upper(),
        )
        for key in keys:
            if (
                str(existing["event_id"] or "") != str(row.get("event_id") or "")
                and sp.invoice_keys_compatible(
                    (key[0], key[1]), old_key
                )
            ):
                if ledger.db.execute(
                    """SELECT 1 FROM sync_conflicts WHERE state IN ('RESOLVED','IGNORED')
                         AND event_id=? AND device_id=? AND kind='ECONOMIC_DUPLICATE'
                         AND json_extract(remote_json,'$.hash')=?""",
                    (row["event_id"], row["device_id"], row["hash"])
                ).fetchone():
                    return {
                        "resolved_equivalent": True,
                        "claim_key": str(existing["claim_key"]),
                        "event_id": str(existing["event_id"]),
                        "identity": old,
                    }
                return {
                    "claim_key": str(existing["claim_key"]),
                    "event_id": str(existing["event_id"]),
                    "device_id": str(existing["device_id"]),
                    "identity": old,
                }
    return None


def _claim_event(
    ledger: Ledger,
    row: dict,
    payload: dict,
) -> None:
    if row.get("status", "POSTED") != "POSTED":
        return
    released = payload.get("reverses_event_id")
    if (payload.get("runtime_v1_snapshot") or {}).get("posted") is False:
        released = payload.get("runtime_v1_target_event_id")
    if released:
        ledger.db.execute(
            "UPDATE sync_economic_claims SET active=0, released_reason=?,updated_at=? WHERE event_id=?",
            (row["event_id"], _now(), released))
        return
    if (payload.get("runtime_v1_snapshot") or {}).get("posted") is False:
        return
    if payload.get("adjusted_voucher_no") or payload.get("opening") is not None:
        return
    event_id = str(row.get("event_id") or "")
    for code, number in _invoice_identities(payload):
        key = f"INVOICE|{code}|{number}"
        ledger.db.execute(
            """INSERT INTO sync_economic_claims(
                   claim_key, event_id, device_id, claim_type, claim_json,
                   active, released_reason, updated_at)
               VALUES(?,?,?,?,?,1,NULL,?)
               ON CONFLICT(claim_key) DO UPDATE SET
                 event_id=excluded.event_id,
                 device_id=excluded.device_id,
                 claim_json=excluded.claim_json,
                 active=1,
                 released_reason=NULL,
                 updated_at=excluded.updated_at
               WHERE sync_economic_claims.active=0
                  OR sync_economic_claims.event_id=excluded.event_id""",
            (
                key,
                event_id,
                str(row.get("device_id") or ""),
                "INVOICE",
                json.dumps(
                    {"invoice_code": code, "invoice_no": number},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                _now(),
            ),
        )


def _backfill_claims(ledger: Ledger) -> None:
    """Register identities of pre-existing events before comparing newcomers."""
    sp = _sp()
    ledger.db.execute("DELETE FROM sync_economic_claims")
    for row in ledger.db.execute(
        """SELECT event_id, device_id, payload_json FROM events
             WHERE status='POSTED' AND (instr(payload_json,'invoice_no')
                OR instr(payload_json,'reverses_event_id') OR instr(payload_json,'runtime_v1_snapshot'))
             ORDER BY rowid"""
    ):
        payload = _payload({"payload_json": row["payload_json"]})
        if payload.get("adjusted_voucher_no") or payload.get("reverses_event_id"):
            _claim_event(ledger, dict(row), payload)
            continue
        identities = _invoice_identities(payload)
        if not identities or payload.get("adjusted_voucher_no"):
            continue
        for code, number in identities:
            compatible = None
            for existing in ledger.db.execute(
                """SELECT claim_key, event_id, claim_json
                     FROM sync_economic_claims
                    WHERE active=1 AND claim_type='INVOICE'"""
            ):
                try:
                    old = json.loads(existing["claim_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if sp.invoice_keys_compatible(
                    (code, number),
                    (
                        str(old.get("invoice_code") or "").upper(),
                        str(old.get("invoice_no") or "").upper(),
                    ),
                ):
                    compatible = str(existing["event_id"])
                    break
            if compatible and compatible != str(row["event_id"]):
                continue
            _claim_event(
                ledger,
                {
                    "event_id": str(row["event_id"]),
                    "device_id": str(row["device_id"]),
                },
                {"lines": [{
                    "invoice_code": code,
                    "invoice_no": number,
                }]},
            )


def _posting_rows(ledger: Ledger, event_id: str) -> list[sqlite3.Row]:
    return ledger.db.execute(
        """SELECT p.account_code, p.side, p.amount_minor, p.memo,
                  p.tax_period_key, p.cf_category, p.subject_label,
                  p.origin_id, p.voucher_no, v.status AS voucher_status
             FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
            WHERE p.event_id=? ORDER BY p.voucher_no, p.line_no""",
        (event_id,),
    ).fetchall()


def _ensure_replayed(
    ledger: Ledger,
    row: dict,
    engine: EventEngine,
) -> bool:
    """Repair missing or partially persisted derived postings for one event."""
    sp = _sp()
    event_id = str(row.get("event_id") or "")
    payload = _payload(row)
    specs = sp._posting_specs_from_payload(ledger, row, payload, engine)
    existing = _posting_rows(ledger, event_id)
    incoming_status = "DRAFT" if str(row.get("status") or "POSTED").upper() == "DRAFT" else "POSTED"
    if not specs:
        # Opening events are carried as formal event facts without voucher
        # postings and are projected separately from opening documents.
        return False
    if not existing:
        sp.replay_event(ledger, row, engine=engine, commit=False)
        return True
    vouchers = {str(item["voucher_no"]) for item in existing}
    if len(vouchers) != 1:
        raise LedgerError(f"事件 {event_id} 对应多个派生成交凭证，拒绝自动修复")
    actual = [
        (str(item["account_code"]), str(item["side"]).upper(),
         int(item["amount_minor"]))
        for item in existing
    ]
    expected = [
        (str(item["account_code"]), str(item["side"]).upper(),
         int(item["amount_minor"]))
        for item in specs
    ]
    if actual != expected:
        raise LedgerError(
            f"事件 {event_id} 的既有分录与事件载荷不一致，拒绝重复累计"
        )
    local = ledger.db.execute(
        "SELECT status FROM events WHERE event_id=?", (event_id,)
    ).fetchone()
    local_status = str(local["status"] if local else "").upper()
    voucher_status = str(existing[0]["voucher_status"] or "").upper()
    if incoming_status == "POSTED" and (
        local_status != "POSTED" or voucher_status != "POSTED"
    ):
        ledger.post_event(event_id, str(existing[0]["voucher_no"]), commit=False)
        return True
    if incoming_status == "DRAFT" and voucher_status == "POSTED":
        raise LedgerError(f"事件 {event_id} 已正式过账，不能用旧草稿覆盖")
    return False


def _record_correction_branch(
    ledger: Ledger,
    unit: dict,
    winner: dict,
) -> str:
    sp = _sp()
    local_members = []
    winner_cid = str(winner.get("correction_id") or "")
    for row in ledger.db.execute(
        """SELECT e.event_id, e.device_id, e.seq, e.type, e.occurred_at,
                  e.recorded_at, e.status, e.source_artifact_sha256,
                  e.source_doc_id, e.payload_json, e.payload_sha256,
                  e.prev_hash, e.hash
             FROM events e LEFT JOIN postings p ON p.event_id=e.event_id
            WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'
            GROUP BY e.event_id ORDER BY e.seq"""
    ):
        payload = _payload({"payload_json": row["payload_json"]})
        if str(payload.get("runtime_v1_correction_id") or "") == winner_cid:
            local_members.append(dict(row))
    local = {
        "correction_id": winner_cid,
        "event_id": str((local_members[0] if local_members else {}).get("event_id") or winner.get("event_id") or ""),
        "members": local_members,
    }
    remote = {
        "correction_id": unit["correction_id"],
        "members": unit["rows"],
    }
    first = unit["rows"][0]
    return sp._conflict(
        ledger,
        sp.CONFLICT_CORRECTION_BRANCH,
        str(first.get("event_id") or ""),
        str(first.get("device_id") or ""),
        local,
        remote,
    )


def merge_events(
    ledger: Ledger,
    rows: Iterable[dict],
    *,
    replay: bool = True,
    engine: Optional[EventEngine] = None,
) -> dict:
    """Merge events with strict sequence, dependency and economic guards."""
    sp = _sp()
    if ledger.db.in_transaction:
        raise ValueError("调用方事务中不能执行同步合并")
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        return _merge_locked(ledger, rows, replay=replay, engine=engine)


def _merge_locked(ledger, rows, *, replay, engine=None):
    sp = _sp()
    eng = engine or EventEngine(ledger)
    out = {
        "added": 0, "skipped": 0, "conflicts": 0,
        "replayed": 0, "errors": [],
    }
    _backfill_claims(ledger)
    inbox_rows = _load_inbox_rows(ledger)
    incoming_by_id: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("event_id"):
            raise ValueError("同步事件缺少身份")
        prior = incoming_by_id.setdefault(row["event_id"], dict(row))
        if prior != row:
            raise ValueError("同一批次存在不同版本的同编号事件")
    for row in inbox_rows:
        event_id = str(row.get("event_id") or "")
        if event_id in incoming_by_id and incoming_by_id[event_id].get("hash") != row.get("hash"):
            raise ValueError("待处理的同步事件与本次载荷不一致")
        if event_id not in incoming_by_id:
            incoming_by_id[event_id] = row
    units = _make_units(list(incoming_by_id.values()))
    expected: dict[str, int] = {}
    for row in ledger.db.execute(
        "SELECT device_id, COALESCE(MAX(seq),0) AS max_seq "
        "FROM events GROUP BY device_id"
    ):
        expected[str(row["device_id"])] = int(row["max_seq"]) + 1
    permanent_blocked: dict[str, bool] = defaultdict(bool)
    pending: list[dict] = []
    pending_errors: dict[str, str] = {}

    # Cross-device dependencies can resolve once another device in the same
    # batch is admitted; repeat until no new formal event makes progress.
    for _cycle in range(max(1, len(units) + 1)):
        next_pending: list[dict] = []
        progress = False
        pending_errors = {}
        blocked: dict[str, bool] = defaultdict(
            bool, {key: value for key, value in permanent_blocked.items()}
        )
        for unit in units:
            device = str(unit["device_id"] or "")
            rows_in_unit = unit["rows"]
            if unit.get("invalid"):
                if not blocked[device]:
                    message = str(unit["invalid"])
                    out["errors"].append(message)
                    first = rows_in_unit[0] if rows_in_unit else {}
                    sp._conflict(
                        ledger, sp.CONFLICT_CORRECTION_BRANCH,
                        str(first.get("event_id") or ""), device,
                        {"reason": "invalid correction group"},
                        {"correction_id": unit.get("correction_id"),
                         "members": rows_in_unit, "reason": message},
                    )
                    out["conflicts"] += 1
                    blocked[device] = True
                    permanent_blocked[device] = True
                continue
            existing = [
                ledger.db.execute(
                    "SELECT payload_sha256, status, hash FROM events WHERE event_id=?",
                    (str(row.get("event_id") or ""),),
                ).fetchone()
                for row in rows_in_unit
            ]
            if any(existing) and not all(existing):
                message = (
                    f"事件组 {unit.get('correction_id') or rows_in_unit[0].get('event_id')} "
                    "仅部分已存在，保留现场等待人工核对"
                )
                if not blocked[device]:
                    out["errors"].append(message)
                    first = rows_in_unit[0]
                    sp._conflict(
                        ledger, sp.CONFLICT_PAYLOAD,
                        str(first.get("event_id") or ""), device,
                        {"existing": [
                            str(item["payload_sha256"]) if item else ""
                            for item in existing
                        ]},
                        {"rows": rows_in_unit, "reason": message},
                    )
                    out["conflicts"] += 1
                    blocked[device] = True
                    permanent_blocked[device] = True
                continue
            if all(existing):
                mismatched = any(
                    str(saved["payload_sha256"]) != str(row.get("payload_sha256") or "")
                    for saved, row in zip(existing, rows_in_unit)
                )
                if mismatched:
                    if not blocked[device]:
                        first = rows_in_unit[0]
                        sp._conflict(
                            ledger, sp.CONFLICT_PAYLOAD,
                            str(first.get("event_id") or ""), device,
                            {
                                "event_id": str(first.get("event_id") or ""),
                                "payload_sha256": str(existing[0]["payload_sha256"]),
                            },
                            {**first, "payload": _payload(first)},
                        )
                        out["conflicts"] += 1
                        blocked[device] = True
                        permanent_blocked[device] = True
                    continue
                if any(sp._valid_event_row(item) or saved["hash"] != item["hash"]
                       for saved, item in zip(existing, rows_in_unit)):
                    out["errors"].append("重传事件身份或内容与本地不一致")
                    permanent_blocked[device] = blocked[device] = True
                    continue
                suppressed_flags = [
                    ledger.db.execute(
                        "SELECT 1 FROM sync_suppressed_events WHERE event_id=?",
                        (str(row.get("event_id") or ""),),
                    ).fetchone() is not None
                    for row in rows_in_unit
                ]
                if any(suppressed_flags):
                    if not all(suppressed_flags):
                        if not blocked[device]:
                            out["errors"].append(
                                "事件组混合了已抑制与正式事件，等待人工核对"
                            )
                            blocked[device] = True
                            permanent_blocked[device] = True
                        continue
                    out["skipped"] += len(rows_in_unit)
                    if not blocked[device] and unit["start"] == expected.get(device, 1):
                        expected[device] = unit["end"] + 1
                    continue
                repaired = False
                if replay:
                    try:
                        ledger.db.execute("SAVEPOINT repair_existing")
                        for row in rows_in_unit:
                            if _economic_conflict(ledger, row, _payload(row)):
                                raise LedgerError("该发票已被另一笔业务认领，不能补过账")
                            repaired = _ensure_replayed(ledger, row, eng) or repaired
                            if repaired:
                                _claim_event(ledger, row, _payload(row))
                        ledger.db.execute("RELEASE repair_existing")
                    except Exception as exc:
                        ledger.db.execute("ROLLBACK TO repair_existing")
                        ledger.db.execute("RELEASE repair_existing")
                        if not blocked[device]:
                            out["errors"].append(
                                f"{rows_in_unit[0].get('event_id')}: {exc}"
                            )
                            blocked[device] = True
                            permanent_blocked[device] = True
                        continue
                for row in rows_in_unit:
                    incoming_revision = int(row.get("status_revision") or 0)
                    if incoming_revision > 0:
                        ledger.db.execute(
                            """UPDATE events
                                  SET status_revision=MAX(
                                      COALESCE(status_revision,0), ?)
                                WHERE event_id=?""",
                            (
                                incoming_revision,
                                str(row.get("event_id") or ""),
                            ),
                        )
                _unstage_rows(ledger, rows_in_unit)
                out["skipped"] += len(rows_in_unit)
                if repaired:
                    out["replayed"] += len(rows_in_unit)
                if not blocked[device] and unit["start"] == expected.get(device, 1):
                    expected[device] = unit["end"] + 1
                continue

            # Validate all rows before they can advance a device stream.
            invalid_rows = []
            for row in rows_in_unit:
                errors = sp._valid_event_row(row)
                if errors:
                    invalid_rows.append((row, errors))
            if invalid_rows:
                if not blocked[device]:
                    first, errors = invalid_rows[0]
                    sp._conflict(
                        ledger, sp.CONFLICT_EVENT_HASH,
                        str(first.get("event_id") or ""), device,
                        {"reason": "incoming event failed integrity validation"},
                        {**first, "errors": errors},
                    )
                    out["conflicts"] += 1
                    out["errors"].append(
                        f"{first.get('event_id')}: " + "；".join(errors)
                    )
                    blocked[device] = True
                    permanent_blocked[device] = True
                continue

            expected_seq = expected.get(device, 1)
            if blocked[device]:
                next_pending.append(unit)
                pending_errors[str(rows_in_unit[0].get("event_id") or "")] = (
                    f"设备 {device} 的前序事件未接受，seq {unit['start']} 暂存待重试"
                )
                continue
            if unit["start"] < expected_seq:
                sp._conflict(
                    ledger, sp.CONFLICT_SEQ,
                    str(rows_in_unit[0].get("event_id") or ""), device,
                    {"driver": device, "seq": unit["start"]},
                    {**rows_in_unit[0], "reason": "sequence already occupied"},
                )
                out["conflicts"] += 1
                blocked[device] = True
                permanent_blocked[device] = True
                continue
            if unit["start"] > expected_seq:
                blocked[device] = True
                next_pending.append(unit)
                pending_errors[str(rows_in_unit[0].get("event_id") or "")] = (
                    f"设备 {device} 事件序列缺口：期望 {expected_seq}，收到 {unit['start']}"
                )
                continue

            previous = ledger._last_hash(device)
            if any(row["prev_hash"] != prev for row, prev in zip(
                rows_in_unit, [previous] + [r["hash"] for r in rows_in_unit[:-1]]
            )):
                message = f"来源 {device} 的事件前序摘要不一致"
                sp._conflict(ledger, sp.CONFLICT_EVENT_HASH, rows_in_unit[0]["event_id"],
                             device, {"reason": message}, rows_in_unit[0])
                out["errors"].append(message)
                out["conflicts"] += 1
                permanent_blocked[device] = blocked[device] = True
                continue
            first_payload = _payload(rows_in_unit[0])
            parent_revision = first_payload.get("runtime_v1_parent_revision")
            if parent_revision is not None and first_payload.get("runtime_v1_sync"):
                target = str(first_payload.get("adjusted_voucher_no") or "")
                state = _target_state(
                    ledger, target, require_postings=replay,
                    target_id=str(first_payload.get("runtime_v1_target_event_id") or "")
                )
                wanted_revision = int(parent_revision)
                if not state["exists"] or state["revision"] < wanted_revision:
                    blocked[device] = True
                    next_pending.append(unit)
                    pending_errors[str(rows_in_unit[0].get("event_id") or "")] = (
                        f"更正事务依赖的原凭证或父版本尚未到达："
                        f"{target}@v{wanted_revision}"
                    )
                    continue
                branch = _parent_branch_conflict(
                    ledger,
                    target,
                    wanted_revision,
                    str(unit.get("correction_id") or
                        first_payload.get("runtime_v1_correction_id") or ""),
                    state,
                    require_postings=replay,
                )
                if branch or state["revision"] != wanted_revision:
                    if not branch:
                        raise LedgerError("父版本已过期，拒绝追加更正")
                    _record_correction_branch(ledger, unit, branch)
                    out["conflicts"] += 1
                    out["errors"].append(
                        f"更正事务 {unit.get('correction_id') or first_payload.get('runtime_v1_correction_id')} "
                        f"与 {branch['correction_id']} 基于同一父版本发生分叉"
                    )
                    blocked[device] = True
                    permanent_blocked[device] = True
                    continue

            economic_hit = None
            for row in rows_in_unit:
                economic_hit = _economic_conflict(ledger, row, _payload(row))
                if economic_hit:
                    if economic_hit.get("resolved_equivalent"):
                        for row_item in rows_in_unit:
                            ledger.db.execute(
                                """INSERT INTO events(
                                       event_id, device_id, seq, type, occurred_at,
                                       recorded_at, status, source_artifact_sha256,
                                       source_doc_id, payload_json, payload_sha256,
                                       prev_hash, hash, status_revision)
                                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                                (
                                    str(row_item.get("event_id") or ""),
                                    str(row_item.get("device_id") or device),
                                    int(row_item.get("seq") or 0),
                                    str(row_item.get("type") or ""),
                                    str(row_item.get("occurred_at") or ""),
                                    str(row_item.get("recorded_at") or _now()),
                                    "DRAFT",
                                    row_item.get("source_artifact_sha256"),
                                    row_item.get("source_doc_id"),
                                    str(row_item.get("payload_json") or "{}"),
                                    str(row_item.get("payload_sha256") or ""),
                                    str(row_item.get("prev_hash") or ""),
                                    str(row_item.get("hash") or ""),
                                ),
                            )
                            ledger.db.execute(
                                """INSERT INTO sync_suppressed_events(
                                       event_id, device_id, seq, payload_sha256,
                                       reason, suppressed_at)
                                   VALUES(?,?,?,?,?,?)""",
                                (
                                    str(row_item.get("event_id") or ""),
                                    str(row_item.get("device_id") or device),
                                    int(row_item.get("seq") or 0),
                                    str(row_item.get("payload_sha256") or ""),
                                    "resolved_equivalent_economic_event",
                                    _now(),
                                ),
                            )
                        _unstage_rows(ledger, rows_in_unit)
                        out["skipped"] += len(rows_in_unit)
                        expected[device] = unit["end"] + 1
                        progress = True
                        break
                    sp._conflict(
                        ledger, sp.CONFLICT_ECONOMIC_DUPLICATE,
                        str(row.get("event_id") or ""), device,
                        economic_hit, {**row, "payload": _payload(row)},
                    )
                    out["conflicts"] += 1
                    out["errors"].append(
                        f"发票 {economic_hit['identity'].get('invoice_no', '')} "
                        "已在另一设备正式入账，拒绝重复经济影响"
                    )
                    break
            if economic_hit and economic_hit.get("resolved_equivalent"):
                continue
            if economic_hit:
                blocked[device] = True
                permanent_blocked[device] = True
                continue

            try:
                ledger.db.execute("SAVEPOINT admit_unit")
                for row in rows_in_unit:
                    ledger.db.execute(
                        """INSERT INTO events(
                               event_id, device_id, seq, type, occurred_at,
                               recorded_at, status, source_artifact_sha256,
                               source_doc_id, payload_json, payload_sha256,
                               prev_hash, hash, status_revision)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            str(row.get("event_id") or ""),
                            str(row.get("device_id") or device),
                            int(row.get("seq") or 0),
                            str(row.get("type") or ""),
                            str(row.get("occurred_at") or ""),
                            str(row.get("recorded_at") or _now()),
                            str(row.get("status") or "POSTED"),
                            row.get("source_artifact_sha256"),
                            row.get("source_doc_id"),
                            str(row.get("payload_json") or "{}"),
                            str(row.get("payload_sha256") or ""),
                            str(row.get("prev_hash") or ""),
                            str(row.get("hash") or ""),
                            int(row.get("status_revision") or 0),
                        ),
                    )
                    if replay:
                        sp.replay_event(ledger, row, engine=eng, commit=False)
                    _claim_event(ledger, row, _payload(row))
                _unstage_rows(ledger, rows_in_unit)
                ledger.db.execute("RELEASE admit_unit")
                out["added"] += len(rows_in_unit)
                if replay:
                    out["replayed"] += len(rows_in_unit)
                expected[device] = unit["end"] + 1
                progress = True
            except sqlite3.IntegrityError as exc:
                ledger.db.execute("ROLLBACK TO admit_unit")
                ledger.db.execute("RELEASE admit_unit")
                sp._conflict(
                    ledger, sp.CONFLICT_SEQ,
                    str(rows_in_unit[0].get("event_id") or ""), device,
                    {"device_id": device, "seq": rows_in_unit[0].get("seq")},
                    {**rows_in_unit[0], "reason": str(exc)},
                )
                out["conflicts"] += 1
                out["errors"].append(f"{rows_in_unit[0].get('event_id')}: {exc}")
                blocked[device] = True
                permanent_blocked[device] = True
            except Exception as exc:
                ledger.db.execute("ROLLBACK TO admit_unit")
                ledger.db.execute("RELEASE admit_unit")
                sp._conflict(
                    ledger, sp.CONFLICT_REPLAY,
                    str(rows_in_unit[0].get("event_id") or ""),
                    str(rows_in_unit[0].get("device_id") or device),
                    {"type": rows_in_unit[0].get("type")},
                    {"reason": str(exc)},
                )
                out["conflicts"] += 1
                out["errors"].append(
                    f"{rows_in_unit[0].get('event_id')}: {exc}"
                )
                blocked[device] = True
                permanent_blocked[device] = True
        pending = next_pending
        if not pending or not progress:
            break
        units = pending

    for unit in pending:
        rows_in_unit = unit["rows"]
        _stage_rows(
            ledger,
            rows_in_unit,
            pending_errors.get(
                str(rows_in_unit[0].get("event_id") or ""),
                "等待前序事件或依赖到达",
            ),
        )
        message = pending_errors.get(
            str(rows_in_unit[0].get("event_id") or ""),
            "等待前序事件或依赖到达",
        )
        if message not in out["errors"]:
            out["errors"].append(message)

    # Each unit is admitted or repaired inside its own SAVEPOINT.  A bad
    # later unit never removes an already-contiguous valid prefix; it stays
    # staged and blocks only its own device stream.
    return out
