"""modules/sync_module.py — M6 同步与政策候选面板。

一键迁出 / 一键迁回 / 中枢同步（断网自动降级）/ 冲突人工裁决 / 云端政策候选。

分层同 M3.5 事件中心：**GUI 只拼控件，逻辑全在模块级函数里**，
所以没有 DISPLAY 也能单测（`tests/test_sync_module.py`）。
"""
from __future__ import annotations

import json
import os
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional

import sync_pack as sp
import sync_server as ss
from ledger import Ledger, device_id
from policy_cloud import build_candidate, llm_candidate
from policy_pack import PolicyPackStore

DEFAULT_HUB = "http://127.0.0.1:8020"
DEFAULT_BROKER = "http://127.0.0.1:8010/v1"
DEFAULT_MODEL = "hermes-current"
DEVICE = "sync-panel"


# ------------------------------------------------------------------ 无 GUI 逻辑
def ledger_path(store: Any) -> Path:
    """账本路径约定：`<数据目录>/v2_ledger.db`（与事件中心同一份）。"""
    base = Path(store.data_dir) if store is not None else Path.cwd()
    return base / "v2_ledger.db"


def open_ledger(store: Any, *, device: str = DEVICE,
                migrate_if_empty: bool = True) -> tuple:
    """打开（或建）v2 账本；空账本且给了 store 时自动 v1→v2 迁移。"""
    path = ledger_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    led = Ledger(path, device=device)
    if migrate_if_empty and store is not None:
        completed = led.db.execute(
            "SELECT value FROM schema_meta "
            "WHERE key='v1_migration_complete'"
        ).fetchone()
        if not completed:
            from ledger_bridge import _has_complete_v1_migration
            event_count = int(led.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0])
            if _has_complete_v1_migration(led) and event_count:
                with led.db:
                    led.db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_migration_complete','1')"
                    )
            elif event_count:
                v1_facts = bool(
                    store.list_vouchers(include_unposted=True)
                    or store.list_invoices()
                    or store.list_opening_balances()
                )
                if v1_facts:
                    led.close()
                    raise ValueError(
                        "检测到未完成首迁的V1账套与非空V2账本并存，"
                        "系统已停止自动迁移，请先备份并核验账本"
                    )
                with led.db:
                    led.db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key,value) "
                        "VALUES('v1_migration_complete','1')"
                    )
            else:
                from migrate_v1_v2 import migrate
                led.close()
                migrate(Path(store.data_dir), path, device=device)
                led = Ledger(path, device=device)
    return led, path


def summary(led: Ledger) -> dict:
    """面板顶部的账本摘要。"""
    events = led.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    devices = [r[0] for r in led.db.execute(
        "SELECT DISTINCT device_id FROM events ORDER BY device_id")]
    conflicts = len(sp.conflicts(led))
    packs = [dict(r) for r in led.db.execute(
        "SELECT pack_id, version, status FROM policy_packs ORDER BY pack_id")]
    log = sp.migration_log(led, limit=1)
    return {"events": int(events), "devices": devices, "conflicts_open": conflicts,
            "packs": packs, "last_migration": (log[0] if log else None),
            "invariants": led.invariants(), "path": str(led.path)}


def export(led: Ledger, dest: Path | str, *, since_seq: int = 0,
           note: str = "面板迁出") -> dict:
    manifest = sp.export_bundle(led, dest, since_seq=int(since_seq), note=note)
    return {"path": str(dest), "bundle_id": manifest["bundle_id"],
            "kind": manifest["kind"], "events": manifest["event_count"],
            "files": len(manifest["files"]),
            "verify": sp.verify_bundle(dest)}


def import_back(led: Ledger, src: Path | str, *, merge_documents: bool = True,
                note: str = "面板迁回") -> dict:
    out = sp.import_bundle(led, src, note=note, merge_documents=merge_documents)
    return {"bundle_id": out["bundle_id"], "kind": out["kind"],
            "added": out["merged"]["added"], "skipped": out["merged"]["skipped"],
            "conflicts": out["merged"]["conflicts"],
            "errors": list(out["merged"].get("errors") or []),
            "documents": out["documents"], "violations": out["violations"],
            "conflicts_open": out["conflicts_open"]}


