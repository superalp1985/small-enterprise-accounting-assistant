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
from pathlib import Path
from typing import Any, Iterable, Optional

from events import EventEngine, TemplateError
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
           " prev_hash, hash FROM events")
    args: list = []
    where = []
    if since_seq:
        where.append("seq > ?")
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
    """事件并集合并：同 id 同载荷幂等跳过；同 id 不同载荷进冲突队列；新事件追加。"""
    eng = engine or EventEngine(ledger)
    out = {"added": 0, "skipped": 0, "conflicts": 0, "replayed": 0, "errors": []}
    for row in rows:
        event_id = str(row.get("event_id") or "")
        payload_sha = str(row.get("payload_sha256") or "")
        existing = ledger.db.execute(
            "SELECT payload_sha256 FROM events WHERE event_id=?", (event_id,)).fetchone()
        if existing is not None:
            if str(existing["payload_sha256"]) == payload_sha:
                out["skipped"] += 1
                continue
            _conflict(ledger, CONFLICT_PAYLOAD, event_id, row.get("device_id"),
                      {"payload_sha256": existing["payload_sha256"]},
                      {**dict(row),
                       "payload_sha256": payload_sha,
                       "payload_json": row.get("payload_json") or "{}",
                       "status": row.get("status") or "POSTED",
                       "payload": json.loads(row.get("payload_json") or "{}")})
            out["conflicts"] += 1
            continue
        row_errors = _valid_event_row(row)
        if row_errors:
            _conflict(
                ledger, CONFLICT_EVENT_HASH, event_id, row.get("device_id"),
                {"reason": "incoming event failed integrity validation"},
                {**dict(row), "errors": row_errors},
            )
            out["conflicts"] += 1
            out["errors"].append(
                f"{event_id}: " + "；".join(row_errors)
            )
            continue
        try:
            ledger.db.execute(
                """INSERT INTO events(event_id, device_id, seq, type, occurred_at,
                       recorded_at, status, source_artifact_sha256, source_doc_id,
                       payload_json, payload_sha256, prev_hash, hash)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (event_id, row.get("device_id") or ledger.device, int(row.get("seq") or 0),
                 row.get("type"), row.get("occurred_at"), row.get("recorded_at") or _now(),
                 row.get("status") or "POSTED", row.get("source_artifact_sha256"),
                 row.get("source_doc_id"), row.get("payload_json") or "{}",
                 payload_sha, row.get("prev_hash") or "", row.get("hash") or ""))
        except sqlite3.IntegrityError as exc:
            _conflict(ledger, CONFLICT_SEQ, event_id, row.get("device_id"),
                      {"device_id": row.get("device_id"), "seq": row.get("seq")},
                      {**dict(row), "reason": str(exc)})
            out["conflicts"] += 1
            continue
        out["added"] += 1
        if replay:
            try:
                replay_event(ledger, row, engine=eng)
                out["replayed"] += 1
            except Exception as exc:
                out["errors"].append(f"{event_id}: {exc}")
                _conflict(ledger, CONFLICT_REPLAY, event_id, row.get("device_id"),
                          {"type": row.get("type")}, {"reason": str(exc)})
                out["conflicts"] += 1
    ledger.db.commit()
    return out


def _legs_from_payload(ledger: Ledger, row: dict, payload: dict,
                       engine: EventEngine) -> list:
    """从事件载荷取分录腿。

    优先级：已存 legs（权威，含尾差/翻转结果）→ 已存 lines（v1 迁移产物）
    → opening（期初事件，不出凭证）→ template + params 重渲染。
    """
    legs = payload.get("legs")
    if legs:
        return [(str(l["sub"]), str(l["side"]).upper(), int(l["minor"])) for l in legs]
    lines = payload.get("lines")
    if lines:
        ordered = sorted(lines, key=lambda x: int(x.get("line_no") or 0))
        return [(str(l["account_code"]), str(l["side"]).upper(),
                 int(l["amount_minor"])) for l in ordered]
    if payload.get("opening") is not None:
        # 期初余额事件：每条期初出一腿（借/贷），与 v1 迁移产物同构
        out = []
        for item in payload["opening"]:
            code = str(item.get("account_code") or "")
            if not code:
                continue
            debit = int(item.get("debit_minor") or 0)
            credit = int(item.get("credit_minor") or 0)
            if debit:
                out.append((code, "D", debit))
            if credit:
                out.append((code, "C", credit))
        return out
    if payload.get("template"):
        occurred = str(row.get("occurred_at") or "")[:10]
        rendered = engine.render(payload["template"], payload.get("params") or {},
                                 occurred_at=occurred or None)
        return [(l.account, l.side, l.minor) for l in rendered.legs]
    raise TemplateError(f"事件 {row.get('event_id')} 载荷缺 legs/lines/template")


def replay_event(ledger: Ledger, row: dict,
                 engine: Optional[EventEngine] = None) -> dict:
    """从事件载荷重放派生物：凭证 + 分录 + 分摊（凭证/余额/报表都是派生的）。"""
    eng = engine or EventEngine(ledger)
    payload = json.loads(row.get("payload_json") or "{}")
    occurred = str(row.get("occurred_at") or "")[:10]
    if not occurred:
        raise TemplateError(f"事件 {row.get('event_id')} 缺 occurred_at")
    legs = _legs_from_payload(ledger, row, payload, eng)
    debit = sum(m for _a, side, m in legs if side == "D")
    credit = sum(m for _a, side, m in legs if side == "C")
    if legs and debit != credit:
        raise TemplateError(f"事件 {row.get('event_id')} 借贷不平：借 {debit} 贷 {credit}")
    status = "DRAFT" if (row.get("status") or "POSTED") == "DRAFT" else "POSTED"
    if not legs:
        return {"event_id": row["event_id"], "voucher_no": None, "legs": 0,
                "status": status, "opening": True}
    code = payload.get("template") or row.get("type") or "MANUAL"
    voucher_no = eng._next_voucher_no(occurred[:7])
    ledger.add_voucher(voucher_no, occurred, source=str(code), status=status)
    for line_no, (account, side, minor) in enumerate(legs, start=1):
        posting_id = ledger.add_posting(voucher_no, line_no, account, side, minor,
                                        row["event_id"])
        ledger.add_allocation(row["event_id"], "POSTING", posting_id, minor,
                              rule_id=str(code))
    if status == "POSTED":
        ledger.post_event(row["event_id"], voucher_no)
    return {"event_id": row["event_id"], "voucher_no": voucher_no,
            "legs": len(legs), "status": status}


def _conflict(ledger: Ledger, kind: str, event_id: Optional[str], device: Optional[str],
              local: dict, remote: dict) -> str:
    conflict_id = "SC-" + uuid.uuid4().hex[:12]
    ledger.db.execute(
        """INSERT INTO sync_conflicts(conflict_id, kind, event_id, device_id,
               local_json, remote_json, state, created_at)
           VALUES(?,?,?,?,?,?, 'OPEN', ?)""",
        (conflict_id, kind, event_id, device,
         json.dumps(local, ensure_ascii=False, sort_keys=True),
         json.dumps(remote, ensure_ascii=False, sort_keys=True), _now()))
    return conflict_id


def _valid_event_row(row: dict) -> list[str]:
    """Validate a transferred event before accepting it as a new local fact."""
    errors = []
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


def _append_remote_event(ledger: Ledger, remote: dict, *, event_id: str = "") -> str:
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
    )
    if not created:
        return inserted
    fresh = ledger.event(inserted)
    replay_event(ledger, fresh)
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


def _append_reversal_for_event(ledger: Ledger, event_id: str) -> str:
    """Append an opposite event for a posted local event; never edit history."""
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
    )
    replay_event(ledger, ledger.event(reversal_id))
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
    row = ledger.db.execute(
        "SELECT * FROM sync_conflicts WHERE conflict_id=?", (conflict_id,)).fetchone()
    if row is None:
        raise KeyError(f"冲突不存在：{conflict_id}")
    if row["state"] != "OPEN":
        raise ValueError(f"冲突已处理：{row['state']}")
    remote = json.loads(row["remote_json"] or "{}")
    event_id = row["event_id"]
    replayed = None
    if choice == "REMOTE" and row["kind"] == CONFLICT_PAYLOAD and event_id:
        # Existing events are immutable. Preserve the local fact, append its
        # reversal when posted, then import the chosen remote fact as a new
        # event on a collision-free chain.
        integrity = _valid_event_row(remote)
        if integrity:
            raise ValueError("远端事件完整性校验失败：" + "；".join(integrity))
        _append_reversal_for_event(ledger, event_id)
        fresh_id = _append_remote_event(ledger, remote)
        replayed = _replay_summary(ledger, fresh_id)
    elif choice == "REMOTE" and row["kind"] == CONFLICT_SEQ and event_id:
        integrity = _valid_event_row(remote)
        if integrity:
            raise ValueError("远端事件完整性校验失败：" + "；".join(integrity))
        fresh_id = _append_remote_event(ledger, remote, event_id=event_id)
        replayed = _replay_summary(ledger, fresh_id)
    ledger.db.execute(
        """UPDATE sync_conflicts SET state=?, resolution=?, resolved_by=?, resolved_at=?
           WHERE conflict_id=?""",
        ("RESOLVED" if choice != "IGNORE" else "IGNORED", choice, by, _now(), conflict_id))
    ledger.rebuild_balances()
    ledger.db.commit()
    return {"conflict_id": conflict_id, "choice": choice, "by": by, "replayed": replayed}


def merge_bundle_documents(ledger: Ledger, snapshot: Path | str) -> dict:
    """跨设备合并单据（M6.4 的决策：单据按自然键幂等合并，不覆盖本地）。

    `artifacts` 按 sha256、`documents` 按 doc_id 与 (doc_type, doc_key) 双重去重；
    已存在的跳过 → 同一张发票在两台设备上不会变成两张。
    """
    src = sqlite3.connect(str(snapshot))
    src.row_factory = sqlite3.Row
    out = {"artifacts": 0, "documents": 0, "skipped": 0}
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
        have_doc = {r[0] for r in ledger.db.execute("SELECT doc_id FROM documents")}
        have_key = {(r[0], r[1]) for r in ledger.db.execute(
            "SELECT doc_type, doc_key FROM documents")}
        for row in src.execute("SELECT * FROM documents"):
            if row["doc_id"] in have_doc or (row["doc_type"], row["doc_key"]) in have_key:
                out["skipped"] += 1
                continue
            ledger.db.execute(
                """INSERT INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                       issuer, receiver, business_date, parser_version, facts_json)
                   VALUES(?,?,?,?,?,?,?,?,?)""", tuple(row))
            have_doc.add(row["doc_id"])
            have_key.add((row["doc_type"], row["doc_key"]))
            out["documents"] += 1
    finally:
        src.close()
    ledger.db.commit()
    return out


# 公共别名：外部按 `sync_pack.merge_documents(...)` 调用
merge_documents = merge_bundle_documents


# ------------------------------------------------------------------ 导入
def import_bundle(ledger: Ledger, bundle: Path | str, *, replay: bool = True,
                  verify: bool = True, note: str = "",
                  merge_documents: bool = False) -> dict:
    """导入迁移包：校验 → schema → 事件合并 → 重放 → 不变量 + migration_log。"""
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
    merged = merge_events(ledger, rows, replay=replay)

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
    ledger.db.commit()

    documents = {"artifacts": 0, "documents": 0, "skipped": 0}
    if merge_documents:
        with zipfile.ZipFile(bundle) as zf:
            snap = bundle.parent / f".snapshot-{uuid.uuid4().hex[:8]}.sqlite"
            snap.write_bytes(zf.read(SNAPSHOT))
        try:
            documents = merge_bundle_documents(ledger, snap)
        finally:
            snap.unlink(missing_ok=True)

    balances = ledger.rebuild_balances()
    violations = ledger.invariants()
    _log_migration(ledger, local_version, remote_version or local_version,
                   result=json.dumps({"bundle_id": manifest.get("bundle_id"),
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
    ledger.db.commit()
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
    return {"ack_seq": int(payload.get("ack_seq") or 0),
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
