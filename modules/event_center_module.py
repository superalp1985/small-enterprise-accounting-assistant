"""modules/event_center_module.py — 事件中心（M3.5 录入面板 + M3.6 追溯面板）。

v2 账本的图形入口：
- 左：94 类内置事件 + 自定义事件（按 17 组过滤）
- 中：按模板参数**动态生成**的表单（金额/比率/数量/日期/文本/科目/开关/JSON/借贷行）
- 右：借贷腿预览 → 过账（事件 + 凭证 + 分录 + 分摊，一分钱可追溯）
- 下：最近事件 → 点击看全链路（事件 → 凭证 → 分录 → 分摊 → 单据）

逻辑全在 `event_entry.EventEntryController`，这里只拼控件。
"""
from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Optional

from event_entry import EventEntryController, FIELD_LABELS, money_text
from events import TemplateError

BG = "#F5F6F8"
PANEL = "#FFFFFF"
BLUE = "#2F6FED"
DARK = "#22252B"
GRAY = "#E7E9EE"
GREEN = "#1F9D55"
RED = "#C0392B"

FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_S = ("Microsoft YaHei UI", 9)
FONT_M = ("Microsoft YaHei UI", 11)


class EventCenterModule(tk.Frame):
    """事件中心面板。`ledger_db` 不存在时提供一键 v1→v2 迁移。"""

    def __init__(self, parent, config=None, authenticated=False, store=None,
                 ledger_db: Optional[Path] = None, bridge=None,
                 on_projected=None):
        super().__init__(parent, bg=BG)
        self.parent = parent
        self.app_config = config or {}
        self.authenticated = authenticated
        self.store = store
        self.bridge = bridge
        self.on_projected = on_projected
        self.ledger_db = Path(ledger_db) if ledger_db else (
            Path(store.data_dir) / "v2_ledger.db" if store else Path("v2_ledger.db"))
        self.led = None
        self.ctl: Optional[EventEntryController] = None
        self._specs: list = []
        self._widgets: dict = {}
        self._current_code = ""

        self._build_header()
        self._build_body()
        self._build_footer()
        self._connect()

    # ------------------------------------------------------------------ 布局
    def _build_header(self):
        bar = tk.Frame(self, bg=GRAY)
        bar.pack(fill="x", padx=10, pady=(10, 6))
        tk.Label(bar, text="  事件中心", font=FONT_M, bg=GRAY, fg=DARK).pack(side="left")
        self.status_var = tk.StringVar(value="未连接 v2 账本")
        tk.Label(bar, textvariable=self.status_var, font=FONT_S, bg=GRAY,
                 fg="#555").pack(side="left", padx=12)
        self.db_var = tk.StringVar(value=str(self.ledger_db))
        tk.Entry(bar, textvariable=self.db_var, font=FONT_S, width=34).pack(side="left")
        tk.Button(bar, text="连接 / 迁移", font=FONT_S, bg=BLUE, fg="white",
                  command=self._connect).pack(side="left", padx=6)
        self.migrate_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="空账本自动迁移 v1", variable=self.migrate_var,
                       font=FONT_S, bg=GRAY).pack(side="left")

    def _build_body(self):
        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=10, pady=6)
        body.columnconfigure(0, weight=0, minsize=230)
        body.columnconfigure(1, weight=3, minsize=380)
        body.columnconfigure(2, weight=4, minsize=420)
        body.rowconfigure(0, weight=1)

        # ---- 左：事件类型
        left = tk.LabelFrame(body, text="事件类型", bg=PANEL, font=FONT_B)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        row = tk.Frame(left, bg=PANEL)
        row.pack(fill="x", padx=6, pady=4)
        tk.Label(row, text="分组", font=FONT_S, bg=PANEL).pack(side="left")
        self.group_var = tk.StringVar(value="全部")
        self.group_box = ttk.Combobox(row, textvariable=self.group_var,
                                      state="readonly", width=12, font=FONT_S)
        self.group_box.pack(side="left", padx=4)
        self.group_box.bind("<<ComboboxSelected>>", lambda e: self._fill_types())
        self.search_var = tk.StringVar()
        entry = tk.Entry(row, textvariable=self.search_var, font=FONT_S, width=12)
        entry.pack(side="left")
        entry.bind("<KeyRelease>", lambda e: self._fill_types())
        tk.Label(left, text="过滤", font=FONT_S, bg=PANEL).pack(side="left", padx=(6, 2))

        self.type_list = tk.Listbox(left, font=FONT_S, activestyle="none",
                                    exportselection=False)
        self.type_list.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.type_list.bind("<<ListboxSelect>>", lambda e: self._on_type_selected())
        self.type_counts = tk.Label(left, text="", font=FONT_S, bg=PANEL, fg="#666")
        self.type_counts.pack(anchor="w", padx=8, pady=(0, 6))

        # ---- 中：表单
        mid = tk.LabelFrame(body, text="录入", bg=PANEL, font=FONT_B)
        mid.grid(row=0, column=1, sticky="nsew", padx=(0, 8))
        head = tk.Frame(mid, bg=PANEL)
        head.pack(fill="x", padx=6, pady=4)
        tk.Label(head, text="发生日期", font=FONT_S, bg=PANEL).pack(side="left")
        self.date_var = tk.StringVar()
        tk.Entry(head, textvariable=self.date_var, font=FONT_S, width=12).pack(side="left", padx=4)
        tk.Label(head, text="摘要", font=FONT_S, bg=PANEL).pack(side="left", padx=(8, 2))
        self.memo_var = tk.StringVar()
        tk.Entry(head, textvariable=self.memo_var, font=FONT_S, width=22).pack(side="left")

        wrap = tk.Frame(mid, bg=PANEL)
        wrap.pack(fill="both", expand=True)
        self.form_canvas = tk.Canvas(wrap, bg=PANEL, highlightthickness=0)
        self.form_canvas.pack(side="left", fill="both", expand=True)
        self.form_inner = tk.Frame(self.form_canvas, bg=PANEL)
        self._form_window = self.form_canvas.create_window((0, 0), window=self.form_inner,
                                                           anchor="nw")
        self.form_inner.bind("<Configure>", lambda e: self.form_canvas.configure(
            scrollregion=self.form_canvas.bbox("all")))
        self.form_canvas.bind("<Configure>", lambda e: self.form_canvas.itemconfigure(
            self._form_window, width=e.width))
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.form_canvas.yview)
        sb.pack(side="right", fill="y")
        self.form_canvas.configure(yscrollcommand=sb.set)

        acts = tk.Frame(mid, bg=PANEL)
        acts.pack(fill="x", padx=6, pady=6)
        tk.Button(acts, text="填充默认值", font=FONT_S, command=self._fill_defaults).pack(side="left")
        tk.Button(acts, text="预览借贷腿", font=FONT_S, bg=BLUE, fg="white",
                  command=self._do_preview).pack(side="left", padx=6)
        tk.Button(acts, text="过账", font=FONT_B, bg=GREEN, fg="white",
                  command=self._do_submit).pack(side="left", padx=4)
        tk.Button(acts, text="新建自定义事件", font=FONT_S,
                  command=self._open_custom_dialog).pack(side="right")

        # ---- 右：预览 + 追溯
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=2, sticky="nsew")
        right.rowconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)

        pv = tk.LabelFrame(right, text="借贷腿预览", bg=PANEL, font=FONT_B)
        pv.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        self.preview_tree = ttk.Treeview(pv, columns=("acc", "side", "amt", "note"),
                                         show="headings", height=8)
        for col, text, width in (("acc", "科目", 200), ("side", "方向", 44),
                                 ("amt", "金额", 100), ("note", "备注", 120)):
            self.preview_tree.heading(col, text=text)
            self.preview_tree.column(col, width=width, anchor="w")
        self.preview_tree.pack(fill="both", expand=True, padx=6, pady=6)
        self.preview_sum = tk.Label(pv, text="", font=FONT_S, bg=PANEL, fg=DARK)
        self.preview_sum.pack(anchor="w", padx=8, pady=(0, 6))

        tr = tk.LabelFrame(right, text="追溯（点最近事件的任一行）", bg=PANEL, font=FONT_B)
        tr.grid(row=1, column=0, sticky="nsew")
        self.trace_text = tk.Text(tr, font=FONT_S, wrap="word", bg=PANEL, height=12)
        self.trace_text.pack(fill="both", expand=True, padx=6, pady=6)

    def _build_footer(self):
        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=10, pady=(0, 10))
        foot.columnconfigure(0, weight=1)
        box = tk.LabelFrame(foot, text="最近事件", bg=PANEL, font=FONT_B)
        box.grid(row=0, column=0, sticky="nsew")
        self.recent_tree = ttk.Treeview(box, columns=("date", "type", "voucher", "status"),
                                        show="headings", height=6)
        for col, text, width in (("date", "日期", 100), ("type", "事件类型", 180),
                                 ("voucher", "凭证号", 130), ("status", "状态", 70)):
            self.recent_tree.heading(col, text=text)
            self.recent_tree.column(col, width=width, anchor="w")
        self.recent_tree.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.recent_tree.yview)
        sb.grid(row=0, column=1, sticky="ns", pady=6)
        self.recent_tree.configure(yscrollcommand=sb.set)
        self.recent_tree.bind("<<TreeviewSelect>>", lambda e: self._show_trace())
        tk.Button(box, text="刷新", font=FONT_S, command=self._refresh_recent).grid(
            row=0, column=2, sticky="n", padx=6)

    # ------------------------------------------------------------------ 连接
    def _connect(self):
        from ledger import Ledger, device_id
        if self.bridge is not None:
            self.led = self.bridge.ledger
            self.ledger_db = self.bridge.path
            self.ctl = EventEntryController(self.led)
            self.status_var.set(
                f"已连接 {self.ledger_db.name} | 事件 "
                f"{self.led.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]}"
            )
            groups = ["全部"] + self.ctl.groups()
            self.group_box["values"] = groups
            self.group_var.set("全部")
            self._fill_types()
            self.date_var.set("")
            self._refresh_recent()
            self._clear_form()
            self.trace_text.delete("1.0", "end")
            self.trace_text.insert(
                "end", "选择左侧事件类型开始录入；下方点最近事件可看全链路。\n"
            )
            return
        if self.led is not None:
            try:
                self.led.close()
            except Exception:
                pass
            self.led = None
        path = self.ledger_db
        try:
            device = device_id(path.parent / ".ledger-device-id")
            self.led = Ledger(path, device=device)
        except Exception as exc:
            self.status_var.set(f"打开账本失败：{exc}")
            return
        self.ctl = EventEntryController(self.led)
        need_migrate = (path.parent.exists() and not self.ctl.recent(limit=1)
                        and self.migrate_var.get())
        if need_migrate and self.store is not None and self.migrate_var.get():
            try:
                from migrate_v1_v2 import migrate
                stats = migrate(Path(self.store.data_dir), path, device=device)
                self.ctl = EventEntryController(self.led)
                self.status_var.set(
                    f"已迁移 v1→v2：事件 {stats['events']} / 分录 {stats['postings']}")
            except Exception as exc:
                self.status_var.set(f"迁移失败：{exc}")
        else:
            self.status_var.set(
                f"已连接 {path.name} | 事件 {self.led.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]}")
        groups = ["全部"] + self.ctl.groups()
        self.group_box["values"] = groups
        self.group_var.set("全部")
        self._fill_types()
        self.date_var.set("")
        self._refresh_recent()
        self._clear_form()
        self.trace_text.delete("1.0", "end")
        self.trace_text.insert("end", "选择左侧事件类型开始录入；下方点最近事件可看全链路。\n")

    def _fill_types(self):
        if not self.ctl:
            return
        group = self.group_var.get()
        needle = self.search_var.get().strip().lower()
        self.type_list.delete(0, "end")
        self._type_codes = []
        for row in self.ctl.catalog():
            if group != "全部" and row["group"] != group:
                continue
            if needle and needle not in (row["code"] + row["name"]).lower():
                continue
            self._type_codes.append(row["code"])
            self.type_list.insert("end", f"[{row['group']}] {row['name']}  ({row['code']})")
        self.type_counts.config(text=f"共 {self.type_list.size()} 类")

    # ------------------------------------------------------------------ 表单
    def _on_type_selected(self):
        if not self.ctl or not getattr(self, "_type_codes", None):
            return
        idx = self.type_list.curselection()
        if not idx:
            return
        self._current_code = self._type_codes[idx[0]]
        info = self.ctl.type_info(self._current_code)
        self._specs = self.ctl.field_specs(self._current_code)
        self._clear_form()
        head = (f"{info['name']}（{info['code']}）")
        if info["scene"]:
            head += f" — {info['scene']}"
        self.status_var.set(head)
        self._fill_defaults()

    def _clear_form(self):
        for w in self.form_inner.winfo_children():
            w.destroy()
        self._widgets = {}
        if not self._current_code:
            tk.Label(self.form_inner, text="← 先选一个事件类型", bg=PANEL,
                     font=FONT_S, fg="#777").pack(anchor="w", padx=10, pady=10)
            return
        for i, spec in enumerate(self._specs):
            row = tk.Frame(self.form_inner, bg=PANEL)
            row.pack(fill="x", padx=10, pady=3)
            tk.Label(row, text=f"{spec.label}", font=FONT_S, bg=PANEL, width=18,
                     anchor="w").pack(side="left")
            if spec.kind == "account" and spec.choices:
                var = tk.StringVar(value=str(spec.default))
                box = ttk.Combobox(row, textvariable=var, values=spec.choices,
                                   width=34, font=FONT_S)
                box.pack(side="left", fill="x", expand=True)
            elif spec.kind == "bool":
                var = tk.BooleanVar(value=bool(spec.default))
                box = tk.Checkbutton(row, variable=var, bg=PANEL)
                box.pack(side="left")
            elif spec.kind in ("json", "lines"):
                box = tk.Text(row, height=3, width=40, font=FONT_S)
                box.insert("1.0", str(spec.default))
                var = box
            else:
                var = tk.StringVar(value=str(spec.default))
                box = tk.Entry(row, textvariable=var, font=FONT_S, width=40)
                box.pack(side="left", fill="x", expand=True)
            self._widgets[spec.name] = var

    def _collect(self) -> dict:
        params = {}
        for spec in self._specs:
            w = self._widgets.get(spec.name)
            if w is None:
                continue
            if isinstance(w, tk.BooleanVar):
                params[spec.name] = bool(w.get())
            elif isinstance(w, tk.StringVar):
                params[spec.name] = w.get().strip()
            else:
                params[spec.name] = w.get("1.0", "end").strip()
        return params

    def _fill_defaults(self):
        if not self.ctl or not self._current_code:
            return
        defaults = self.ctl.defaults(self._current_code)
        for spec in self._specs:
            w = self._widgets.get(spec.name)
            if w is None:
                continue
            value = defaults.get(spec.name, "")
            if isinstance(w, tk.BooleanVar):
                w.set(bool(value))
            elif isinstance(w, tk.StringVar):
                w.set(str(value))
            else:
                w.delete("1.0", "end")
                w.insert("1.0", str(value))
        if not self.date_var.get():
            self.date_var.set(defaults.get("date", ""))

    # ------------------------------------------------------------------ 动作
    def _do_preview(self):
        if not self._current_code:
            messagebox.showinfo("事件中心", "先选一个事件类型")
            return
        params = self._collect()
        ctl = self.ctl
        if ctl is None:
            return
        self.preview_tree.delete(*self.preview_tree.get_children())
        try:
            view = ctl.preview(self._current_code, params,
                               occurred_at=self.date_var.get() or None)
        except TemplateError as exc:
            self.preview_sum.config(text=f"✗ {exc}", fg=RED)
            return
        for leg in view["legs"]:
            note = []
            if leg["bal"]:
                note.append("平衡腿")
            if leg["flipped"]:
                note.append("方向已翻转")
            self.preview_tree.insert("", "end", values=(
                f"{leg['account']} {leg['account_name']}", leg["side"],
                leg["amount"], "、".join(note)))
        ok = "✓ 平衡" if view["balanced"] else "✗ 不平"
        self.preview_sum.config(
            text=f"{view['name']} | 借 {view['debit_total']} / 贷 {view['credit_total']} | {ok}"
                 + (f" | 尾差 {len(view['roundings'])} 条" if view["roundings"] else ""),
            fg=GREEN if view["balanced"] else RED)

    def _do_submit(self):
        if not self._current_code:
            messagebox.showinfo("事件中心", "先选一个事件类型")
            return
        params = self._collect()
        ctl = self.ctl
        if ctl is None:
            return
        errors = ctl.validate(self._current_code, params)
        if errors:
            messagebox.showwarning("事件中心", "请检查：\n" + "\n".join(
                f"{FIELD_LABELS.get(k, k)}：{v}" for k, v in errors.items()))
            return
        try:
            result = ctl.submit(self._current_code, params,
                                occurred_at=self.date_var.get() or None,
                                memo=self.memo_var.get().strip() or None)
        except TemplateError as exc:
            messagebox.showerror("事件中心", f"过账失败：{exc}")
            return
        self.preview_tree.delete(*self.preview_tree.get_children())
        for leg in result["preview"]["legs"]:
            self.preview_tree.insert("", "end", values=(
                f"{leg['account']} {leg['account_name']}", leg["side"],
                leg["amount"], ""))
        self.status_var.set(f"已过账 {result['type']} → {result['voucher_no']}"
                            f"（{result['period']}）")
        self.preview_sum.config(
            text=f"✓ {result['type']} 已过账 | 凭证 {result['voucher_no']}", fg=GREEN)
        if self.bridge is not None:
            self.bridge.publish_ledger_change()
        elif self.on_projected is not None:
            self.on_projected()
        self._refresh_recent()
        self._show_trace(event_id=result["event_id"])

    def _refresh_recent(self):
        if not self.ctl:
            return
        self.recent_tree.delete(*self.recent_tree.get_children())
        for ev in self.ctl.recent(limit=60):
            self.recent_tree.insert("", "end", iid=ev["event_id"], values=(
                ev["occurred_at"], f"{ev['name']}（{ev['code']}）",
                ev["voucher_no"], ev["status"]))

    def _show_trace(self, event_id: str = ""):
        if not self.ctl:
            return
        if not event_id:
            sel = self.recent_tree.selection()
            event_id = sel[0] if sel else ""
        if not event_id:
            return
        from reporting import ReportTracer
        tracer = ReportTracer(self.led)
        chain = tracer.trace_event(event_id)
        self.trace_text.delete("1.0", "end")
        self.trace_text.insert("end", _render_chain(chain))

    def _open_custom_dialog(self):
        if not self.ctl:
            return
        CustomEventDialog(self, self.ctl, on_save=self._on_custom_saved)

    def _on_custom_saved(self, code: str):
        self._fill_types()
        self.group_var.set("自定义")
        self._fill_types()
        for i, c in enumerate(getattr(self, "_type_codes", [])):
            if c == code:
                self.type_list.selection_set(i)
                self.type_list.activate(i)
                self._on_type_selected()
                break
        messagebox.showinfo("事件中心", f"自定义事件 {code} 已保存")