def _token(token: Optional[str] = None) -> str:
    return str(token if token is not None else os.environ.get(
        "ACCOUNTINGDEMO_SYNC_TOKEN", ""
    )).strip()


def config_value(config: Any, key: str, default: str = "") -> str:
    """Read a display setting from either a mapping or AppConfig-like object."""
    if isinstance(config, dict):
        value = config.get(key)
    else:
        value = getattr(config, key, None)
    return str(value or default)


def hub_status(base_url: str, *, timeout: float = 5.0,
               auth_token: Optional[str] = None) -> dict:
    try:
        client = ss.SyncClient(Ledger(":memory:", device="probe"), base_url,
                               timeout=timeout, auth_token=_token(auth_token))
        return {"online": True, **(client.health() or {})}
    except Exception as exc:
        return {"online": False, "error": str(exc)}


def push_to_hub(led: Ledger, base_url: str, *, since_seq: int = 0,
                device: Optional[str] = None,
                fallback_bundle: Optional[Path | str] = None,
                auth_token: Optional[str] = None) -> dict:
    """推送；中枢不可达时降级为落地迁移包（`fallback_bundle` 给了才降级）。"""
    client = ss.SyncClient(
        led, base_url, device=device, auth_token=_token(auth_token)
    )
    try:
        out = client.push(since_seq=since_seq)
        out["mode"] = "online"
        return out
    except ss.SyncError:
        if not fallback_bundle:
            raise
        manifest = sp.export_bundle(led, fallback_bundle, since_seq=int(since_seq),
                                    note="断网降级")
        return {"mode": "offline-bundle", "path": str(fallback_bundle),
                "bundle_id": manifest["bundle_id"],
                "events": manifest["event_count"], "kind": manifest["kind"]}


def pull_from_hub(led: Ledger, base_url: str, bundle: Optional[Path | str] = None,
                  *, device: Optional[str] = None,
                  auth_token: Optional[str] = None) -> dict:
    """拉取合并；中枢不可达时改为导入 U 盘包。"""
    client = ss.SyncClient(
        led, base_url, device=device, auth_token=_token(auth_token)
    )
    try:
        out = client.pull_and_merge()
        out["mode"] = "online"
        return out
    except ss.SyncError:
        if not bundle:
            raise
        out = sp.import_bundle(led, bundle, note="断网拉包")
        out["mode"] = "offline-bundle"
        out["merged"] = out.get("merged") or {}
        out["count"] = int(
            (out.get("merged") or {}).get("added", 0)
        )
        return out


def propose_candidate(led: Ledger, text: str, *, source: str = "cloud",
                      use_llm: bool = True, base_url: str = DEFAULT_BROKER,
                      model: str = DEFAULT_MODEL) -> dict:
    """政策原文 → 候选包（PENDING）。云端不可达自动降级为本地解析。"""
    llm = None
    if use_llm and (text or "").strip():
        llm = llm_candidate(text, model=model, base_url=base_url)
    result = build_candidate(text or "", llm=llm, source=source)
    store = PolicyPackStore(led)
    cid = store.propose(
        result["pack"], source=source,
        extra_errors=result.get("blocking_errors") or result.get("errors") or [],
        refs=result.get("source_refs") or [],
    )
    result["candidate_id"] = cid if isinstance(cid, str) else (cid or {}).get("id")
    result["errors"] = result.get("errors") or []
    return result


def pending_candidates(led: Ledger) -> list:
    return PolicyPackStore(led).candidates("PENDING")


def decide_candidate(led: Ledger, candidate_id: str, decision: str = "CONFIRM",
                     by: str = "当前用户", reason: str = "",
                     finance_store: Any = None) -> dict:
    """人点击确认 → 生效（可回滚）；驳回 → REJECTED。"""
    store = PolicyPackStore(led)
    if decision == "CONFIRM":
        confirmed = store.confirm(candidate_id, by=by)
        pack_id = str(confirmed.get("pack_id") or "")
        if not pack_id:
            raise ValueError("确认后没有生效中的政策包")
        if finance_store is not None:
            from cloud_updates import sync_tax_settings_projection
            pending_row = led.db.execute(
                "SELECT value FROM schema_meta "
                "WHERE key='policy_settings_sync_pending'"
            ).fetchone()
            pending_token = str(pending_row["value"]) if pending_row else ""
            sync_tax_settings_projection(led, finance_store)
            if pending_token:
                led.db.execute(
                    "DELETE FROM schema_meta "
                    "WHERE key='policy_settings_sync_pending' AND value=?",
                    (pending_token,),
                )
            led.db.commit()
        return {"candidate_id": candidate_id, "decision": "CONFIRM",
                "pack_id": pack_id, "by": by}
    if decision == "REJECT":
        store.reject(candidate_id, by=by, reason=reason)
        return {"candidate_id": candidate_id, "decision": "REJECT", "by": by,
                "reason": reason}
    raise ValueError(f"未知决定：{decision}")


