#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloud-assisted policy, legal-reference and vocabulary update center."""
from __future__ import annotations

import json
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from cloud_updates import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    CloudUpdateError,
    CloudUpdateStore,
    check_cloud_api,
    create_candidate,
    extract_update_source,
)
from modules.loading_dialog import ApproxProgressDialog


BG = "#F4F6F8"
PANEL = "#FFFFFF"
BLUE = "#0078D4"
DARK = "#173B57"
WHITE = "#FFFFFF"
GREEN = "#107C10"
RED = "#C94C4C"
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_S = ("Microsoft YaHei UI", 9)
KIND_LABELS = {
    "policy": "政策规则",
    "law": "法律法规",
    "vocabulary": "语义词条",
}


class CloudUpdateModule(tk.Frame):
    def __init__(
        self,
        parent,
        config,
        store,
        bridge,
        *,
        operator: str = "",
        on_vocabulary_updated=None,
        on_policy_updated=None,
    ):
        super().__init__(parent, bg=BG)
        self.config = config
        self.store = store
        self.bridge = bridge
        self.operator = str(operator or "").strip() or "当前用户"
        self.on_vocabulary_updated = on_vocabulary_updated
        self.on_policy_updated = on_policy_updated
        self.vocab_path = Path(
            getattr(config, "vocab_path", Path(__file__).parents[1] / "vocab_library_small_enterprise.json")
        )
        self.updates = CloudUpdateStore(
            bridge.ledger,
            vocab_path=self.vocab_path,
            finance_store=store,
        )
        self.source_meta = None
        self._build_ui()
        self._refresh_candidates()

    def _build_ui(self):
        title = tk.Frame(self, bg=DARK, height=54)
        title.pack(fill="x")
        tk.Label(
            title, text="  云端更新中心", font=("Microsoft YaHei UI", 15, "bold"),
            bg=DARK, fg=WHITE,
        ).pack(side="left", pady=10)
        tk.Label(
            title,
            text="云端只提建议 · 本机强校验 · 用户确认后生效 · 全程审计可回滚",
            font=FONT_S, bg=DARK, fg="#BFDCEB",
        ).pack(side="left", padx=14)

        api = tk.LabelFrame(
            self, text=" 云端 API ", bg=BG, font=FONT_B,
            padx=8, pady=6,
        )
        api.pack(fill="x", padx=10, pady=(8, 4))
        self.base_var = tk.StringVar(value=os.environ.get(
            "ACCOUNTINGDEMO_CLOUD_BASE_URL", DEFAULT_BASE_URL
        ))
        self.model_var = tk.StringVar(value=os.environ.get(
            "ACCOUNTINGDEMO_CLOUD_MODEL", DEFAULT_MODEL
        ))
        self.api_key_var = tk.StringVar(value=os.environ.get(
            "ACCOUNTINGDEMO_CLOUD_API_KEY", ""
        ))
        tk.Label(api, text="API 地址", bg=BG, font=FONT_S).pack(side="left")
        tk.Entry(api, textvariable=self.base_var, width=34).pack(
            side="left", padx=(4, 12)
        )
        tk.Label(api, text="模型", bg=BG, font=FONT_S).pack(side="left")
        tk.Entry(api, textvariable=self.model_var, width=20).pack(
            side="left", padx=(4, 12)
        )
        tk.Label(api, text="API Key", bg=BG, font=FONT_S).pack(side="left")
        tk.Entry(api, textvariable=self.api_key_var, show="*", width=30).pack(
            side="left", padx=(4, 12)
        )
        ttk.Button(api, text="连接检查", command=self._check_api).pack(
            side="right", padx=4
        )

        body = tk.PanedWindow(
            self, orient="horizontal", sashwidth=7, bg="#C5CCD4",
            bd=0, showhandle=False,
        )
        body.pack(fill="both", expand=True, padx=10, pady=(4, 6))

        left = tk.Frame(body, bg=BG)
        right = tk.Frame(body, bg=BG)
        body.add(left, minsize=590, stretch="always")
        body.add(right, minsize=500, stretch="always")

        form = tk.LabelFrame(left, text=" 提出更新请求 ", bg=PANEL, font=FONT_B)
        form.pack(fill="both", expand=True, pady=(0, 6))
        kind_row = tk.Frame(form, bg=PANEL)
        kind_row.pack(fill="x", padx=10, pady=8)
        self.kind_var = tk.StringVar(value="policy")
        for kind in ("policy", "law", "vocabulary"):
            tk.Radiobutton(
                kind_row, text=KIND_LABELS[kind], value=kind,
                variable=self.kind_var, bg=PANEL, font=FONT,
            ).pack(side="left", padx=(0, 18))
        upload_row = tk.Frame(form, bg=PANEL)
        upload_row.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Button(
            upload_row, text="上传官方原文文件", command=self._choose_file
        ).pack(side="left")
        self.source_file_var = tk.StringVar(value="未选择文件，可直接在下方输入或粘贴原文")
        tk.Label(
            upload_row, textvariable=self.source_file_var, bg=PANEL, font=FONT_S,
            fg="#536273", anchor="w",
        ).pack(side="left", fill="x", expand=True, padx=10)
        ttk.Button(
            upload_row, text="清除输入", command=self._clear_source
        ).pack(side="right")

        tk.Label(
            form, text="官方政策 / 法规原文，或要补充的业务表达",
            bg=PANEL, font=FONT_B, anchor="w",
        ).pack(fill="x", padx=10)
        text_wrap = tk.Frame(form, bg=PANEL)
        text_wrap.pack(fill="both", expand=True, padx=10, pady=6)
        self.source_text = tk.Text(
            text_wrap, wrap="word", font=FONT, height=16, undo=True,
        )
        self.source_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(
            text_wrap, orient="vertical", command=self.source_text.yview
        )
        scroll.pack(side="right", fill="y")
        self.source_text.configure(yscrollcommand=scroll.set)
        self.source_text.insert(
            "1.0",
            "示例：将财政部/税务总局公告原文、法律法规全文或相关政策文件粘贴到这里。\n\n",
        )
        action = tk.Frame(form, bg=PANEL)
        action.pack(fill="x", padx=10, pady=(0, 10))
        self.request_btn = tk.Button(
            action, text="请求云端生成建议", command=self._request,
            font=FONT_B, bg=BLUE, fg=WHITE, relief="flat",
            padx=18, pady=8, cursor="hand2",
        )
        self.request_btn.pack(side="left")
        tk.Label(
            action,
            text="上传文件只在本机提取文字；确认后才应用",
            bg=PANEL, fg="#637181", font=FONT_S,
        ).pack(side="left", padx=12)

        middle = tk.LabelFrame(left, text=" 候选详情与差异 ", bg=PANEL, font=FONT_B)
        middle.pack(fill="both", expand=True)
        self.detail_text = tk.Text(
            middle, font=("Consolas", 9), wrap="word", height=9,
            bg="#FAFCFD", fg="#243443",
        )
        self.detail_text.pack(fill="both", expand=True, padx=8, pady=8)

        candidates = tk.LabelFrame(right, text=" 更新候选 ", bg=PANEL, font=FONT_B)
        candidates.pack(fill="both", expand=True, pady=(0, 6))
        columns = ("id", "kind", "state", "title")
        self.tree = ttk.Treeview(
            candidates, columns=columns, show="headings", height=14,
        )
        for col, label, width in (
            ("id", "编号", 135),
            ("kind", "类型", 85),
            ("state", "状态", 85),
            ("title", "建议标题", 280),
        ):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        scrollbar = ttk.Scrollbar(candidates, orient="vertical", command=self.tree.yview)
        scrollbar.pack(side="right", fill="y", padx=(0, 8), pady=8)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self._show_selected)

        actions = tk.Frame(right, bg=PANEL, bd=1, relief="solid")
        actions.pack(fill="x")
        for text, command, color in (
            ("刷新", self._refresh_candidates, "#E5EAF0"),
            ("确认应用", self._confirm, GREEN),
            ("驳回", self._reject, RED),
            ("回滚已应用", self._rollback, "#8A5A00"),
        ):
            tk.Button(
                actions, text=text, command=command, bg=color,
                fg=DARK if color == "#E5EAF0" else WHITE,
                relief="flat", padx=14, pady=8, cursor="hand2",
            ).pack(side="left", padx=6, pady=8)

        self.status_var = tk.StringVar(
            value="云端 API 仅生成候选；本机校验、用户确认后才更新政策、法律依据或词库。"
        )
        tk.Label(
            self, textvariable=self.status_var, bg="#E8EDF2",
            fg="#314150", anchor="w", font=FONT_S, padx=10, pady=6,
        ).pack(fill="x")

    def _api_values(self):
        return {
            "base_url": self.base_var.get().strip() or DEFAULT_BASE_URL,
            "model": self.model_var.get().strip() or DEFAULT_MODEL,
            "api_key": self.api_key_var.get().strip(),
        }

    def _check_api(self):
        values = self._api_values()
        self.status_var.set("正在检查云端 API...")
        self._run_background(
            lambda: check_cloud_api(
                values["base_url"], api_key=values["api_key"]
            ),
            self._finish_check,
        )

    def _finish_check(self, result: dict):
        if result.get("ok"):
            models = result.get("models") or []
            self.status_var.set(
                f"云端 API 在线 | 可用模型 {len(models)} 个"
                + (f" | 当前模型已列出" if self.model_var.get() in models else "")
            )
        else:
            self.status_var.set(f"云端 API 不可用：{result.get('error', '未知错误')}")
            messagebox.showerror("云端 API", self.status_var.get(), parent=self)

    def _choose_file(self):
        selected = filedialog.askopenfilename(
            parent=self,
            title="选择官方政策、法规或业务资料",
            filetypes=[
                ("支持的文件", "*.txt *.md *.pdf *.docx *.xlsx *.csv *.json *.xml"),
                ("PDF", "*.pdf"),
                ("Word", "*.docx"),
                ("Excel", "*.xlsx"),
                ("文本", "*.txt *.md *.csv *.json *.xml"),
                ("全部文件", "*.*"),
            ],
        )
        if not selected:
            return
        try:
            result = extract_update_source(selected)
        except Exception as exc:
            messagebox.showerror("文件读取失败", str(exc), parent=self)
            return
        self.source_meta = result
        self.source_text.delete("1.0", "end")
        self.source_text.insert("1.0", result["text"])
        self.source_file_var.set(
            f"{result['name']} | {result['size']:,} 字节 | SHA-256 {result['sha256'][:12]}…"
        )
        self.status_var.set(
            f"已在本地提取文件正文：{result['name']}（{len(result['text']):,} 字）"
        )

    def _clear_source(self):
        self.source_meta = None
        self.source_text.delete("1.0", "end")
        self.source_file_var.set("未选择文件，可直接在下方输入或粘贴原文")
        self.status_var.set("输入已清除")

    def _request(self):
        kind = self.kind_var.get()
        text = self.source_text.get("1.0", "end").strip()
        if len(text) < 20:
            messagebox.showinfo(
                "输入内容不足",
                "请先上传文件，或输入至少一段正式政策、法规、业务规则原文。",
                parent=self,
            )
            return
        values = self._api_values()
        self.request_btn.configure(state="disabled")
        dialog = ApproxProgressDialog(
            self.winfo_toplevel(),
            "正在请求云端生成候选",
            [
                "上传已确认文本到云端 API",
                "等待模型分析现行规则与差异",
                "执行本机字段、文号、日期和官方来源校验",
                "保存候选并写入审计链",
            ],
            expected_seconds=8.0,
        )

        def worker():
            try:
                candidate = create_candidate(
                    self.updates,
                    kind,
                    source_text=text,
                    model=values["model"],
                    base_url=values["base_url"],
                    api_key=values["api_key"],
                    source="cloud-api",
                )
            except Exception as exc:
                return None, str(exc)
            return candidate, None

        self._run_background(
            worker,
            lambda result: self._finish_request(dialog, result[0], result[1]),
        )

    def _run_background(self, worker, callback):
        results = queue.Queue(maxsize=1)

        def target():
            try:
                results.put(("ok", worker()))
            except Exception as exc:
                results.put(("error", exc))

        def poll():
            try:
                status, value = results.get_nowait()
            except queue.Empty:
                self.after(70, poll)
                return
            if status == "error":
                callback(value)
            else:
                callback(value)

        threading.Thread(target=target, daemon=True).start()
        self.after(70, poll)

    def _finish_request(self, dialog, candidate, error):
        self.request_btn.configure(state="normal")
        if error:
            dialog.fail(
                "候选未通过校验",
                callback=lambda: messagebox.showerror(
                    "云端更新", error, parent=self
                ),
            )
            self.status_var.set(f"候选失败：{error}")
            return
        dialog.complete(
            "候选已生成，等待人工确认",
            callback=lambda: self._select_candidate(candidate["id"]),
        )
        self.status_var.set(
            f"已生成 {KIND_LABELS.get(candidate['kind'], candidate['kind'])} 候选 "
            f"{candidate['id']}，尚未应用。"
        )

    def _refresh_candidates(self):
        if not hasattr(self, "tree"):
            return
        selected = self._selected_id()
        self.tree.delete(*self.tree.get_children())
        for row in self.updates.list(state=None):
            self.tree.insert(
                "", "end", iid=row["id"],
                values=(
                    row["id"],
                    KIND_LABELS.get(row["kind"], row["kind"]),
                    row["state"],
                    row["title"],
                ),
            )
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        elif self.tree.get_children():
            first = self.tree.get_children()[0]
            self.tree.selection_set(first)
            self.tree.see(first)
        if self.tree.get_children():
            self._show_selected()
        else:
            self.detail_text.delete("1.0", "end")
            self.detail_text.insert("end", "暂无云端更新候选。")

    def _selected_id(self):
        if not hasattr(self, "tree"):
            return ""
        selection = self.tree.selection()
        return selection[0] if selection else ""

    def _select_candidate(self, candidate_id):
        self._refresh_candidates()
        if self.tree.exists(candidate_id):
            self.tree.selection_set(candidate_id)
            self.tree.see(candidate_id)
            self._show_selected()

    def _show_selected(self, _event=None):
        cid = self._selected_id()
        if not cid:
            return
        row = self.updates.get(cid)
        payload = {
            "编号": row["id"],
            "类型": KIND_LABELS.get(row["kind"], row["kind"]),
            "状态": row["state"],
            "标题": row["title"],
            "摘要": row["summary"],
            "模型": row.get("model") or "",
            "差异预览": row["diff"],
            "依据": row["evidence"],
            "确认人": row.get("decided_by") or "",
            "原因": row.get("reason") or "",
        }
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert(
            "end", json.dumps(payload, ensure_ascii=False, indent=2)
        )

    def _require_selected(self):
        cid = self._selected_id()
        if not cid:
            messagebox.showinfo("云端更新", "请先选择一条候选。", parent=self)
            return None, None
        return cid, self.updates.get(cid)

    def _confirm(self):
        cid, row = self._require_selected()
        if not row:
            return
        if row["state"] != "PENDING":
            messagebox.showinfo("云端更新", "只有待确认候选可以应用。", parent=self)
            return
        if not messagebox.askyesno(
            "确认应用更新",
            f"即将应用：{row['title']}\n类型：{KIND_LABELS[row['kind']]}\n\n"
            "系统会先做本机校验，再更新对应政策规则、法律依据或词库，并写入审计链。",
            parent=self,
        ):
            return
        try:
            result = self.updates.confirm(cid, actor=self.operator)
            if result["kind"] in {"policy", "law"}:
                self.bridge.publish_ledger_change()
                if self.on_policy_updated is not None:
                    self.on_policy_updated(result)
            elif result["kind"] == "vocabulary":
                if self.on_vocabulary_updated is not None:
                    self.on_vocabulary_updated(result)
            self.status_var.set(f"已应用 {cid}：{row['title']}")
            self._refresh_candidates()
            self._select_candidate(cid)
        except Exception as exc:
            messagebox.showerror("应用失败", str(exc), parent=self)

    def _reject(self):
        cid, row = self._require_selected()
        if not row:
            return
        reason = simpledialog.askstring(
            "驳回候选", "请输入驳回原因：", parent=self,
            initialvalue="依据或差异不符合当前口径",
        )
        if reason is None:
            return
        try:
            self.updates.reject(cid, actor=self.operator, reason=reason)
            self.status_var.set(f"已驳回 {cid}")
            self._refresh_candidates()
            self._select_candidate(cid)
        except Exception as exc:
            messagebox.showerror("驳回失败", str(exc), parent=self)

    def _rollback(self):
        cid, row = self._require_selected()
        if not row:
            return
        if row["state"] != "APPLIED":
            messagebox.showinfo("云端更新", "只有已应用候选可以回滚。", parent=self)
            return
        if not messagebox.askyesno(
            "确认回滚",
            f"将回滚：{row['title']}\n回滚同样写入审计链。",
            parent=self,
        ):
            return
        try:
            result = self.updates.rollback(cid, actor=self.operator)
            if result["kind"] in {"policy", "law"}:
                self.bridge.publish_ledger_change()
                if self.on_policy_updated is not None:
                    self.on_policy_updated(result)
            elif result["kind"] == "vocabulary" and self.on_vocabulary_updated:
                self.on_vocabulary_updated(result)
            self.status_var.set(f"已回滚 {cid}")
            self._refresh_candidates()
            self._select_candidate(cid)
        except Exception as exc:
            messagebox.showerror("回滚失败", str(exc), parent=self)