def _render_chain(chain: dict) -> str:
    """把 trace_event 的结果渲染成可读文本。"""
    lines = []
    event = chain.get("event") or {}
    lines.append(f"事件 {event.get('event_id', '?')}")
    lines.append(f"  类型：{event.get('type', '?')}  日期：{event.get('occurred_at', '?')}"
                 f"  状态：{event.get('status', '?')}")
    payload_raw = event.get("payload_json")
    if payload_raw:
        try:
            payload = json.loads(payload_raw)
        except Exception:
            payload = payload_raw
        lines.append(f"  载荷：{json.dumps(payload, ensure_ascii=False)[:400]}"
                     if isinstance(payload, (dict, list)) else f"  载荷：{payload}")
    lines.append(f"  哈希链：{str(event.get('prev_hash'))[:12]} → {str(event.get('hash'))[:12]}")
    lines.append("")
    for link in chain.get("links") or []:
        if link.get("link_type") == "REVERSAL_OF":
            lines.append(f"  冲销自：{link.get('from_event')}")
        elif link.get("link_type") == "REVERSES":
            lines.append(f"  冲销：{link.get('from_event')} → {link.get('to_event')}")
        else:
            lines.append(f"  链接：{link.get('from_event')} → {link.get('to_event')}"
                         f"（{link.get('link_type')}）")
    if chain.get("links"):
        lines.append("")
    lines.append(f"  凭证：{'、'.join(chain.get('voucher_nos') or []) or '（无）'}")
    lines.append(f"  借/贷合计：{money_text(int(chain.get('debit_minor') or 0))} / "
                 f"{money_text(int(chain.get('credit_minor') or 0))}")
    lines.append("")
    lines.append("  分录：")
    for posting in chain.get("postings") or []:
        lines.append(
            f"    {posting.get('voucher_no', '?')}#{posting.get('line_no', '?')} "
            f"{'借' if posting.get('side') == 'D' else '贷'} "
            f"{posting.get('subject_code', '')} {posting.get('subject_label') or ''} "
            f"{money_text(int(posting.get('amount_minor') or 0))}")
    for alloc in chain.get("allocations") or []:
        lines.append(f"  分摊：{alloc.get('target_kind')}→{alloc.get('target_id')} "
                     f"{money_text(int(alloc.get('amount_minor') or 0))}")
    for doc in chain.get("documents") or []:
        lines.append(f"  单据：{doc.get('doc_id')} {doc.get('doc_type')} "
                     f"{str(doc.get('doc_key') or '')[:40]}")
    for art in chain.get("artifacts") or []:
        lines.append(f"  原件：{art.get('artifact_id')} sha256={str(art.get('sha256'))[:16]}…")
    if not (chain.get("postings") or chain.get("allocations")):
        lines.append("    （无）")
    return "\n".join(lines) + "\n"