def conflicts(led: Ledger, state: Optional[str] = "OPEN") -> list:
    return sp.conflicts(led, state=state)


def resolve(led: Ledger, conflict_id: str, choice: str = "LOCAL",
            by: str = "当前用户") -> dict:
    return sp.resolve_conflict(led, conflict_id, choice, by=by)


def to_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=1, default=str)


# ------------------------------------------------------------------ GUI
class SyncModule(tk.Frame):
    """同步与政策候选面板。"""

    def __init__(self, parent, config=None, authenticated=False, store=None,
                 bridge=None, operator: str = "", on_projected=None):
        super().__init__(parent, bg="#F7F7F7")
        self.app_config = config or {}
        self.authenticated = authenticated
        self.store = store
        self.bridge = bridge
        self.operator = str(operator or "").strip() or "当前用户"
        self.on_projected = on_projected
        self.led: Optional[Ledger] = None
        self.path: Optional[Path] = None

        bar = tk.Frame(self, bg="#EFEFEF")
        bar.pack(fill="x", padx=8, pady=6)
        tk.Label(bar, text="账本", bg="#EFEFEF", font=("DejaVu Sans", 9, "bold")).pack(
            side="left", padx=(6, 4))
        self.path_var = tk.StringVar(value="")
        tk.Entry(bar, textvariable=self.path_var, width=46).pack(side="left", padx=4)
        tk.Label(bar, text="设备", bg="#EFEFEF", font=("DejaVu Sans", 9, "bold")).pack(
            side="left", padx=(10, 4))
        resolved_device = (
            device_id(Path(store.data_dir) / ".ledger-device-id")
            if store is not None else DEVICE
        )
        self.device_var = tk.StringVar(value=resolved_device)
        tk.Entry(bar, textvariable=self.device_var, width=14).pack(side="left", padx=4)
        self.summary_var = tk.StringVar(value="未连接")
        tk.Label(bar, textvariable=self.summary_var, bg="#EFEFEF",
                 font=("DejaVu Sans", 9), fg="#333").pack(side="left", padx=10)
        ttk.Button(bar, text="重连", command=self._connect).pack(side="right", padx=6)
        ttk.Button(bar, text="刷新", command=self._refresh).pack(side="right", padx=4)

        body = tk.Frame(self, bg="#F7F7F7")
        body.pack(fill="both", expand=True, padx=8, pady=4)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)

        # ---- 迁出 / 迁回 ----
        left = tk.LabelFrame(body, text=" 一键迁出 / 迁回（U 盘） ", bg="#F7F7F7")
        left.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self.dest_var = tk.StringVar(value=self._default_bundle())
        self.since_var = tk.StringVar(value="0")
        self.note_var = tk.StringVar(value="面板迁出")
        row = tk.Frame(left, bg="#F7F7F7"); row.pack(fill="x", padx=6, pady=3)
        tk.Label(row, text="包路径", bg="#F7F7F7").pack(side="left")
        tk.Entry(row, textvariable=self.dest_var).pack(side="left", fill="x",
                                                       expand=True, padx=4)
        ttk.Button(row, text="选择…", command=self._pick_dest).pack(side="left", padx=2)
        row = tk.Frame(left, bg="#F7F7F7"); row.pack(fill="x", padx=6, pady=3)
        tk.Label(row, text="增量起点", bg="#F7F7F7").pack(side="left")
        tk.Entry(row, textvariable=self.since_var, width=8).pack(side="left", padx=4)
        tk.Label(row, text="备注", bg="#F7F7F7").pack(side="left", padx=(8, 0))
        tk.Entry(row, textvariable=self.note_var).pack(side="left", fill="x",
                                                       expand=True, padx=4)
        ttk.Button(left, text="一键迁出（导出迁移包）",
                   command=self._do_export).pack(anchor="w", padx=6, pady=4)

        self.src_var = tk.StringVar(value="")
        self.merge_docs_var = tk.BooleanVar(value=True)
        row = tk.Frame(left, bg="#F7F7F7"); row.pack(fill="x", padx=6, pady=3)
        tk.Label(row, text="导入包", bg="#F7F7F7").pack(side="left")
        tk.Entry(row, textvariable=self.src_var).pack(side="left", fill="x",
                                                      expand=True, padx=4)
        ttk.Button(row, text="选择…", command=self._pick_src).pack(side="left", padx=2)
        tk.Checkbutton(left, text="同时按自然键合并单据（发票/工资/流水）",
                       variable=self.merge_docs_var, bg="#F7F7F7").pack(
            anchor="w", padx=6)
        ttk.Button(left, text="一键迁回（导入 + 重放）",
                   command=self._do_import).pack(anchor="w", padx=6, pady=4)

        # ---- 在线同步 ----
        right = tk.LabelFrame(body, text=" 在线模式（同步中枢） ", bg="#F7F7F7")
        right.grid(row=0, column=1, sticky="nsew", padx=4, pady=4)
        self.hub_var = tk.StringVar(
            value=config_value(self.app_config, "hub_url", DEFAULT_HUB))
        self.sync_token_var = tk.StringVar(value=str(
            config_value(self.app_config, "sync_token", "")
            or os.environ.get("ACCOUNTINGDEMO_SYNC_TOKEN", "")
        ))
        row = tk.Frame(right, bg="#F7F7F7"); row.pack(fill="x", padx=6, pady=3)
        tk.Label(row, text="中枢 URL", bg="#F7F7F7").pack(side="left")
        tk.Entry(row, textvariable=self.hub_var).pack(side="left", fill="x",
                                                      expand=True, padx=4)
        row = tk.Frame(right, bg="#F7F7F7"); row.pack(fill="x", padx=6, pady=3)
        tk.Label(row, text="访问令牌", bg="#F7F7F7").pack(side="left")
        tk.Entry(row, textvariable=self.sync_token_var, show="*").pack(
            side="left", fill="x", expand=True, padx=4
        )
        btns = tk.Frame(right, bg="#F7F7F7"); btns.pack(fill="x", padx=6, pady=3)
        ttk.Button(btns, text="中枢状态", command=self._do_health).pack(
            side="left", padx=2)
        ttk.Button(btns, text="推送到中枢", command=self._do_push).pack(
            side="left", padx=2)
        ttk.Button(btns, text="从中枢拉取", command=self._do_pull).pack(
            side="left", padx=2)
        ttk.Button(btns, text="断网降级（推包）", command=self._do_offline).pack(
            side="left", padx=2)

        # ---- 政策候选 ----
        pol = tk.LabelFrame(body, text=" 云端政策候选（模型提建议，人点确认才生效） ",
                            bg="#F7F7F7")
        pol.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=4, pady=4)
        pol.rowconfigure(1, weight=1)
        pol.columnconfigure(0, weight=3)
        pol.columnconfigure(1, weight=2)
        self.policy_text = tk.Text(pol, height=6, wrap="word")
        self.policy_text.grid(row=0, column=0, sticky="nsew", padx=6, pady=4)
        self.policy_text.insert(
            "1.0", "把政策原文粘进来（文号 + 日期 + 税率/阈值），点「生成候选」。\n"
                   "云端不可达时自动降级为本地强解析器。\n")
        self.candidate_list = tk.Listbox(pol, height=6)
        self.candidate_list.grid(row=0, column=1, sticky="nsew", padx=6, pady=4)
        self._candidate_ids: list = []
        row = tk.Frame(pol, bg="#F7F7F7"); row.grid(row=1, column=0,
                                                    columnspan=2, sticky="ew",
                                                    padx=6, pady=4)
        self.use_llm_var = tk.BooleanVar(value=True)
        tk.Checkbutton(row, text="用云端模型", variable=self.use_llm_var,
                       bg="#F7F7F7").pack(side="left")
        ttk.Button(row, text="生成候选", command=self._do_candidate).pack(
            side="left", padx=4)
        ttk.Button(row, text="确认生效", command=self._do_confirm).pack(
            side="left", padx=4)
        ttk.Button(row, text="驳回", command=self._do_reject).pack(side="left", padx=4)
        ttk.Button(row, text="刷新候选", command=self._refresh_candidates).pack(
            side="left", padx=4)

        # ---- 冲突 ----
        conf = tk.LabelFrame(body, text=" 冲突队列（人工二选一） ", bg="#F7F7F7")
        conf.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=4, pady=4)
        columns = ("id", "kind", "event", "state", "detail")
        self.conflict_tree = ttk.Treeview(conf, columns=columns, show="headings",
                                          height=5)
        for col, text, width in (("id", "冲突 ID", 150), ("kind", "种类", 90),
                                 ("event", "事件", 190), ("state", "状态", 80),
                                 ("detail", "说明", 320)):
            self.conflict_tree.heading(col, text=text)
            self.conflict_tree.column(col, width=width, anchor="w")
        self.conflict_tree.pack(side="left", fill="both", expand=True, padx=6, pady=4)
        side = tk.Frame(conf, bg="#F7F7F7"); side.pack(side="left", fill="y", padx=4)
        ttk.Button(side, text="保留本地", command=lambda: self._do_resolve("LOCAL")
                   ).pack(pady=3, padx=4)
        ttk.Button(side, text="采用远端", command=lambda: self._do_resolve("REMOTE")
                   ).pack(pady=3, padx=4)
        ttk.Button(side, text="忽略", command=lambda: self._do_resolve("IGNORE")
                   ).pack(pady=3, padx=4)

        self.status_var = tk.StringVar(value="就绪")
        tk.Label(self, textvariable=self.status_var, bg="#E8E8E8", anchor="w",
                 padx=10, font=("DejaVu Sans", 9)).pack(fill="x", side="bottom")

        self._connect()

    # ---------- 内部 ----------
    def _default_bundle(self) -> str:
        if self.store is not None:
            return str(Path(self.store.data_dir) / "迁出-bundle.zip")
        return str(Path.cwd() / "迁出-bundle.zip")

    def _connect(self):
        try:
            if self.bridge is not None:
                self.led, self.path = self.bridge.ledger, self.bridge.path
            else:
                self.led, self.path = open_ledger(
                    self.store,
                    device=self.device_var.get().strip() or DEVICE,
                )
        except Exception as exc:
            self.summary_var.set(f"打开失败：{exc}")
            self.status_var.set(f"打开账本失败：{exc}")
            return
        self.path_var.set(str(self.path))
        self._refresh()

    def _refresh(self):
        if self.led is None:
            return
        try:
            info = summary(self.led)
        except Exception as exc:
            self.summary_var.set(f"摘要失败：{exc}")
            return
        self.summary_var.set(
            f"事件 {info['events']} | 设备 {len(info['devices'])} | "
            f"冲突 {info['conflicts_open']} | 政策包 {len(info['packs'])} | "
            f"违例 {len(info['invariants'])}")
        self._refresh_candidates()
        self._refresh_conflicts()

    def _refresh_candidates(self):
        self.candidate_list.delete(0, "end")
        self._candidate_ids = []
        if self.led is None:
            return
        for row in pending_candidates(self.led):
            self._candidate_ids.append(row["id"])
            self.candidate_list.insert(
                "end", f"{row['id']}  ← {row['pack_id']}  ({row.get('created_at', '')})"
                f"{'  不可确认：' + '；'.join(row.get('errors') or [])[:70] if row.get('errors') else ''}")

    def _refresh_conflicts(self):
        self.conflict_tree.delete(*self.conflict_tree.get_children())
        self._conflict_ids = []
        if self.led is None:
            return
        for row in conflicts(self.led):
            self._conflict_ids.append(row["conflict_id"])
            detail = ""
            if row["kind"] == sp.CONFLICT_PAYLOAD:
                remote = row.get("remote") or {}
                detail = f"远端 sha={str(remote.get('payload_sha256'))[:12]}…"
            elif row["kind"] == sp.CONFLICT_PACK:
                detail = f"远端 sha={str((row.get('remote') or {}).get('sha256'))[:12]}…"
            else:
                detail = str((row.get("remote") or {}).get("reason", ""))[:120]
            self.conflict_tree.insert("", "end", values=(
                row["conflict_id"], row["kind"], row.get("event_id") or "",
                row["state"], detail))

    def _selected_conflict(self) -> Optional[str]:
        sel = self.conflict_tree.selection()
        if not sel:
            messagebox.showinfo("同步", "先在冲突队列里选一条")
            return None
        index = self.conflict_tree.index(sel[0])
        return self._conflict_ids[index] if index < len(self._conflict_ids) else None

    def _selected_candidate(self) -> Optional[str]:
        sel = self.candidate_list.curselection()
        if not sel:
            messagebox.showinfo("同步", "先在候选列表里选一个")
            return None
        return self._candidate_ids[sel[0]]

    def _pick_dest(self):
        chosen = filedialog.asksaveasfilename(
            parent=self, title="迁出到…", defaultextension=".zip",
            initialfile=Path(self.dest_var.get()).name or "bundle.zip",
            filetypes=[("迁移包", "*.zip")])
        if chosen:
            self.dest_var.set(chosen)

    def _pick_src(self):
        chosen = filedialog.askopenfilename(
            parent=self, title="从…迁回",
            initialfile=Path(self.src_var.get()).name if self.src_var.get() else "",
            filetypes=[("迁移包", "*.zip")])
        if chosen:
            self.src_var.set(chosen)

    def _say(self, text: str):
        self.status_var.set(text[:300])

    def _do_export(self):
        if self.led is None:
            return
        try:
            out = export(self.led, self.dest_var.get().strip(),
                         since_seq=int(self.since_var.get() or 0),
                         note=self.note_var.get() or "面板迁出")
        except Exception as exc:
            messagebox.showerror("同步", f"迁出失败：{exc}")
            self._say(f"迁出失败：{exc}")
            return
        self._say(f"已迁出 {out['events']} 个事件 → {out['path']}"
                  f"（{out['kind']}，校验 {'通过' if not out['verify'] else out['verify']}）")

    def _do_import(self):
        if self.led is None:
            return
        src = self.src_var.get().strip()
        if not src:
            messagebox.showinfo("同步", "先选一个迁移包")
            return
        try:
            out = import_back(self.led, src,
                              merge_documents=self.merge_docs_var.get())
        except Exception as exc:
            messagebox.showerror("同步", f"迁回失败：{exc}")
            self._say(f"迁回失败：{exc}")
            return
        self._say(f"已迁回：新增 {out['added']} / 跳过 {out['skipped']} / "
                  f"冲突 {out['conflicts']} / 单据 {out['documents']['documents']}")
        if (
            out.get("errors")
            or out.get("conflicts")
            or out.get("conflicts_open")
            or out.get("violations")
        ):
            messagebox.showwarning(
                "迁回部分失败",
                "存在未能重放的事件、待裁决冲突或账本校验问题，"
                "已保留原账套投影，请先处理：\n"
                + "\n".join(
                    [str(item) for item in (out.get("errors") or [])[:3]]
                    + (
                        [f"待处理冲突 {out.get('conflicts_open')} 条"]
                        if out.get("conflicts_open") else []
                    )
                    + [str(item) for item in (out.get("violations") or [])[:3]]
                ),
            )
            self._refresh()
            return
        self._publish_projection()
        self._refresh()

    def _do_health(self):
        out = hub_status(
            self.hub_var.get().strip(),
            auth_token=self.sync_token_var.get(),
        )
        if out.get("online"):
            self._say(f"中枢在线：事件 {out.get('events')} / 设备 "
                      f"{len(out.get('devices') or [])} / 冲突 {out.get('conflicts_open')}")
        else:
            self._say(f"中枢不可达：{out.get('error')}")

    def _do_push(self):
        if self.led is None:
            return
        try:
            out = push_to_hub(self.led, self.hub_var.get().strip(),
                              since_seq=int(self.since_var.get() or 0),
                              device=self.device_var.get().strip() or DEVICE,
                              auth_token=self.sync_token_var.get())
        except Exception as exc:
            messagebox.showerror("同步", f"推送失败：{exc}")
            self._say(f"推送失败：{exc}")
            return
        self._say(f"[{out['mode']}] 新增 {out.get('added', 0)} / "
                  f"跳过 {out.get('skipped', 0)} / ack {out.get('ack_seq', '')}")
        self._refresh()

    def _do_pull(self):
        if self.led is None:
            return
        try:
            out = pull_from_hub(
                self.led, self.hub_var.get().strip(),
                auth_token=self.sync_token_var.get(),
            )
        except Exception as exc:
            messagebox.showerror("同步", f"拉取失败：{exc}")
            self._say(f"拉取失败：{exc}")
            return
        merged = out.get("merged") or {}
        self._say(f"[{out['mode']}] 拉回 {out.get('count', 0)} 条 / "
                  f"新增 {merged.get('added', 0)} / 重放 {merged.get('replayed', 0)}")
        violations = out.get("violations") or self.led.invariants()
        if (
            merged.get("errors")
            or merged.get("conflicts")
            or out.get("conflicts_open")
            or violations
        ):
            messagebox.showwarning(
                "拉取部分失败",
                "存在未完整接收或未能重放的事件，未覆盖本机报表：\n"
                + "\n".join(
                    [str(item) for item in (merged.get("errors") or [])[:3]]
                    + [str(item) for item in violations[:3]]
                    + (
                        [f"待处理冲突 {merged.get('conflicts')} 条"]
                        if merged.get("conflicts") else []
                    )
                ),
            )
            self._refresh()
            return
        self._publish_projection()
        self._refresh()

    def _do_offline(self):
        if self.led is None:
            return
        try:
            out = push_to_hub(self.led, self.hub_var.get().strip() + ":1",
                              fallback_bundle=self.dest_var.get().strip(),
                              auth_token=self.sync_token_var.get())
        except Exception as exc:
            messagebox.showerror("同步", f"降级失败：{exc}")
            return
        self._say(f"[{out['mode']}] 已落地 {out.get('events', 0)} 个事件 → "
                  f"{out.get('path', '')}")

    def _do_candidate(self):
        if self.led is None:
            return
        text = self.policy_text.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo("同步", "先粘政策原文")
            return
        try:
            out = propose_candidate(self.led, text,
                                    use_llm=self.use_llm_var.get(),
                                    source="sync-panel")
        except Exception as exc:
            messagebox.showerror("同步", f"生成候选失败：{exc}")
            self._say(f"生成候选失败：{exc}")
            return
        note = "（云端降级为本地解析）" if out.get("degraded") else ""
        errs = out.get("errors") or []
        self._say(f"候选 {out.get('candidate_id')} 已生成{note}"
                  + (f"；校验问题 {len(errs)}：{errs[0]}" if errs else ""))
        self._refresh_candidates()

    def _do_confirm(self):
        cid = self._selected_candidate()
        if not cid or self.led is None:
            return
        try:
            out = decide_candidate(
                self.led, cid, "CONFIRM", by=self.operator,
                finance_store=self.store,
            )
        except Exception as exc:
            messagebox.showerror("同步", f"确认失败：{exc}")
            return
        self._say(f"已确认生效：{out['pack_id']}（可回滚）")
        self._refresh()

    def _do_reject(self):
        cid = self._selected_candidate()
        if not cid or self.led is None:
            return
        reason = "面板驳回"
        try:
            decide_candidate(self.led, cid, "REJECT", by=self.operator, reason=reason)
        except Exception as exc:
            messagebox.showerror("同步", f"驳回失败：{exc}")
            return
        self._say(f"已驳回：{cid}")
        self._refresh_candidates()

    def _do_resolve(self, choice: str):
        cid = self._selected_conflict()
        if not cid or self.led is None:
            return
        try:
            out = resolve(self.led, cid, choice, by=self.operator)
        except Exception as exc:
            messagebox.showerror("同步", f"裁决失败：{exc}")
            return
        self._say(f"已裁决 {cid} → {out['choice']}"
                  + ("（已重放）" if out.get("replayed") else ""))
        violations = self.led.invariants()
        if violations:
            messagebox.showwarning(
                "同步",
                "裁决已记录，但账本不变量检查未通过，未覆盖本机报表：\n"
                + "\n".join(violations[:3]),
            )
            self._refresh()
            return
        if sp.conflicts(self.led):
            self._say("仍有未处理冲突，暂不覆盖本机报表")
            self._refresh()
            return
        self._publish_projection()
        self._refresh()

    def _publish_projection(self):
        if self.bridge is not None:
            self.bridge.publish_ledger_change()
        elif self.on_projected is not None:
            self.on_projected()
