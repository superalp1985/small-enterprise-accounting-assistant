"""sync_server.py — M6 单租户同步中枢（HTTP/JSON，零新增依赖）。

规范：`docs/v2/00-实施计划.md` §5 M6、`docs/v2/06-迁移包与同步.md`。

中枢只做三件事：**追加存储事件、下发事件、记账冲突**。凭证/余额/报表
全在客户端派生，中枢不碰（`apply_sync` 只追加不改历史）。

路由
    GET  /health                 健康与统计
    POST /sync                   客户端载荷 → apply_sync（只追加）
    GET  /events?device=&since=  拉事件（增量）
    GET  /packs                  生效与候选政策包
    GET  /conflicts              冲突队列
    POST /conflicts/resolve      人工二选一（LOCAL/REMOTE/IGNORE）
    GET  /bundle/export          导出迁移包（zip 字节流）
    POST /bundle/import          导入迁移包（zip 字节流）
    POST /policy/candidate       政策原文 → 候选包（云端模型 + 强校验器）

客户端 `SyncClient` 用 urllib，断网时 `pull_or_bundle` 自动降级为 U 盘包。
"""
from __future__ import annotations

import hmac
import io
import json
import os
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import sync_pack as sp
from ledger import Ledger
from policy_pack import PackError, PolicyPackStore

MAX_BODY = 64 << 20          # 64 MiB（迁移包/载荷）
JSON_TYPES = ("application/json", "text/json")


# ------------------------------------------------------------------ 服务端
class HubStore:
    """中枢存储：一个 v2 账本 + 设备水位表。"""

    def __init__(self, path: Path | str, *, device: str = "HUB"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.path, device=device)
        self.lock = threading.RLock()      # 中枢串行化（多线程 handler 共用一个连接）
        self._ensure_device_table()

    def _ensure_device_table(self) -> None:
        self.ledger.db.execute(
            """CREATE TABLE IF NOT EXISTS hub_devices(
                 device_id TEXT PRIMARY KEY,
                 ack_seq INTEGER NOT NULL DEFAULT 0,
                 events INTEGER NOT NULL DEFAULT 0,
                 last_sync TEXT,
                 last_ip TEXT)""")
        self.ledger.db.commit()

    def stats(self) -> dict:
        events = self.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        posted = self.ledger.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0]
        devices = [dict(r) for r in self.ledger.db.execute(
            "SELECT * FROM hub_devices ORDER BY device_id")]
        schema = self.ledger.db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        return {"ok": True, "device": self.ledger.device,
                "events": int(events), "postings": int(posted),
                "conflicts_open": len(sp.conflicts(self.ledger)),
                "devices": devices,
                "schema_version": schema["value"] if schema else "",
                "invariants": self.ledger.invariants()}

    def touch(self, device: str, ack_seq: int, added: int, ip: str = "") -> None:
        self.ledger.db.execute(
            """INSERT INTO hub_devices(device_id, ack_seq, events, last_sync, last_ip)
               VALUES(?,?,?,?,?)
               ON CONFLICT(device_id) DO UPDATE SET
                 ack_seq = MAX(ack_seq, excluded.ack_seq),
                 events = events + excluded.events,
                 last_sync = excluded.last_sync,
                 last_ip = CASE WHEN excluded.last_ip <> '' THEN excluded.last_ip
                                ELSE last_ip END""",
            (device, int(ack_seq), int(added), sp._now(), ip))
        self.ledger.db.commit()

    def pull(self, device: Optional[str] = None, since_seq: int = 0) -> dict:
        rows = sp.event_rows(self.ledger, since_seq, device=device)
        ack = self.ledger.db.execute(
            "SELECT COALESCE(MAX(ack_seq),0) FROM hub_devices WHERE device_id=?",
            (device or "",)).fetchone()[0]
        return {"device_id": device, "since_seq": int(since_seq), "ack_seq": int(ack),
                "events": rows, "count": len(rows)}

    def close(self) -> None:
        try:
            self.ledger.close()
        except Exception:
            pass


