"""sync_pack.py — 迁移包与双向同步（M5）。

规范：`docs/v2/06-迁移包与同步.md`。

    bundle.zip
    ├── manifest.json        # 唯一可信入口：files[]（path/sha256/size）、schema_version、
    │                        # device_id、created_at、rule_versions、pack_version、since_seq
    ├── db_snapshot.sqlite   # SQLite 一致性快照
    ├── events.jsonl         # 事件逐行 JSON（跨设备合并用）
    ├── artifacts/<xx>/<sha> # 原件
    ├── packs/*.json         # 生效与候选政策包
    └── signature.txt        # manifest 的 sha256（detached 签名占位）

导入五步：校验哈希 → schema 版本（只升不降）→ 事件合并（幂等/冲突/追加）
→ 重放派生（凭证/分录/分摊/余额）→ 不变量 + migration_log。

合并策略是**事件并集 + 重放**：凭证、余额、报表全部重算，不合并凭证；
冲突落在事件层（`sync_conflicts`），人工二选一。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import sqlite3
import uuid
import zipfile
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from events import EventEngine, TemplateError
from invoice_validation import invoice_keys_compatible
from ledger import Ledger, _canonical, _event_hash, ulid

REPO = Path(__file__).resolve().parent
MANIFEST = "manifest.json"
SNAPSHOT = "db_snapshot.sqlite"
EVENTS_FILE = "events.jsonl"
SIGNATURE = "signature.txt"

CONFLICT_PAYLOAD = "PAYLOAD"
CONFLICT_SEQ = "SEQ"
CONFLICT_REPLAY = "REPLAY"
CONFLICT_PACK = "PACK"
CONFLICT_SCHEMA = "SCHEMA"
CONFLICT_EVENT_HASH = "EVENT_HASH"
CONFLICT_CORRECTION_BRANCH = "CORRECTION_BRANCH"
CONFLICT_ECONOMIC_DUPLICATE = "ECONOMIC_DUPLICATE"
CONFLICT_DOCUMENT = "DOCUMENT"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _entry(name: str, size: int, sha: str) -> dict:
    return {"path": name, "sha256": sha, "size": int(size)}


def event_rows(ledger: Ledger, since_seq: int = 0,
               device: Optional[str] = None) -> list:
    """事件逐行导出（跨设备合并的最小完整集）。"""
    sql = ("SELECT event_id, device_id, seq, type, occurred_at, recorded_at, status,"
           " source_artifact_sha256, source_doc_id, payload_json, payload_sha256,"
           " prev_hash, hash, status_revision FROM events")
    args: list = []
    where = []
    if since_seq:
        where.append("(seq > ? OR COALESCE(status_revision,0) > 0)")
        args.append(int(since_seq))
    if device:
        where.append("device_id = ?")
        args.append(device)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY device_id, seq"
    return [dict(r) for r in ledger.db.execute(sql, args)]


def _snapshot_copy(src: Ledger, dest: Path) -> None:
    out = sqlite3.connect(dest)
    try:
        src.db.backup(out)
    finally:
        out.close()


def export_bundle(ledger: Ledger, out_path: Path | str, *, since_seq: int = 0,
                  include_artifacts: bool = True, include_packs: bool = True,
                  note: str = "") -> dict:
    """导出迁移包（全量或增量）。返回 manifest。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = out.parent / f".bundle-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        rows = event_rows(ledger, since_seq)
        (staging / EVENTS_FILE).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows)
            + ("\n" if rows else ""), encoding="utf-8")
        _snapshot_copy(ledger, staging / SNAPSHOT)

        files: list = []
        for name in (EVENTS_FILE, SNAPSHOT):
            path = staging / name
            files.append(_entry(name, path.stat().st_size, sha256_file(path)))
        if include_artifacts:
            for art in ledger.db.execute(
                    "SELECT sha256, path, media_type FROM artifacts").fetchall():
                src = Path(str(art["path"]))
                if not src.is_file():
                    continue
                rel = f"artifacts/{art['sha256'][:2]}/{src.name}"
                dest = staging / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
                files.append(_entry(rel, dest.stat().st_size, sha256_file(dest)))

        pack_ids: list = []
        if include_packs:
            for pack in ledger.db.execute(
                    "SELECT pack_id, version, status FROM policy_packs").fetchall():
                rel = f"packs/{pack['pack_id']}.json"
                body = _pack_json(ledger, pack["pack_id"])
                (staging / rel).parent.mkdir(parents=True, exist_ok=True)
                (staging / rel).write_text(json.dumps(body, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
                files.append(_entry(rel, (staging / rel).stat().st_size,
                                    sha256_file(staging / rel)))
                pack_ids.append({"pack_id": pack["pack_id"], "version": pack["version"],
                                 "status": pack["status"]})
            for cand in ledger.db.execute(
                    "SELECT id, pack_id, state FROM policy_candidates"
                    " WHERE state='PENDING'").fetchall():
                rel = f"packs/{cand['id']}.candidate.json"
                (staging / rel).parent.mkdir(parents=True, exist_ok=True)
                body = {"candidate_id": cand["id"], "pack_id": cand["pack_id"],
                        "state": cand["state"],
                        "pack": json.loads(ledger.db.execute(
                            "SELECT candidate_json FROM policy_candidates WHERE id=?",
                            (cand["id"],)).fetchone()[0] or "{}")}
                (staging / rel).write_text(json.dumps(body, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
                files.append(_entry(rel, (staging / rel).stat().st_size,
                                    sha256_file(staging / rel)))

        rule_versions: dict = {}
        for row in ledger.db.execute(
                "SELECT rule_id, version FROM rules ORDER BY rule_id, version"):
            rule_versions.setdefault(row["rule_id"], []).append(row["version"])

        schema_version = ledger.db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        active_pack = ledger.db.execute(
            "SELECT pack_id, version FROM policy_packs WHERE status='ACTIVE'"
            " ORDER BY pack_id LIMIT 1").fetchone()

        manifest = {
            "bundle_id": "bundle-" + uuid.uuid4().hex[:12],
            "kind": "incremental" if since_seq else "full",
            "created_at": _now(),
            "device_id": ledger.device,
            "schema_version": schema_version["value"] if schema_version else "",
            "since_seq": int(since_seq),
            "event_count": len(rows),
            "event_devices": sorted({r["device_id"] for r in rows}),
            "files": sorted(files, key=lambda f: f["path"]),
            "rule_versions": rule_versions,
            "packs": pack_ids,
            "pack_version": (active_pack["version"] if active_pack else ""),
            "active_pack": (active_pack["pack_id"] if active_pack else ""),
            "note": note,
        }
        manifest_text = json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True)
        (staging / MANIFEST).write_text(manifest_text, encoding="utf-8")
        (staging / SIGNATURE).write_text(
            hashlib.sha256(manifest_text.encode("utf-8")).hexdigest() + "\n",
            encoding="utf-8")

        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    zf.write(path, path.relative_to(staging).as_posix())
        return manifest
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _pack_json(ledger: Ledger, pack_id: str) -> dict:
    row = ledger.db.execute(
        "SELECT * FROM policy_packs WHERE pack_id=?", (pack_id,)).fetchone()
    if row is None:
        return {"pack_id": pack_id}
    out = dict(row)
    out["basis"] = json.loads(out.pop("basis_json") or "[]")
    out["rules"] = json.loads(out.pop("rules_json") or "[]")
    return out


def read_manifest(bundle: Path | str) -> dict:
    with zipfile.ZipFile(bundle) as zf:
        return json.loads(zf.read(MANIFEST).decode("utf-8"))


def bundle_files(bundle: Path | str) -> list:
    with zipfile.ZipFile(bundle) as zf:
        return [n for n in zf.namelist() if not n.endswith("/")]


def verify_bundle(bundle: Path | str) -> list:
    """校验 manifest 与全部文件哈希。返回错误列表（空 = 整包可信）。"""
    bundle = Path(bundle)
    errors: list = []
    if not bundle.is_file():
        return [f"文件不存在：{bundle}"]
    try:
        manifest = read_manifest(bundle)
    except Exception as exc:
        return [f"manifest 不可读：{exc}"]
    with zipfile.ZipFile(bundle) as zf:
        names = set(zf.namelist())
        for entry in manifest.get("files") or []:
            name = entry["path"]
            if name not in names:
                errors.append(f"缺文件：{name}")
                continue
            data = zf.read(name)
            if len(data) != int(entry["size"]):
                errors.append(f"大小不符：{name} {len(data)} != {entry['size']}")
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                errors.append(f"sha256 不符：{name}")
        registered = {e["path"] for e in manifest.get("files") or []}
        for name in names:
            if name in (MANIFEST, SIGNATURE):
                continue
            if name not in registered:
                errors.append(f"manifest 未登记：{name}")
        sig = zf.read(SIGNATURE).decode("utf-8").strip() if SIGNATURE in names else ""
        if sig and sig != hashlib.sha256(
                json.dumps(manifest, ensure_ascii=False, indent=1,
                           sort_keys=True).encode("utf-8")).hexdigest():
            errors.append("signature.txt 与 manifest 不符")
    return errors


# ------------------------------------------------------------------ 事件合并
def merge_events(ledger: Ledger, rows: Iterable[dict], *, replay: bool = True,
                 engine: Optional[EventEngine] = None) -> dict:
    """Safe admission wrapper; implementation lives in sync_admission.py."""
    from sync_admission import merge_events as _merge
    return _merge(ledger, rows, replay=replay, engine=engine)


def _posting_specs_from_payload(
    ledger: Ledger, row: dict, payload: dict, engine: EventEngine,
) -> list[dict]:
    """把事件载荷还原为完整分录规格，保留摘要、税额和来源元数据。"""
    raw_legs = payload.get("legs")
    if raw_legs:
        return [{
            "account_code": str(item["sub"]),
            "side": str(item["side"]).upper(),
            "amount_minor": int(item["minor"]),
            "memo": str(payload.get("memo") or ""),
            "tax_period_key": str(payload.get("tax_period_key") or ""),
            "cf_category": str(payload.get("cf_category") or ""),
            "subject_label": str(item.get("subject_label") or ""),
            "origin_id": str(item.get("origin_id") or ""),
            "invoice_no": str(item.get("invoice_no") or ""),
            "invoice_code": str(item.get("invoice_code") or ""),
            "counterparty": str(item.get("counterparty") or ""),
            "tax_amount_minor": int(item.get("tax_amount_minor") or 0),
            "attachment": str(item.get("attachment") or ""),
            "posting_request_id": str(item.get("posting_request_id") or ""),
        } for item in raw_legs]
    lines = payload.get("lines")
    if lines:
        ordered = sorted(lines, key=lambda item: int(item.get("line_no") or 0))
        return [{
            "account_code": str(item.get("account_code") or item.get("subject_code") or ""),
            "side": str(item.get("side") or "").upper(),
            "amount_minor": int(item.get("amount_minor") or 0),
            "memo": str(item.get("memo") or item.get("description") or ""),
            "tax_period_key": str(item.get("tax_period_key") or ""),
            "cf_category": str(item.get("cf_category") or item.get("cash_flow_category") or ""),
            "subject_label": str(item.get("subject_label") or item.get("subject") or ""),
            "origin_id": str(item.get("origin_id") or item.get("id") or ""),
            "invoice_no": str(item.get("invoice_no") or ""),
            "invoice_code": str(item.get("invoice_code") or ""),
            "counterparty": str(item.get("counterparty") or ""),
            "tax_amount_minor": int(item.get("tax_amount_minor") or 0),
            "attachment": str(item.get("attachment") or ""),
            "posting_request_id": str(item.get("posting_request_id") or ""),
        } for item in ordered]
    if payload.get("opening") is not None:
        specs = []
        for index, item in enumerate(payload.get("opening") or [], start=1):
            code = str(item.get("account_code") or "")
            if not code:
                continue
            debit = int(item.get("debit_minor") or 0)
            credit = int(item.get("credit_minor") or 0)
            memo = f"期初余额-{item.get('subject') or code}"
            if debit:
                specs.append({
                    "account_code": code, "side": "D", "amount_minor": debit,
                    "memo": memo, "tax_period_key": "", "cf_category": "",
                    "subject_label": str(item.get("subject") or ""),
                    "origin_id": "", "invoice_no": "", "invoice_code": "",
                    "counterparty": "", "tax_amount_minor": 0,
                    "attachment": "", "posting_request_id": "",
                })
            if credit:
                specs.append({
                    "account_code": code, "side": "C", "amount_minor": credit,
                    "memo": memo, "tax_period_key": "", "cf_category": "",
                    "subject_label": str(item.get("subject") or ""),
                    "origin_id": "", "invoice_no": "", "invoice_code": "",
                    "counterparty": "", "tax_amount_minor": 0,
                    "attachment": "", "posting_request_id": "",
                })
        return specs
    if payload.get("template"):
        occurred = str(row.get("occurred_at") or "")[:10]
        rendered = engine.render(
            payload["template"], payload.get("params") or {},
            occurred_at=occurred or None,
        )
        memo = str(
            payload.get("memo")
            or (payload.get("params") or {}).get("note")
            or ""
        )
        return [{
            "account_code": leg.account,
            "side": leg.side,
            "amount_minor": leg.minor,
            "memo": memo,
            "tax_period_key": "",
            "cf_category": "",
            "subject_label": "",
            "origin_id": "",
            "invoice_no": "",
            "invoice_code": "",
            "counterparty": "",
            "tax_amount_minor": 0,
            "attachment": "",
            "posting_request_id": "",
        } for leg in rendered.legs]
    raise TemplateError(f"事件 {row.get('event_id')} 载荷缺 legs/lines/template")


def _legs_from_payload(ledger: Ledger, row: dict, payload: dict,
                       engine: EventEngine) -> list:
    """兼容旧调用：仅返回科目/方向/金额三元组。"""
    return [
        (
            item["account_code"], item["side"], item["amount_minor"],
        )
        for item in _posting_specs_from_payload(ledger, row, payload, engine)
    ]


def replay_event(ledger: Ledger, row: dict,
                 engine: Optional[EventEngine] = None,
                 *, commit: bool = True) -> dict:
    """从事件载荷重放派生物：凭证 + 分录 + 分摊（凭证/余额/报表都是派生的）。"""
    ledger._require_commit_owner("重放事件", commit)
    if commit:
        with ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            return replay_event(ledger, row, engine, commit=False)
    original = ledger.event(row["event_id"])
    if not original or original["hash"] != row.get("hash") or _valid_event_row(row):
        raise TemplateError("重放事件与账本不一致")
    if ledger.db.execute("SELECT 1 FROM postings WHERE event_id=?", (row["event_id"],)).fetchone():
        raise TemplateError("事件已有派生凭证，禁止重复重放")
    eng = engine or EventEngine(ledger)
    payload = json.loads(row.get("payload_json") or "{}")
    occurred = str(row.get("occurred_at") or "")[:10]
    specs = _posting_specs_from_payload(ledger, row, payload, eng)
    debit = sum(item["amount_minor"] for item in specs if item["side"] == "D")
    credit = sum(item["amount_minor"] for item in specs if item["side"] == "C")
    if specs and debit != credit:
        raise TemplateError(f"事件 {row.get('event_id')} 借贷不平：借 {debit} 贷 {credit}")
    status = "DRAFT" if (row.get("status") or "POSTED") == "DRAFT" else "POSTED"
    period_row = ledger.db.execute(
        "SELECT status FROM periods WHERE period=?", (occurred[:7],)
    ).fetchone()
    if period_row and str(period_row["status"] or "").upper() not in {"OPEN"}:
        raise TemplateError(
            f"期间 {occurred[:7]} 已归档，不能重放同步事件"
        )
    if not specs:
        return {"event_id": row["event_id"], "voucher_no": None, "legs": 0,
                "status": status, "opening": True}
    code = payload.get("template") or row.get("type") or "MANUAL"
    preferred_voucher = str(
        payload.get("v1_voucher_no") or payload.get("v1_original_voucher_no") or ""
    ).strip()
    if row.get("type") == "OPENING_BALANCE":
        preferred_voucher = f"OPENING-{occurred[:7]}"
        if ledger.db.execute("SELECT 1 FROM vouchers WHERE source='OPENING_BALANCE'").fetchone():
            raise TemplateError("已存在正式期初，请先核对来源")
    voucher_conflict = bool(preferred_voucher) and bool(
        ledger.db.execute(
            "SELECT 1 FROM vouchers WHERE voucher_no=?", (preferred_voucher,)
        ).fetchone()
    )
    voucher_no = (
        eng._next_voucher_no(occurred[:7])
        if not preferred_voucher or voucher_conflict
        else preferred_voucher
    )
    with (ledger.db if commit else nullcontext()):
        ledger.add_voucher(
            voucher_no, occurred, source=str(code), status=status, commit=False
        )
        for line_no, spec in enumerate(specs, start=1):
            posting_id = ledger.add_posting(
                voucher_no,
                line_no,
                spec["account_code"],
                spec["side"],
                spec["amount_minor"],
                row["event_id"],
                memo=spec.get("memo") or None,
                tax_period_key=spec.get("tax_period_key") or None,
                cf_category=spec.get("cf_category") or None,
                subject_label=spec.get("subject_label") or None,
                origin_id=spec.get("origin_id") or None,
                commit=False,
            )
            ledger.add_allocation(
                row["event_id"], "POSTING", posting_id,
                spec["amount_minor"],
                rule_id=str(code), commit=False,
            )
        if status == "POSTED":
            ledger.post_event(row["event_id"], voucher_no, commit=False)
    return {"event_id": row["event_id"], "voucher_no": voucher_no,
            "legs": len(specs), "status": status}


def _conflict(ledger: Ledger, kind: str, event_id: Optional[str], device: Optional[str],
              local: dict, remote: dict) -> str:
    local_json = json.dumps(local, ensure_ascii=False, sort_keys=True)
    remote_json = json.dumps(remote, ensure_ascii=False, sort_keys=True)
    existing = ledger.db.execute(
        "SELECT conflict_id FROM sync_conflicts WHERE "
        "kind=? AND COALESCE(event_id,'')=? AND COALESCE(device_id,'')=? "
        "AND local_json=? AND remote_json=? LIMIT 1",
        (kind, str(event_id or ""), str(device or ""), local_json, remote_json),
    ).fetchone()
    if existing:
        return str(existing["conflict_id"])
    conflict_id = "SC-" + uuid.uuid4().hex[:12]
    ledger.db.execute(
        """INSERT INTO sync_conflicts(conflict_id, kind, event_id, device_id,
               local_json, remote_json, state, created_at)
           VALUES(?,?,?,?,?,?, 'OPEN', ?)""",
        (conflict_id, kind, event_id, device, local_json, remote_json, _now()))
    return conflict_id


def _valid_event_row(row: dict) -> list[str]:
    """Validate a transferred event before accepting it as a new local fact."""
    errors = []
    if not all(str(row.get(k) or "").strip() for k in ("event_id","device_id","type","recorded_at")):
        errors.append("事件身份不完整")
    if type(row.get("seq")) is not int or row["seq"] < 1:
        errors.append("来源序号必须为正整数")
    if row.get("status") not in {"DRAFT", "POSTED"}:
        errors.append("事件状态非法")
    try:
        dt.date.fromisoformat(str(row.get("occurred_at") or "")[:10])
    except ValueError:
        errors.append("业务日期非法")
    try:
        payload = json.loads(str(row.get("payload_json") or ""))
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        payload_text = _canonical(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return ["payload_json 不是合法 JSON 对象"]
    expected_payload_sha = hashlib.sha256(
        payload_text.encode("utf-8")
    ).hexdigest()
    if expected_payload_sha != str(row.get("payload_sha256") or ""):
        errors.append("payload_sha256 不符")
    try:
        expected_hash = _event_hash(
            str(row.get("device_id") or ""),
            int(row.get("seq") or 0),
            str(row.get("type") or ""),
            str(row.get("occurred_at") or ""),
            expected_payload_sha,
            str(row.get("prev_hash") or ""),
            str(row.get("recorded_at") or ""),
        )
    except (TypeError, ValueError):
        errors.append("事件链路字段不完整")
    else:
        if expected_hash != str(row.get("hash") or ""):
            errors.append("事件 hash 不符")
    return errors


def _append_remote_event(
    ledger: Ledger, remote: dict, *, event_id: str = "", commit: bool = True,
) -> str:
    """Re-home a remote event on a collision-free local device chain."""
    payload_text = str(remote.get("payload_json") or "{}")
    payload = json.loads(payload_text)
    status = str(remote.get("status") or "POSTED").upper()
    rehome = "resolved-{}-{}".format(
        ledger.device,
        uuid.uuid4().hex[:8],
    )
    target_id = event_id or ulid()
    inserted, created = ledger.append_event_idempotent(
        target_id,
        str(remote.get("type") or "ADJUSTMENT"),
        str(remote.get("occurred_at") or dt.date.today().isoformat()),
        payload,
        device=rehome,
        status=status,
        source_artifact_sha256=remote.get("source_artifact_sha256"),
        source_doc_id=remote.get("source_doc_id"),
        occurred=remote.get("recorded_at") or _now(),
        commit=commit,
    )
    if not created:
        return inserted
    fresh = ledger.event(inserted)
    replay_event(ledger, fresh, commit=commit)
    return inserted


def _replay_summary(ledger: Ledger, event_id: str) -> dict:
    row = ledger.db.execute(
        "SELECT voucher_no FROM postings WHERE event_id=? LIMIT 1",
        (event_id,),
    ).fetchone()
    return {
        "event_id": event_id,
        "voucher_no": row["voucher_no"] if row else "",
        "replayed": bool(row),
    }


def _append_reversal_for_event(
    ledger: Ledger, event_id: str, *, commit: bool = True,
) -> str:
    """Append an opposite event for a posted local event; never edit history."""
    for existing in ledger.db.execute(
        """SELECT e.event_id, e.payload_json
             FROM events e JOIN postings p ON p.event_id=e.event_id
             JOIN vouchers v ON v.voucher_no=p.voucher_no
            WHERE e.type='ADJUSTMENT' AND UPPER(e.status)='POSTED'
              AND UPPER(v.status)='POSTED'
            GROUP BY e.event_id"""
    ):
        try:
            payload = json.loads(existing["payload_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if (
            str(payload.get("reverses_event_id") or "") == str(event_id)
        ):
            raise ValueError("原事件已经冲销，请重新核对有效版本")
    rows = [dict(r) for r in ledger.db.execute(
        """SELECT p.account_code, p.side, p.amount_minor, p.memo,
                  v.voucher_date, v.period
             FROM postings p JOIN vouchers v ON v.voucher_no=p.voucher_no
            WHERE p.event_id=? AND v.status='POSTED'
            ORDER BY p.voucher_no, p.line_no""",
        (event_id,),
    )]
    if not rows:
        return ""
    lines = []
    for index, row in enumerate(rows, start=1):
        lines.append({
            "line_no": index,
            "account_code": row["account_code"],
            "side": "C" if row["side"] == "D" else "D",
            "amount_minor": int(row["amount_minor"]),
            "memo": row.get("memo") or "冲突裁决冲销",
        })
    total = sum(item["amount_minor"] for item in lines)
    date = rows[0]["voucher_date"]
    with (ledger.db if commit else nullcontext()):
        reversal_id = ledger.append_event(
            "ADJUSTMENT",
            date,
            {
                "alloc_total_minor": total,
                "lines": lines,
                "reverses_event_id": event_id,
                "memo": "同步冲突裁决：冲销原本地事件",
            },
            status="POSTED",
            commit=False,
        )
        replay_event(ledger, ledger.event(reversal_id), commit=False)
    return reversal_id


def conflicts(ledger: Ledger, state: Optional[str] = "OPEN") -> list:
    sql = "SELECT * FROM sync_conflicts"
    args: tuple = ()
    if state:
        sql += " WHERE state=?"
        args = (state,)
    sql += " ORDER BY created_at, conflict_id"
    rows = [dict(r) for r in ledger.db.execute(sql, args)]
    for r in rows:
        r["local"] = json.loads(r.pop("local_json") or "{}")
        r["remote"] = json.loads(r.pop("remote_json") or "{}")
    return rows


def resolve_conflict(ledger: Ledger, conflict_id: str, choice: str = "LOCAL",
                     by: str = "", *, engine: Optional[EventEngine] = None) -> dict:
    """人工二选一：LOCAL 保留本地、REMOTE 采用远端并重放、IGNORE 忽略。"""
    if choice not in ("LOCAL", "REMOTE", "IGNORE"):
        raise ValueError(f"选择非法：{choice}")
    if ledger.db.in_transaction:
        raise ValueError("调用方已开启事务，不能嵌套裁决同步冲突")
    started = False
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        started = True
        row = ledger.db.execute(
            "SELECT * FROM sync_conflicts WHERE conflict_id=?",
            (conflict_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"冲突不存在：{conflict_id}")
        if row["state"] != "OPEN":
            raise ValueError(f"冲突已处理：{row['state']}")
        local = json.loads(row["local_json"] or "{}")
        remote = json.loads(row["remote_json"] or "{}")
        event_id = row["event_id"]
        replayed = None

        def release_claims(*target_ids: str) -> None:
            for target_id in target_ids:
                if not target_id:
                    continue
                ledger.db.execute(
                    """UPDATE sync_economic_claims
                          SET active=0, released_reason=?, updated_at=?
                        WHERE event_id=? AND active=1""",
                    (f"conflict:{conflict_id}", _now(), target_id),
                )

        def append_and_claim(
            remote_row: dict, *, preferred_id: str = "",
        ) -> str:
            from sync_admission import _claim_event, _economic_conflict
            payload = json.loads(remote_row["payload_json"])
            if _economic_conflict(ledger, remote_row, payload):
                raise ValueError("远端票据与其他已入账业务冲突")
            dev = remote_row["device_id"]
            if (not ledger.event(remote_row["event_id"])
                    and ledger._next_seq(dev) == remote_row["seq"]
                    and ledger._last_hash(dev) == remote_row["prev_hash"]):
                columns = ("event_id","device_id","seq","type","occurred_at","recorded_at",
                           "status","source_artifact_sha256","source_doc_id","payload_json",
                           "payload_sha256","prev_hash","hash","status_revision")
                ledger.db.execute(
                    f"INSERT INTO events({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                    tuple(remote_row.get(k, 0 if k=="status_revision" else None) for k in columns))
                replay_event(ledger, remote_row, commit=False)
                _claim_event(ledger, remote_row, payload)
                return remote_row["event_id"]
            fresh_id = _append_remote_event(
                ledger, remote_row,
                event_id=preferred_id, commit=False,
            )
            fresh = ledger.event(fresh_id)
            try:
                payload = json.loads(fresh.get("payload_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
            _claim_event(ledger, fresh, payload)
            return fresh_id

        if choice == "REMOTE" and row["kind"] == CONFLICT_PAYLOAD and event_id:
            # Existing events are immutable. Preserve the local fact, append its
            # reversal when posted, then import the chosen remote fact as a new
            # event on a collision-free chain.
            integrity = _valid_event_row(remote)
            if integrity:
                raise ValueError("远端事件完整性校验失败：" + "；".join(integrity))
            local_id = str(local.get("event_id") or event_id)
            if ledger.event(local_id):
                _append_reversal_for_event(ledger, local_id, commit=False)
                release_claims(local_id)
            deterministic_id = "repl-" + hashlib.sha256(
                f"{conflict_id}|{remote.get('payload_sha256') or ''}".encode("utf-8")
            ).hexdigest()[:20]
            fresh_id = append_and_claim(
                remote, preferred_id=deterministic_id
            )
            replayed = _replay_summary(ledger, fresh_id)
        elif choice == "REMOTE" and row["kind"] == CONFLICT_SEQ and event_id:
            integrity = _valid_event_row(remote)
            if integrity:
                raise ValueError("远端事件完整性校验失败：" + "；".join(integrity))
            preferred = event_id if not ledger.event(event_id) else (
                "seq-" + hashlib.sha256(
                    f"{conflict_id}|{remote.get('payload_sha256') or ''}".encode("utf-8")
                ).hexdigest()[:20]
            )
            fresh_id = append_and_claim(remote, preferred_id=preferred)
            replayed = _replay_summary(ledger, fresh_id)
        elif choice == "REMOTE" and row["kind"] == CONFLICT_ECONOMIC_DUPLICATE:
            integrity = _valid_event_row(remote)
            if integrity:
                raise ValueError("远端事件完整性校验失败：" + "；".join(integrity))
            local_id = str(local.get("event_id") or "")
            if local_id and ledger.event(local_id):
                _append_reversal_for_event(ledger, local_id, commit=False)
                release_claims(local_id)
            deterministic_id = "repl-" + hashlib.sha256(
                f"{conflict_id}|{remote.get('payload_sha256') or ''}".encode("utf-8")
            ).hexdigest()[:20]
            fresh_id = append_and_claim(
                remote, preferred_id=deterministic_id
            )
            replayed = _replay_summary(ledger, fresh_id)
        elif choice == "REMOTE" and row["kind"] == CONFLICT_CORRECTION_BRANCH:
            local_members = local.get("members") or []
            remote_members = remote.get("members") or []
            if not local_members or not remote_members or not isinstance(remote_members, list):
                raise ValueError("更正分支冲突缺少完整的远端成员")
            from sync_admission import _make_units, _target_state
            units = _make_units(remote_members)
            if len(units) != 1 or units[0]["invalid"]:
                raise ValueError("更正分支不完整")
            remote_payload = json.loads(remote_members[0]["payload_json"])
            state = _target_state(ledger, remote_payload["adjusted_voucher_no"],
                                  target_id=remote_payload.get("runtime_v1_target_event_id", ""))
            if state["revision"] != remote_payload["runtime_v1_revision"]:
                raise ValueError("本地已产生更新版本，不能裁决旧分支")
            for member in remote_members:
                integrity = _valid_event_row(member)
                if integrity:
                    raise ValueError(
                        "远端更正成员完整性校验失败：" + "；".join(integrity)
                    )
            for member in local_members:
                local_id = str(member.get("event_id") or "")
                if local_id and ledger.event(local_id):
                    _append_reversal_for_event(
                        ledger, local_id, commit=False
                    )
                    release_claims(local_id)
            fresh_id = ""
            for member in remote_members:
                fresh_id = append_and_claim(member)
            replayed = _replay_summary(ledger, fresh_id)
        elif choice == "REMOTE":
            raise ValueError(
                f"冲突类型 {row['kind']} 不支持直接采用远端；"
                "请修复原因后重新导入或保留本地"
            )
        if choice == "REMOTE":
            ledger.db.execute(
                """INSERT OR IGNORE INTO sync_resolution_actions(
                       action_key, conflict_id, choice, reversal_event_id,
                       replacement_event_id, detail_json, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    conflict_id, conflict_id, choice, "",
                    str((replayed or {}).get("event_id") or ""),
                    json.dumps(
                        {"replayed": replayed, "by": by},
                        ensure_ascii=False, sort_keys=True,
                    ),
                    _now(),
                ),
            )
        ledger.db.execute(
            """UPDATE sync_conflicts SET state=?, resolution=?, resolved_by=?, resolved_at=?
               WHERE conflict_id=? AND state='OPEN'""",
            ("RESOLVED" if choice != "IGNORE" else "IGNORED", choice, by, _now(), conflict_id))
        if ledger.db.execute("SELECT changes()").fetchone()[0] != 1:
            raise ValueError("冲突状态已变化，裁决未提交")
        ledger.rebuild_balances(commit=False)
        if ledger.invariants():
            raise ValueError("裁决后的账本检查未通过，已回退")
        ledger.db.commit()
    except Exception:
        if started and ledger.db.in_transaction:
            ledger.db.rollback()
        raise
    return {"conflict_id": conflict_id, "choice": choice, "by": by, "replayed": replayed}


def merge_bundle_documents(ledger: Ledger, snapshot: Path | str) -> dict:
    """跨设备合并单据：同版幂等、高版本更新、并行差异进入冲突队列。"""
    ledger._require_commit_owner("同步单据", True)
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        return _merge_documents_locked(ledger, snapshot)


def _merge_documents_locked(ledger, snapshot):
    from invoice_validation import (
        invoice_identity_key,
        invoice_keys_compatible,
    )
    src = sqlite3.connect(str(snapshot))
    src.row_factory = sqlite3.Row
    out = {
        "artifacts": 0, "documents": 0, "updated": 0,
        "deleted": 0, "skipped": 0, "conflicts": 0,
    }
    try:
        have_art = {r[0] for r in ledger.db.execute("SELECT sha256 FROM artifacts")}
        for row in src.execute("SELECT * FROM artifacts"):
            if row["sha256"] in have_art:
                out["skipped"] += 1
                continue
            ledger.db.execute(
                """INSERT OR REPLACE INTO artifacts(sha256, path, size_bytes,
                       media_type, source_system, received_at, signature_status)
                   VALUES(?,?,?,?,?,?,?)""", tuple(row))
            have_art.add(row["sha256"])
            out["artifacts"] += 1
        def facts_of(raw: str) -> dict:
            try:
                value = json.loads(raw or "{}")
                return value if isinstance(value, dict) else {}
            except (TypeError, json.JSONDecodeError):
                return {}

        def comparable(facts: dict) -> dict:
            return {
                key: value for key, value in facts.items()
                if key != "origin_index"
            }

        def version_of(facts: dict) -> Optional[int]:
            value = facts.get("version")
            if isinstance(value, bool):
                return None
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        existing_docs = {
            str(row["doc_id"]): dict(row)
            for row in ledger.db.execute("SELECT * FROM documents")
        }
        by_key = {
            (str(row["doc_type"]), str(row["doc_key"])): row
            for row in existing_docs.values()
        }
        for row in src.execute("SELECT * FROM documents"):
            incoming = dict(row)
            facts = facts_of(str(incoming.get("facts_json") or "{}"))
            local = existing_docs.get(str(incoming["doc_id"])) or by_key.get(
                (str(incoming["doc_type"]), str(incoming["doc_key"]))
            )
            if incoming["doc_type"] == "INVOICE":
                remote_key = invoice_identity_key(facts)
                duplicate = None
                for candidate in existing_docs.values():
                    if candidate["doc_type"] != "INVOICE":
                        continue
                    local_facts = facts_of(str(candidate.get("facts_json") or "{}"))
                    local_key = invoice_identity_key(local_facts)
                    if not invoice_keys_compatible(remote_key, local_key):
                        continue
                    if (
                        str(candidate["doc_id"]) != str(incoming["doc_id"])
                        and str(candidate["doc_key"]) != str(incoming["doc_key"])
                    ):
                        duplicate = candidate
                        break
                if duplicate is not None:
                    _conflict(
                        ledger, CONFLICT_DOCUMENT,
                        str(incoming.get("doc_id") or ""),
                        str(incoming.get("source_system") or ""),
                        {
                            "doc_id": duplicate.get("doc_id"),
                            "doc_key": duplicate.get("doc_key"),
                            "facts": facts_of(str(duplicate.get("facts_json") or "{}")),
                        },
                        {"doc_id": incoming.get("doc_id"),
                         "doc_key": incoming.get("doc_key"),
                         "facts": facts},
                    )
                    out["conflicts"] += 1
                    out["skipped"] += 1
                    continue
            if local is None:
                ledger.db.execute(
                    """INSERT INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                           issuer, receiver, business_date, parser_version, facts_json)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        incoming["doc_id"], incoming["artifact_sha256"],
                        incoming["doc_type"], incoming["doc_key"],
                        incoming["issuer"], incoming["receiver"],
                        incoming["business_date"], incoming["parser_version"],
                        incoming["facts_json"],
                    ),
                )
                existing_docs[str(incoming["doc_id"])] = incoming
                by_key[(str(incoming["doc_type"]), str(incoming["doc_key"]))] = incoming
                out["documents"] += 1
                continue
            local_facts = facts_of(str(local.get("facts_json") or "{}"))
            if comparable(local_facts) == comparable(facts):
                out["skipped"] += 1
                continue
            local_version = version_of(local_facts)
            remote_version = version_of(facts)
            incoming_deleted = bool(facts.get("deleted"))
            local_deleted = bool(local_facts.get("deleted"))
            if (
                local_version is not None
                and remote_version is not None
                and remote_version > local_version
            ):
                if incoming_deleted:
                    ledger.db.execute(
                        "DELETE FROM documents WHERE doc_id=?",
                        (str(local["doc_id"]),),
                    )
                    existing_docs.pop(str(local["doc_id"]), None)
                    by_key.pop(
                        (str(local["doc_type"]), str(local["doc_key"])), None
                    )
                    out["deleted"] += 1
                elif local_deleted:
                    ledger.db.execute(
                        """UPDATE documents
                              SET artifact_sha256=?, doc_key=?, issuer=?,
                                  receiver=?, business_date=?, parser_version=?,
                                  facts_json=?
                            WHERE doc_id=?""",
                        (
                            incoming["artifact_sha256"], incoming["doc_key"],
                            incoming["issuer"], incoming["receiver"],
                            incoming["business_date"], incoming["parser_version"],
                            incoming["facts_json"], local["doc_id"],
                        ),
                    )
                    out["updated"] += 1
                else:
                    ledger.db.execute(
                        """UPDATE documents
                              SET artifact_sha256=?, doc_key=?, issuer=?,
                                  receiver=?, business_date=?, parser_version=?,
                                  facts_json=?
                            WHERE doc_id=?""",
                        (
                            incoming["artifact_sha256"], incoming["doc_key"],
                            incoming["issuer"], incoming["receiver"],
                            incoming["business_date"], incoming["parser_version"],
                            incoming["facts_json"], local["doc_id"],
                        ),
                    )
                    out["updated"] += 1
            else:
                _conflict(
                    ledger, CONFLICT_DOCUMENT,
                    str(incoming.get("doc_id") or ""),
                    str(incoming.get("source_system") or ""),
                    {
                        "doc_id": local.get("doc_id"),
                        "doc_key": local.get("doc_key"),
                        "facts": local_facts,
                    },
                    {
                        "doc_id": incoming.get("doc_id"),
                        "doc_key": incoming.get("doc_key"),
                        "facts": facts,
                    },
                )
                out["conflicts"] += 1
                out["skipped"] += 1
    finally:
        src.close()
    return out


# 公共别名：外部按 `sync_pack.merge_documents(...)` 调用
merge_documents = merge_bundle_documents


# ------------------------------------------------------------------ 导入
def import_bundle(ledger: Ledger, bundle: Path | str, *, replay: bool = True,
                  verify: bool = True, note: str = "",
                  merge_documents: bool = False) -> dict:
    """导入迁移包：校验 → schema → 事件合并 → 重放 → 不变量 + migration_log。"""
    ledger._require_commit_owner("导入迁移包", True)
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        return _import_locked(ledger, bundle, replay, verify, note, merge_documents)


def _import_locked(ledger, bundle, replay, verify, note, merge_documents):
    from sync_admission import _merge_locked
    bundle = Path(bundle)
    manifest = read_manifest(bundle)
    errors = verify_bundle(bundle) if verify else []
    if errors:
        raise ValueError("迁移包校验失败：" + "；".join(errors[:5]))

    local_version = ledger.db.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    local_version = local_version["value"] if local_version else ""
    remote_version = str(manifest.get("schema_version") or "")
    schema_note = ""
    if remote_version and local_version and _version_key(remote_version) < _version_key(local_version):
        schema_note = f"包 schema {remote_version} 低于本地 {local_version}（只升不降）"
        _conflict(ledger, CONFLICT_SCHEMA, None, manifest.get("device_id"),
                  {"schema_version": local_version}, {"schema_version": remote_version})

    with zipfile.ZipFile(bundle) as zf:
        text = zf.read(EVENTS_FILE).decode("utf-8")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    merged = _merge_locked(ledger, rows, replay=replay)

    # 政策包：同 pack_id 同 sha → 幂等；不同 → 冲突队列（人工选一个生效）
    packs_imported = 0
    with zipfile.ZipFile(bundle) as zf:
        for name in zf.namelist():
            if not name.startswith("packs/") or not name.endswith(".json"):
                continue
            body = json.loads(zf.read(name).decode("utf-8"))
            if body.get("candidate_id"):
                continue
            pack_id = str(body.get("pack_id") or "")
            existing = ledger.db.execute(
                "SELECT sha256 FROM policy_packs WHERE pack_id=?", (pack_id,)).fetchone()
            sha = body.get("sha256") or ""
            if existing is None:
                ledger.db.execute(
                    """INSERT OR REPLACE INTO policy_packs(pack_id, version, sha256,
                           issued_at, applied_at, applied_by, notes, signature,
                           basis_json, rules_json, effective_from, effective_to,
                           status, source)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'IMPORTED',?)""",
                    (pack_id, body.get("version", ""), sha, body.get("issued_at"),
                     body.get("applied_at"), body.get("applied_by"), body.get("notes"),
                     body.get("signature"),
                     json.dumps(body.get("basis") or [], ensure_ascii=False, sort_keys=True),
                     json.dumps(body.get("rules") or [], ensure_ascii=False, sort_keys=True),
                     body.get("effective_from"), body.get("effective_to"),
                     body.get("source") or "bundle"))
                packs_imported += 1
            elif sha and existing["sha256"] != sha:
                _conflict(ledger, CONFLICT_PACK, pack_id, manifest.get("device_id"),
                          {"sha256": existing["sha256"]}, {"sha256": sha})
                merged["conflicts"] += 1
    documents = {"artifacts": 0, "documents": 0, "skipped": 0}
    if merge_documents and not (merged["errors"] or merged["conflicts"]):
        with zipfile.ZipFile(bundle) as zf:
            snap = bundle.parent / f".snapshot-{uuid.uuid4().hex[:8]}.sqlite"
            snap.write_bytes(zf.read(SNAPSHOT))
        try:
            documents = _merge_documents_locked(ledger, snap)
            merged["conflicts"] += documents["conflicts"]
        finally:
            snap.unlink(missing_ok=True)

    balances = ledger.rebuild_balances(commit=False)
    violations = ledger.invariants()
    if violations:
        raise ValueError("导入后账本不一致，已回退：" + "；".join(violations[:3]))
    _log_migration(ledger, local_version, remote_version or local_version,
                   result=json.dumps({"bundle_id": manifest.get("bundle_id"),
                                      "migration_kind": "sync_bundle_import",
                                      "kind": manifest.get("kind"),
                                      "added": merged["added"],
                                      "skipped": merged["skipped"],
                                      "conflicts": merged["conflicts"],
                                      "packs": packs_imported,
                                      "violations": violations,
                                      "note": note or manifest.get("note", "")},
                                     ensure_ascii=False, sort_keys=True))
    out = {"bundle_id": manifest.get("bundle_id"), "kind": manifest.get("kind"),
           "schema_note": schema_note, "merged": merged,
           "packs_imported": packs_imported, "documents": documents,
           "balances": balances,
           "violations": violations, "conflicts_open": len(conflicts(ledger))}
    return out


def _version_key(value: str) -> tuple:
    parts = []
    for chunk in str(value).split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _log_migration(ledger: Ledger, from_version: str, to_version: str,
                   result: str) -> str:
    log_id = "mig-" + uuid.uuid4().hex[:12]
    ledger.db.execute(
        """INSERT INTO migration_log(id, from_version, to_version, run_at, result,
               backup_path) VALUES(?,?,?,?,?,?)""",
        (log_id, from_version, to_version, _now(), result, None))
    return log_id


def migration_log(ledger: Ledger, limit: int = 20) -> list:
    return [dict(r) for r in ledger.db.execute(
        "SELECT * FROM migration_log ORDER BY rowid DESC LIMIT ?", (int(limit),))]


# ------------------------------------------------------------------ 同步协议
def sync_payload(ledger: Ledger, device_id: Optional[str] = None,
                 since_seq: int = 0) -> dict:
    """客户端待上送的载荷（规范 §4 的 POST /sync 请求体）。"""
    rows = event_rows(ledger, since_seq, device=device_id)
    ack = ledger.db.execute(
        "SELECT COALESCE(MAX(seq),0) s FROM events WHERE device_id=?",
        (device_id or ledger.device,)).fetchone()["s"]
    applied = [r["pack_id"] for r in ledger.db.execute(
        "SELECT pack_id FROM policy_packs WHERE status='ACTIVE' ORDER BY pack_id")]
    return {"device_id": device_id or ledger.device, "since_seq": int(since_seq),
            "ack_seq": int(ack), "events": rows, "pack_applied": applied}


def apply_sync(ledger: Ledger, payload: dict, *, device: Optional[str] = None,
               replay: bool = True) -> dict:
    """中枢侧：只追加存储，不改历史。返回 ack 与冲突数。"""
    rows = payload.get("events") or []
    merged = merge_events(ledger, rows, replay=replay)
    ledger.rebuild_balances()
    applied = []
    for pack_id in payload.get("pack_applied") or []:
        applied.append(pack_id)
    sender = str(payload.get("device_id") or device or "")
    requested_ack = int(payload.get("ack_seq") or 0)
    since_seq = int(payload.get("since_seq") or 0)
    sent_by_seq = {
        int(row.get("seq") or 0): row
        for row in rows
        if str(row.get("device_id") or "") == sender
    }
    accepted_ack = 0
    for saved in ledger.db.execute(
        """SELECT e.seq,e.status,EXISTS(SELECT 1 FROM postings p
              JOIN vouchers v ON p.voucher_no=v.voucher_no
              WHERE p.event_id=e.event_id AND v.status='POSTED') AS posted
           FROM events e WHERE e.device_id=? AND e.seq<=? ORDER BY e.seq""", (sender, since_seq)
    ):
        if saved["seq"] != accepted_ack + 1 or (saved["status"] == "POSTED" and not saved["posted"]):
            break
        accepted_ack = saved["seq"]
    for seq in range(accepted_ack + 1, requested_ack + 1):
        incoming = sent_by_seq.get(seq)
        if incoming is None:
            break
        local = ledger.db.execute(
            "SELECT event_id, payload_sha256, status, status_revision FROM events "
            "WHERE device_id=? AND seq=?",
            (sender, seq),
        ).fetchone()
        if (
            local is None
            or str(local["event_id"]) != str(incoming.get("event_id") or "")
            or str(local["payload_sha256"])
            != str(incoming.get("payload_sha256") or "")
        ):
            break
        incoming_status = str(incoming.get("status") or "POSTED").upper()
        local_status = str(local["status"] or "").upper()
        if incoming_status == "POSTED":
            if local_status != "POSTED":
                break
            derived = ledger.db.execute(
                "SELECT COUNT(*) FROM postings WHERE event_id=?",
                (str(local["event_id"]),),
            ).fetchone()[0]
            try:
                payload = json.loads(str(incoming.get("payload_json") or "{}"))
            except (TypeError, json.JSONDecodeError):
                payload = {}
            if derived < 2:
                break
        accepted_ack = seq
    return {"ack_seq": accepted_ack,
            "requested_ack_seq": requested_ack,
            "added": merged["added"], "skipped": merged["skipped"],
            "conflicts": merged["conflicts"], "errors": merged["errors"],
            "pack_applied": applied,
            "violations": ledger.invariants()}


def main(argv: Optional[list] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="迁移包与同步 CLI")
    ap.add_argument("ledger_db", type=Path)
    ap.add_argument("--export", type=Path, help="导出 bundle.zip")
    ap.add_argument("--since-seq", type=int, default=0, help="增量包起点")
    ap.add_argument("--note", default="", help="备注")
    ap.add_argument("--verify", type=Path, help="校验 bundle")
    ap.add_argument("--import", dest="do_import", type=Path, help="导入 bundle")
    ap.add_argument("--no-replay", action="store_true", help="只并事件不重放")
    ap.add_argument("--merge-documents", action="store_true",
                    help="同时按自然键合并单据（artifacts / documents）")
    ap.add_argument("--sync", action="store_true", help="打印同步载荷")
    ap.add_argument("--device", help="设备 id")
    ap.add_argument("--apply-sync", type=Path, help="应用同步载荷 JSON")
    ap.add_argument("--conflicts", action="store_true", help="列出冲突")
    ap.add_argument("--resolve", metavar="CONFLICT_ID", help="处理冲突")
    ap.add_argument("--choice", default="LOCAL", choices=("LOCAL", "REMOTE", "IGNORE"))
    ap.add_argument("--by", default="当前用户")
    args = ap.parse_args(argv)

    led = Ledger(args.ledger_db, device=args.device or None)
    try:
        if args.export:
            manifest = export_bundle(led, args.export, since_seq=args.since_seq,
                                     note=args.note)
            print(json.dumps({"bundle": str(args.export),
                              "bundle_id": manifest["bundle_id"],
                              "kind": manifest["kind"],
                              "events": manifest["event_count"],
                              "files": len(manifest["files"])}, ensure_ascii=False))
        elif args.verify:
            errors = verify_bundle(args.verify)
            print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False))
        elif args.do_import:
            print(json.dumps(import_bundle(led, args.do_import,
                                           replay=not args.no_replay, note=args.note,
                                           merge_documents=args.merge_documents),
                             ensure_ascii=False, indent=1, default=str))
        elif args.sync:
            print(json.dumps(sync_payload(led, device_id=args.device,
                                          since_seq=args.since_seq),
                             ensure_ascii=False, indent=1))
        elif args.apply_sync:
            payload = json.loads(args.apply_sync.read_text(encoding="utf-8"))
            print(json.dumps(apply_sync(led, payload), ensure_ascii=False, indent=1))
        elif args.conflicts:
            print(json.dumps(conflicts(led, state=None), ensure_ascii=False, indent=1))
        elif args.resolve:
            print(json.dumps(resolve_conflict(led, args.resolve, args.choice,
                                              by=args.by), ensure_ascii=False, indent=1))
        else:
            print(json.dumps({"events": led.db.execute("SELECT COUNT(*) FROM events")
                              .fetchone()[0],
                              "conflicts_open": len(conflicts(led)),
                              "device": led.device}, ensure_ascii=False))
    finally:
        led.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