class CustomEventDialog(tk.Toplevel):
    """自定义事件：code / 名称 / 参数（name:kind 逗号分隔）/ 借贷腿 JSON。"""

    def __init__(self, parent, ctl: EventEntryController, on_save=None):
        super().__init__(parent)
        self.title("新建自定义事件")
        self.ctl = ctl
        self.on_save = on_save
        self.geometry("560x420")
        self.configure(bg=PANEL)

        grid = tk.Frame(self, bg=PANEL)
        grid.pack(fill="both", expand=True, padx=10, pady=10)
        self.code_var = tk.StringVar(value="CUSTOM_")
        self.name_var = tk.StringVar(value="自定义事件")
        for i, (label, var) in enumerate((("代码", self.code_var), ("名称", self.name_var))):
            tk.Label(grid, text=label, bg=PANEL, font=FONT_S).grid(row=i, column=0, sticky="w")
            tk.Entry(grid, textvariable=var, font=FONT_S, width=30).grid(
                row=i, column=1, sticky="w", pady=2)

        tk.Label(grid, text="参数（name:kind，逗号分隔）", bg=PANEL,
                 font=FONT_S).grid(row=2, column=0, sticky="nw", pady=(8, 0))
        self.params_box = tk.Text(grid, height=3, width=48, font=FONT_S)
        self.params_box.insert("1.0", "amount:money,date:date,note:text")
        self.params_box.grid(row=2, column=1, sticky="w", pady=(8, 0))

        tk.Label(grid, text="借贷腿（JSON）", bg=PANEL, font=FONT_S).grid(
            row=3, column=0, sticky="nw", pady=(8, 0))
        self.legs_box = tk.Text(grid, height=8, width=48, font=FONT_S)
        self.legs_box.insert("1.0", json.dumps([
            {"sub": "1002", "side": "D", "expr": "amount"},
            {"sub": "1122", "side": "C", "expr": "amount"},
        ], ensure_ascii=False, indent=1))
        self.legs_box.grid(row=3, column=1, sticky="w", pady=(8, 0))

        self.msg_var = tk.StringVar(value="")
        tk.Label(grid, textvariable=self.msg_var, bg=PANEL, font=FONT_S,
                 fg=RED).grid(row=4, column=0, columnspan=2, sticky="w", pady=6)
        btns = tk.Frame(grid, bg=PANEL)
        btns.grid(row=5, column=0, columnspan=2, sticky="e")
        tk.Button(btns, text="取消", font=FONT_S, command=self.destroy).pack(side="left")
        tk.Button(btns, text="保存", font=FONT_S, bg=BLUE, fg="white",
                  command=self._save).pack(side="left", padx=6)

    def _save(self):
        code = self.code_var.get().strip()
        name = self.name_var.get().strip() or code
        params = {}
        for chunk in self.params_box.get("1.0", "end").replace("\n", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" not in chunk:
                self.msg_var.set(f"参数格式应为 name:kind — {chunk}")
                return
            k, v = [x.strip() for x in chunk.split(":", 1)]
            params[k] = v
        try:
            legs = json.loads(self.legs_box.get("1.0", "end"))
        except Exception as exc:
            self.msg_var.set(f"借贷腿不是合法 JSON：{exc}")
            return
        try:
            self.ctl.register_custom(code, name, params, legs)
        except TemplateError as exc:
            self.msg_var.set(str(exc))
            return
        if self.on_save:
            self.on_save(code)
        self.destroy()