def make_handler(store: HubStore, cloud: Any = None, auth_token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AccountingERPSync/2.0"
        protocol_version = "HTTP/1.1"

        # ---------- 工具 ----------
        def log_message(self, format, *args):     # 安静模式（测试不刷屏）
            if getattr(self.server, "verbose", False):
                super().log_message(format, *args)

        def _send(self, body: Any, status: int = 200,
                  content_type: str = "application/json; charset=utf-8",
                  raw: Optional[bytes] = None, headers: Optional[dict] = None) -> None:
            data = raw if raw is not None else json.dumps(
                body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return b""
            if length > MAX_BODY:
                raise ValueError(f"请求体过大：{length} > {MAX_BODY}")
            return self.rfile.read(length)

        def _json_body(self) -> dict:
            raw = self._read_body()
            if not raw:
                return {}
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype and ctype not in JSON_TYPES:
                raise ValueError(f"Content-Type 需为 JSON，收到 {ctype}")
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSON 解析失败：{exc}") from exc

        def _authorized(self) -> bool:
            if not auth_token:
                return True
            supplied = str(self.headers.get("Authorization") or "")
            expected = f"Bearer {auth_token}"
            if hmac.compare_digest(supplied, expected):
                return True
            self._send(
                {"error": "未提供有效的同步访问令牌"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return False

        # ---------- 路由 ----------
        def do_GET(self):                          # noqa: N802
            if not self._authorized():
                return
            url = urllib.parse.urlparse(self.path)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            store.lock.acquire()
            try:
                if url.path in ("/", "/health"):
                    self._send(store.stats())
                elif url.path == "/events":
                    self._send(store.pull(device=qs.get("device"),
                                          since_seq=int(qs.get("since") or 0)))
                elif url.path == "/packs":
                    self._send({"packs": _pack_list(store.ledger),
                                "candidates": _candidate_list(store.ledger)})
                elif url.path == "/conflicts":
                    self._send({"conflicts": sp.conflicts(
                        store.ledger, state=qs.get("state") or "OPEN")})
                elif url.path == "/bundle/export":
                    tmp = store.path.parent / f".export-{abs(hash(self.path)) % 10**8}.zip"
                    manifest = sp.export_bundle(
                        store.ledger, tmp, since_seq=int(qs.get("since") or 0),
                        note=qs.get("note") or "hub export")
                    try:
                        data = tmp.read_bytes()
                    finally:
                        tmp.unlink(missing_ok=True)
                    self._send(None, raw=data, content_type="application/zip",
                               headers={"Content-Disposition":
                                        'attachment; filename="bundle.zip"',
                                        "X-Bundle-Events": str(manifest["event_count"]),
                                        "X-Bundle-Id": str(manifest["bundle_id"])})
                elif url.path == "/docs":
                    self._send({"routes": _ROUTES})
                else:
                    self._send({"error": f"未知路由：{url.path}"}, status=404)
            except Exception as exc:
                self._send({"error": str(exc)}, status=500)
            finally:
                store.lock.release()

        def do_POST(self):                          # noqa: N802
            if not self._authorized():
                return
            url = urllib.parse.urlparse(self.path)
            ip = self.headers.get("X-Forwarded-For") or self.client_address[0]
            store.lock.acquire()
            try:
                if url.path == "/sync":
                    payload = self._json_body()
                    device = str(payload.get("device_id") or "")
                    if not device:
                        raise ValueError("缺 device_id")
                    result = sp.apply_sync(store.ledger, payload)
                    store.touch(device, result.get("ack_seq", 0),
                                result.get("added", 0), ip)
                    self._send(result)
                elif url.path == "/conflicts/resolve":
                    body = self._json_body()
                    cid = str(body.get("conflict_id") or "")
                    if not cid:
                        raise ValueError("缺 conflict_id")
                    out = sp.resolve_conflict(store.ledger, cid,
                                              str(body.get("choice") or "LOCAL"),
                                              by=str(body.get("by") or ""))
                    self._send(out)
                elif url.path == "/bundle/import":
                    raw = self._read_body()
                    if not raw:
                        raise ValueError("空迁移包")
                    tmp = store.path.parent / f".import-{abs(hash(raw)) % 10**8}.zip"
                    tmp.write_bytes(raw)
                    try:
                        merge = urllib.parse.parse_qs(url.query).get(
                            "merge", [""])[0] in ("1", "true", "yes")
                        out = sp.import_bundle(
                            store.ledger, tmp,
                            note=str(body_note(raw)) or "hub import",
                            merge_documents=merge)
                    finally:
                        tmp.unlink(missing_ok=True)
                    self._send(out)
                elif url.path == "/policy/candidate":
                    if cloud is None:
                        raise RuntimeError("中枢未接云端模型（cloud=None）")
                    body = self._json_body()
                    text = str(body.get("text") or "")
                    if not text.strip():
                        raise ValueError("缺政策原文 text")
                    out = cloud(text, device=str(body.get("device_id") or ""),
                                source=str(body.get("source") or "cloud"))
                    self._send(out)
                else:
                    self._send({"error": f"未知路由：{url.path}"}, status=404)
            except ValueError as exc:
                self._send({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send({"error": f"{type(exc).__name__}: {exc}"}, status=500)
            finally:
                store.lock.release()

    return Handler


_ROUTES = ("/health", "/sync", "/events", "/packs", "/conflicts",
           "/conflicts/resolve", "/bundle/export", "/bundle/import",
           "/policy/candidate", "/docs")


def body_note(raw: bytes) -> str:
    """从 zip 里取 manifest.note（尽力而为，失败就空串）。"""
    try:
        import zipfile
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            return str(json.loads(zf.read(sp.MANIFEST).decode("utf-8")).get("note") or "")
    except Exception:
        return ""


def _pack_list(ledger: Ledger) -> list:
    return [dict(r) for r in ledger.db.execute(
        "SELECT pack_id, version, status, effective_from, effective_to, sha256"
        " FROM policy_packs ORDER BY pack_id")]


def _candidate_list(ledger: Ledger) -> list:
    return [dict(r) for r in ledger.db.execute(
        "SELECT id, pack_id, state, created_at, decided_at, decided_by, reason"
        " FROM policy_candidates ORDER BY created_at DESC, id")]


class HubServer(ThreadingHTTPServer):
    """带 verbose 开关的中枢服务（测试里关掉日志刷屏）。"""

    verbose = False
    daemon_threads = True
    allow_reuse_address = True


def _is_loopback_host(host: str) -> bool:
    return str(host).strip().lower() in {"127.0.0.1", "localhost", "::1"}


def serve(store: HubStore, host: str = "127.0.0.1", port: int = 0, *,
          cloud: Any = None, verbose: bool = False,
          auth_token: str = "") -> HubServer:
    token = str(auth_token or "").strip()
    if not _is_loopback_host(host) and not token:
        raise ValueError("非本机监听必须设置同步访问令牌 auth_token")
    httpd = HubServer(
        (host, port),
        make_handler(store, cloud=cloud, auth_token=token),
    )
    httpd.verbose = verbose
    httpd.auth_token = token
    return httpd


def serve_forever(store: HubStore, host: str = "127.0.0.1", port: int = 8020, *,
                  cloud: Any = None, auth_token: str = "") -> int:
    httpd = serve(store, host, port, cloud=cloud, auth_token=auth_token)
    actual = httpd.server_address[1]
    print(json.dumps({"hub": f"http://{host}:{actual}", "db": str(store.path),
                      "routes": list(_ROUTES)}, ensure_ascii=False))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        store.close()
    return 0


# ------------------------------------------------------------------ 客户端
class SyncError(RuntimeError):
    pass


class SyncClient:
    """离线优先的客户端：有网走中枢，没网走 U 盘包（断网降级）。"""

    def __init__(self, ledger: Ledger, base_url: str, *, timeout: float = 30.0,
                 device: Optional[str] = None, auth_token: str = ""):
        self.ledger = ledger
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.device = device or ledger.device
        self.auth_token = str(auth_token or "").strip()

    # ---------- 底层 ----------
    def _request(self, method: str, path: str, body: Any = None,
                 raw: Optional[bytes] = None,
                 headers: Optional[dict] = None) -> tuple:
        url = self.base_url + path
        data = raw
        hdrs = dict(headers or {})
        if self.auth_token:
            hdrs.setdefault("Authorization", f"Bearer {self.auth_token}")
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read()
                ctype = resp.headers.get("Content-Type") or ""
                parsed = json.loads(payload.decode("utf-8")) if "json" in ctype else payload
                return resp.status, parsed, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            exc.close()
            try:
                detail = json.loads(detail).get("error", detail)
            except Exception:
                pass
            return exc.code, {"error": detail}, {}
        except urllib.error.URLError as exc:
            raise SyncError(f"中枢不可达：{exc.reason}") from exc

    def get(self, path: str) -> Any:
        status, body, _ = self._request("GET", path)
        if status >= 400:
            raise SyncError(str(body))
        return body

    def post(self, path: str, body: Any = None, raw: Optional[bytes] = None) -> Any:
        status, out, _ = self._request("POST", path, body=body, raw=raw)
        if status >= 400:
            raise SyncError(str(out))
        return out

    # ---------- 业务 ----------
    def health(self) -> dict:
        return self.get("/health")

    def push(self, *, since_seq: int = 0, device: Optional[str] = None) -> dict:
        """把本地事件推给中枢（只追加）。返回中枢的 ack 与合并统计。"""
        payload = sp.sync_payload(self.ledger, device_id=device or self.device,
                                  since_seq=since_seq)
        return self.post("/sync", payload)

    def pull(self, *, device: Optional[str] = None, since_seq: int = 0) -> dict:
        qs = f"?since={int(since_seq)}"
        if device:
            qs += f"&device={urllib.parse.quote(device)}"
        return self.get("/events" + qs)

    def pull_and_merge(self, *, since_seq: int = 0,
                       device: Optional[str] = None) -> dict:
        """拉中枢事件并本地合并 + 重放（客户端侧派生）。"""
        remote = self.pull(device=device, since_seq=since_seq)
        merged = sp.merge_events(self.ledger, remote.get("events") or [])
        self.ledger.rebuild_balances()
        return {"ack_seq": remote.get("ack_seq"), "count": remote.get("count"),
                "merged": merged, "violations": self.ledger.invariants()}

    def export_bundle(self, dest: Path | str, *, since_seq: int = 0) -> dict:
        """从中枢导出迁移包（等价于本机 `sync_pack --export`）。"""
        status, body, headers = self._request(
            "GET", f"/bundle/export?since={int(since_seq)}", raw=b"")
        if status >= 400:
            raise SyncError(str(body))
        Path(dest).write_bytes(body)
        return {"path": str(dest), "bytes": len(body),
                "bundle_id": headers.get("X-Bundle-Id", ""),
                "events": headers.get("X-Bundle-Events", "")}

    def import_bundle_remote(self, bundle: Path | str,
                             *, merge_documents: bool = False) -> dict:
        raw = Path(bundle).read_bytes()
        query = "?merge=1" if merge_documents else ""
        return self.post(f"/bundle/import{query}", raw=raw)

    def push_or_bundle(self, dest: Path | str, *, since_seq: int = 0) -> dict:
        """有网推中枢；断网降级为落地迁移包（U 盘路径）。"""
        try:
            result = self.push(since_seq=since_seq)
            result["mode"] = "online"
            return result
        except SyncError:
            manifest = sp.export_bundle(self.ledger, dest, since_seq=since_seq,
                                        note="断网降级")
            return {"mode": "offline-bundle", "path": str(dest),
                    "bundle_id": manifest["bundle_id"],
                    "events": manifest["event_count"],
                    "kind": manifest["kind"]}

    def pull_or_bundle(self, bundle: Path | str) -> dict:
        """有网拉中枢；断网降级为导入 U 盘包。"""
        try:
            return {"mode": "online", **self.pull_and_merge()}
        except SyncError:
            out = sp.import_bundle(self.ledger, bundle)
            out["mode"] = "offline-bundle"
            return out

    def conflicts(self, state: Optional[str] = "OPEN") -> list:
        qs = f"?state={state}" if state else "?state="
        return self.get("/conflicts" + qs).get("conflicts") or []

    def resolve(self, conflict_id: str, choice: str = "LOCAL", by: str = "") -> dict:
        return self.post("/conflicts/resolve",
                         {"conflict_id": conflict_id, "choice": choice, "by": by})

    def packs(self) -> dict:
        return self.get("/packs")

    def policy_candidate(self, text: str, *, device: str = "",
                         source: str = "cloud") -> dict:
        return self.post("/policy/candidate",
                         {"text": text, "device_id": device, "source": source})


# ------------------------------------------------------------------ 云端候选
def cloud_candidate_factory(ledger: Ledger, *, model: str = "hermes-current",
                            base_url: str = "http://127.0.0.1:8010/v1",
                            api_key: str = "", use_llm: bool = True):
    """返回 `cloud(text, device, source) -> dict`：政策原文 → 候选包。

    云端模型只**提建议**：产出候选（PENDING），人点击确认才生效（M4 链路）。
    模型不可达时降级为本地强校验解析器（`policy_cloud.parse_policy_text`）。
    """
    from policy_cloud import build_candidate, llm_candidate

    store = PolicyPackStore(ledger)

    def cloud(text: str, device: str = "", source: str = "cloud") -> dict:
        llm_out = None
        if use_llm:
            try:
                llm_out = llm_candidate(text, model=model, base_url=base_url,
                                        api_key=api_key)
            except Exception as exc:                # 断网/超时 → 降级
                llm_out = {"error": str(exc)}
        candidate = build_candidate(text, llm=llm_out, source=source, device=device)
        cid = store.propose(candidate["pack"], source=source)
        candidate["candidate_id"] = cid if isinstance(cid, str) else cid.get("id")
        candidate["degraded"] = (bool(candidate.get("degraded"))
                                 or bool(llm_out and llm_out.get("error")))
        return candidate

    return cloud


def main(argv: Optional[list] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="同步中枢 / 客户端 CLI")
    ap.add_argument("db", type=Path, help="中枢账本（客户端动作时为客户端账本）")
    ap.add_argument("--serve", action="store_true", help="起中枢")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8020)
    ap.add_argument("--health", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--pull", action="store_true")
    ap.add_argument("--since-seq", type=int, default=0)
    ap.add_argument("--export", type=Path)
    ap.add_argument("--import", dest="do_import", type=Path)
    ap.add_argument("--offline", action="store_true", help="断网降级（推或拉包）")
    ap.add_argument("--bundle", type=Path)
    ap.add_argument("--conflicts", action="store_true")
    ap.add_argument("--resolve", metavar="CONFLICT_ID")
    ap.add_argument("--choice", default="LOCAL", choices=("LOCAL", "REMOTE", "IGNORE"))
    ap.add_argument("--by", default="当前用户")
    ap.add_argument("--device", help="客户端设备 id")
    ap.add_argument("--no-llm", action="store_true", help="中枢不接云端模型")
    ap.add_argument("--token", default=os.environ.get("ACCOUNTINGDEMO_SYNC_TOKEN", ""),
                    help="同步访问令牌（非本机监听时必填）")
    ap.add_argument("--merge-documents", action="store_true",
                    help="导入迁移包时合并单据（同一张发票不会变两张）")
    args = ap.parse_args(argv)

    if args.serve:
        store = HubStore(args.db)
        cloud = None if args.no_llm else cloud_candidate_factory(store.ledger)
        return serve_forever(store, args.host, args.port, cloud=cloud,
                             auth_token=args.token)

    led = Ledger(args.db, device=args.device or None)
    try:
        client = SyncClient(led, f"http://{args.host}:{args.port}",
                            device=args.device, auth_token=args.token)
        if args.health:
            print(json.dumps(client.health(), ensure_ascii=False, indent=1))
        elif args.push:
            print(json.dumps(client.push_or_bundle(args.export or args.db.parent / "b.zip",
                                                   since_seq=args.since_seq),
                             ensure_ascii=False, indent=1))
        elif args.pull:
            print(json.dumps(client.pull_or_bundle(args.bundle),
                             ensure_ascii=False, indent=1))
        elif args.export:
            print(json.dumps(client.export_bundle(args.export,
                                                  since_seq=args.since_seq),
                             ensure_ascii=False, indent=1))
        elif args.do_import:
            print(json.dumps(
                client.import_bundle_remote(args.do_import,
                                            merge_documents=args.merge_documents),
                ensure_ascii=False, indent=1))
        elif args.conflicts:
            print(json.dumps(client.conflicts(), ensure_ascii=False, indent=1))
        elif args.resolve:
            print(json.dumps(client.resolve(args.resolve, args.choice, args.by),
                             ensure_ascii=False, indent=1))
        else:
            store = HubStore(args.db)
            print(json.dumps(store.stats(), ensure_ascii=False, indent=1))
            store.close()
    finally:
        led.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
