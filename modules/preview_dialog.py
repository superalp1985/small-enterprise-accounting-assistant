#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
preview_dialog.py - 票据预览确认对话框
提供OCR结果预览、模糊引导、强制确认功能
"""

import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from pathlib import Path
from typing import List, Dict, Optional
from datetime import datetime
import json

from invoice_validation import validate_entry_pair
from tax_engine import _decimal_money

BG = "#F0F0F0"
BLUE = "#0078D4"
DARK = "#003087"
WHITE = "#FFFFFF"
GREEN = "#107C10"
RED = "#D83B01"
YELLOW = "#FFF4CE"
GRAY = "#D0D0D0"
ORANGE = "#E67E22"

FONT = ("微软雅黑", 10)
FONT_B = ("微软雅黑", 10, "bold")
FONT_T = ("微软雅黑", 14, "bold")
FONT_S = ("微软雅黑", 9)

def make_btn(parent, text, cmd, color=BLUE, width=12):
    return tk.Button(parent, text=text, command=cmd,
                     bg=color, fg=WHITE, font=FONT_B,
                     relief="flat", padx=8, pady=4,
                     activebackground=DARK, activeforeground=WHITE,
                     cursor="hand2", width=width)

class InvoicePreviewDialog:
    """票据预览确认对话框"""

    def __init__(
        self,
        parent,
        invoice_data: Dict,
        vocab: List[Dict],
        confirm_label: str = "确认入账",
        title: str = "票据信息确认",
    ):
        self.parent = parent
        self.invoice_data = invoice_data
        self.vocab = vocab
        self.confirmed_data = {}
        self.editing = False
        self.field_entries = {}
        self.confirm_label = confirm_label
        self.title = title
        self.subject_options = list(
            invoice_data.get("subject_options")
            or [row.get("subject", "") for row in vocab if row.get("subject")]
        )
        self.revenue_codes = invoice_data.get("revenue_codes")

        self._build_ui()

    def _build_ui(self):
        """构建UI"""
        self.dlg = tk.Toplevel(self.parent)
        self.dlg.title(self.title)
        self.dlg.configure(bg=BG)
        self.dlg.grab_set()
        self.dlg.geometry("1040x710")
        self.dlg.minsize(950, 650)

        # 标题
        tk.Label(self.dlg, text="请确认票据识别信息", font=FONT_T, bg=BG, fg=BLUE).pack(
            pady=(14, 8), padx=20)

        # 内容区域
        content = tk.Frame(self.dlg, bg=BG)
        content.pack(fill="both", expand=True, padx=20, pady=0)

        # 左侧：识别结果
        left = tk.Frame(content, bg=WHITE, relief="solid", bd=1)
        left.pack(side="left", fill="both", expand=True, padx=(0, 8))

        tk.Label(left, text="OCR识别结果", font=FONT_B, bg=BG, fg=DARK).pack(
            pady=(8, 4), padx=12)

        # 识别字段
        self.fields = {
            "file_name": tk.StringVar(value=self.invoice_data.get("file_name", "")),
            "invoice_code": tk.StringVar(value=self.invoice_data.get("invoice_code", "")),
            "invoice_no": tk.StringVar(value=self.invoice_data.get("invoice_no", "")),
            "original_invoice_no": tk.StringVar(
                value=self.invoice_data.get("original_invoice_no", "")
            ),
            "invoice_date": tk.StringVar(value=self.invoice_data.get("invoice_date", "")),
            "amount": tk.StringVar(value=str(
                self.invoice_data.get("total_amount", self.invoice_data.get("amount", 0))
            )),
            "tax_amount": tk.StringVar(value=str(self.invoice_data.get("tax_amount", 0))),
            "seller": tk.StringVar(value=self.invoice_data.get("seller", "")),
            "buyer": tk.StringVar(value=self.invoice_data.get("buyer", ""))
        }

        field_labels = {
            "file_name": "文件名",
            "invoice_code": "发票代码",
            "invoice_no": "发票号码",
            "original_invoice_no": "原蓝字发票号码",
            "invoice_date": "开票日期",
            "amount": "价税合计（元）",
            "tax_amount": "税额（元）",
            "seller": "销售方",
            "buyer": "购买方"
        }

        for key, label in field_labels.items():
            row = tk.Frame(left, bg=WHITE)
            row.pack(fill="x", padx=12, pady=4)
            tk.Label(row, text=label, font=FONT, bg=WHITE, width=12, anchor="e").pack(side="left", padx=(0, 12))
            entry = tk.Entry(row, textvariable=self.fields[key], font=FONT, width=35,
                             state="readonly", readonlybackground="#F7F7F7")
            entry.pack(side="left", fill="x", expand=True, padx=(0, 12))
            self.field_entries[key] = entry
            entry.bind("<KeyRelease>", lambda _event: self._refresh_entry_preview())

        # 置信度显示
        confidence_label = str(
            self.invoice_data.get("confidence_label")
            or "字段识别置信度（不代表科目准确率）"
        )
        self.confidence_var = tk.StringVar(value=f"{confidence_label}：--")
        if "confidence" in self.invoice_data:
            conf = self.invoice_data["confidence"] * 100
            self.confidence_var.set(f"{confidence_label}：{conf:.1f}%")

        # 置信度颜色
        conf_value = self.invoice_data.get("confidence", 0)
        conf_color = GREEN if conf_value >= 0.8 else (ORANGE if conf_value >= 0.5 else RED)
        self.confidence_label = tk.Label(left, textvariable=self.confidence_var,
                                          font=FONT_B, bg=WHITE, fg=conf_color)
        self.confidence_label.pack(pady=(8, 4), padx=12)

        # 警告提示
        warning_text = "⚠ 请仔细核对识别结果，所有信息必须正确确认"
        tk.Label(left, text=warning_text, font=FONT_S, bg="#FFF3CD", fg="#856404",
                 pady=4).pack(fill="x", padx=12, pady=(0, 8))

        # 右侧：科目选择
        right = tk.Frame(content, bg=WHITE, relief="solid", bd=1)
        right.pack(side="right", fill="both", expand=True, padx=(8, 0))

        tk.Label(right, text="科目选择", font=FONT_B, bg=BG, fg=DARK).pack(
            pady=(8, 4), padx=12)

        # 摘要输入
        tk.Label(right, text="业务摘要", font=FONT_B, bg=WHITE).pack(anchor="w", padx=12, pady=(8, 0))
        self.desc_var = tk.StringVar(value=self.invoice_data.get("description", ""))
        tk.Entry(right, textvariable=self.desc_var, font=FONT, width=35).pack(
            padx=12, pady=(0, 8))

        # 科目匹配结果
        tk.Label(right, text="智能匹配科目", font=FONT_B, bg=WHITE).pack(anchor="w", padx=12, pady=(8, 0))

        self.match_result_var = tk.StringVar(value=self.invoice_data.get("matched_subject", ""))
        self.match_combo = ttk.Combobox(right, textvariable=self.match_result_var,
                                    values=self.subject_options, font=FONT,
                                    width=35, state="readonly")
        self.match_combo.pack(padx=12, pady=(0, 8))
        self.match_combo.bind("<<ComboboxSelected>>", self._on_subject_changed)

        # 匹配提示
        self.match_hint_var = tk.StringVar(value="点击「重新匹配」可智能匹配科目")
        self.match_hint_label = tk.Label(right, textvariable=self.match_hint_var, font=FONT_S, bg=WHITE,
                                          fg="#666")
        self.match_hint_label.pack(anchor="w", padx=12, pady=(0, 4))

        tk.Label(right, text="对方科目", font=FONT_B, bg=WHITE).pack(
            anchor="w", padx=12, pady=(4, 0)
        )
        self.counter_subject_var = tk.StringVar(
            value=self.invoice_data.get("counter_subject", "")
        )
        self.counter_combo = ttk.Combobox(
            right, textvariable=self.counter_subject_var,
            values=self.subject_options, font=FONT, width=35, state="readonly",
        )
        self.counter_combo.pack(padx=12, pady=(0, 6))
        self.counter_combo.bind("<<ComboboxSelected>>", self._on_subject_changed)

        direction_row = tk.Frame(right, bg=WHITE)
        direction_row.pack(fill="x", padx=12, pady=(2, 6))
        tk.Label(direction_row, text="票据方向", font=FONT_B, bg=WHITE).pack(side="left")
        self.invoice_type_var = tk.StringVar(
            value=self.invoice_data.get("invoice_type", "进项")
        )
        self.invoice_type_combo = ttk.Combobox(
            direction_row, textvariable=self.invoice_type_var,
            values=["进项", "销项"], font=FONT, width=7, state="readonly",
        )
        self.invoice_type_combo.pack(side="left", padx=(8, 16))
        self.invoice_type_combo.bind(
            "<<ComboboxSelected>>", self._sync_direction_from_type
        )
        tk.Label(direction_row, text="借贷方向", font=FONT_B, bg=WHITE).pack(side="left")
        self.direction_var = tk.StringVar(
            value=self.invoice_data.get("direction", "")
        )
        self.direction_combo = ttk.Combobox(
            direction_row, textvariable=self.direction_var,
            values=["借方", "贷方"], font=FONT, width=7, state="readonly",
        )
        self.direction_combo.pack(side="left", padx=(8, 0))
        self.direction_combo.bind(
            "<<ComboboxSelected>>", self._sync_type_from_direction
        )

        self.entry_preview_var = tk.StringVar(value="")
        tk.Label(
            right, textvariable=self.entry_preview_var, font=FONT_S,
            bg="#EAF4FB", fg=DARK, justify="left", anchor="w", wraplength=410,
        ).pack(fill="x", padx=12, pady=(0, 6))

        # 区分规则显示
        tk.Label(right, text="区分规则", font=FONT_B, bg=BG, fg=DARK).pack(anchor="w", padx=12, pady=(8, 4))

        self.distinction_text = tk.Text(right, font=FONT_S, width=40, height=8,
                                       wrap="word", relief="solid", bd=1, bg=WHITE)
        self.distinction_text.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        self.distinction_text.configure(state="disabled")

        self._show_distinction_rule()
        self._refresh_entry_preview()

        # 法律依据
        tk.Label(right, text="法律依据", font=FONT_B, bg=BG, fg=DARK).pack(anchor="w", padx=12, pady=(8, 4))

        self.law_var = tk.StringVar(
            value=self.invoice_data.get("law", "点击「查看依据」查看")
        )
        tk.Entry(right, textvariable=self.law_var, font=FONT_S, width=35, state="readonly",
               relief="flat", bg="#E8E8E8").pack(padx=12, pady=(0, 8))

        # 确认按钮区
        btn_row = tk.Frame(self.dlg, bg=BG)
        btn_row.pack(fill="x", padx=20, pady=(12, 16))

        re_match_btn = make_btn(btn_row, "重新匹配", self._re_match, BLUE, 12)
        re_match_btn.pack(side="left", padx=4)
        re_match_btn.configure(state="disabled")
        make_btn(btn_row, "查看依据", self._view_law, BLUE, 12).pack(side="left", padx=4)
        self.edit_button = make_btn(btn_row, "修改信息", self._edit_fields, ORANGE, 12)
        self.edit_button.pack(side="left", padx=4)
        make_btn(btn_row, self.confirm_label, self._confirm, GREEN, 12).pack(side="right", padx=4)
        make_btn(btn_row, "✗ 取消", self.dlg.destroy, RED, 10).pack(side="right", padx=4)

        self.parent.update_idletasks()

    def _on_subject_changed(self, _event=None):
        self._show_distinction_rule()
        self._refresh_entry_preview()

    def _sync_direction_from_type(self, _event=None):
        invoice_type = self.invoice_type_var.get().strip()
        if invoice_type == "销项":
            self.direction_var.set("贷方")
        elif invoice_type == "进项":
            self.direction_var.set("借方")
        self._refresh_entry_preview()

    def _sync_type_from_direction(self, _event=None):
        direction = self.direction_var.get().strip()
        if direction == "贷方":
            self.invoice_type_var.set("销项")
        elif direction == "借方":
            self.invoice_type_var.set("进项")
        self._refresh_entry_preview()

    def _refresh_entry_preview(self):
        if not hasattr(self, "entry_preview_var"):
            return
        try:
            total_decimal = _decimal_money(self.fields["amount"].get() or 0) or 0
            tax_decimal = _decimal_money(self.fields["tax_amount"].get() or 0) or 0
            total, tax = float(total_decimal), float(tax_decimal)
        except ValueError:
            self.entry_preview_var.set("金额或税额格式未完成，无法生成分录预览")
            return
        if total_decimal <= 0 or tax_decimal < 0 or tax_decimal > total_decimal:
            self.entry_preview_var.set("金额必须大于0，税额不能超过价税合计")
            return
        subject = self.match_result_var.get().strip() or "未选择科目"
        counter = self.counter_subject_var.get().strip() or "未选择对方科目"
        invoice_type = self.invoice_type_var.get().strip()
        direction = self.direction_var.get().strip()
        is_red = self.invoice_data.get("document_type") == "红字发票"
        effective_direction = direction
        if is_red:
            effective_direction = "贷方" if direction == "借方" else "借方"
        if invoice_type == "销项" and tax > 0:
            net = round(max(0.0, total - tax), 2)
            if effective_direction == "贷方":
                lines = [
                    f"借：{counter}  ¥{total:,.2f}",
                    f"贷：{subject}  ¥{net:,.2f}",
                    f"贷：2221 应交税费-应交增值税  ¥{tax:,.2f}",
                ]
            else:
                lines = [
                    f"借：{subject}  ¥{net:,.2f}",
                    f"借：2221 应交税费-应交增值税  ¥{tax:,.2f}",
                    f"贷：{counter}  ¥{total:,.2f}",
                ]
        elif effective_direction == "借方":
            lines = [
                f"借：{subject}  ¥{total:,.2f}",
                f"贷：{counter}  ¥{total:,.2f}",
            ]
        else:
            lines = [
                f"借：{counter}  ¥{total:,.2f}",
                f"贷：{subject}  ¥{total:,.2f}",
            ]
        red_note = "（红字自动反向）" if is_red else ""
        self.entry_preview_var.set(
            f"{invoice_type} / {direction}{red_note} 完整分录预览\n"
            + "\n".join(lines)
        )

    def _show_distinction_rule(self):
        """显示区分规则"""
        subject = self.match_result_var.get()
        self.distinction_text.configure(state="normal")
        self.distinction_text.delete("1.0", "end")
        if not subject:
            self.distinction_text.insert("1.0", "请先选择科目")
            self.distinction_text.configure(state="disabled")
            return

        record = next((r for r in self.vocab if r.get("subject") == subject), None)
        if record:
            rule = record.get("distinction_rule", "")
            self.distinction_text.insert("1.0", rule or "暂无区分规则")
            if hasattr(self, "law_var"):
                self.law_var.set(record.get("law") or "暂无具体条款")
        else:
            self.distinction_text.insert("1.0", "未找到该科目的规则记录")
            if hasattr(self, "law_var"):
                self.law_var.set("未找到该科目的法律依据")
        self.distinction_text.configure(state="disabled")

    def _re_match(self):
        """重新匹配"""
        messagebox.showinfo("提示", "请在主界面选中该票据后使用「重新匹配」按钮")

    def _view_law(self):
        """查看法律依据"""
        subject = self.match_result_var.get()
        if not subject:
            messagebox.showwarning("提示", "请先选择科目")
            return

        record = next((r for r in self.vocab if r.get("subject") == subject), None)
        if record:
            law = record.get("law", "")

            d = tk.Toplevel(self.dlg)
            d.title("法律依据")
            d.configure(bg=BG)
            d.grab_set()

            tk.Label(d, text=f"科目：{subject}", font=FONT_B, bg=BG, fg=DARK).pack(
                pady=(14, 8), padx=20)

            text_area = tk.Text(d, font=FONT_S, width=60, height=15, wrap="word",
                              relief="solid", bd=1, bg=WHITE)
            text_area.pack(fill="both", expand=True, padx=20, pady=(0, 12))
            text_area.insert("1.0", law or "暂无具体条款")
            text_area.configure(state="disabled")

            make_btn(d, "关闭", d.destroy, width=8).pack(pady=(0, 12))

            x = self.dlg.winfo_rootx() + (self.dlg.winfo_width() - d.winfo_width()) // 2
            y = self.dlg.winfo_rooty() + 100
            d.geometry(f"+{x}+{y}")

    def _edit_fields(self):
        """修改字段"""
        self.editing = not self.editing
        for key, entry in self.field_entries.items():
            if key == "file_name":
                entry.configure(state="readonly")
            else:
                entry.configure(state="normal" if self.editing else "readonly")
        self.edit_button.configure(text="锁定信息" if self.editing else "修改信息")
        if self.editing:
            self.field_entries["invoice_no"].focus_set()

    def _confirm(self):
        """确认入账"""
        # 验证必填字段
        subject = self.match_result_var.get().strip()
        counter_subject = self.counter_subject_var.get().strip()
        invoice_type = self.invoice_type_var.get().strip()
        direction = self.direction_var.get().strip()
        desc = self.desc_var.get().strip()
        amount_str = self.fields["amount"].get().strip()
        tax_amount_str = self.fields["tax_amount"].get().strip() or "0"
        invoice_date = self.fields["invoice_date"].get().strip()

        pair_errors = validate_entry_pair(
            subject, counter_subject, invoice_type, direction,
            revenue_codes=self.revenue_codes,
        )
        if pair_errors:
            messagebox.showwarning("复核信息有误", "\n".join(pair_errors))
            return

        if not desc:
            messagebox.showwarning("提示", "必须填写业务摘要")
            return

        if not amount_str:
            messagebox.showwarning("提示", "必须填写金额")
            return

        try:
            amount_decimal = _decimal_money(amount_str)
            if amount_decimal is None:
                raise ValueError("empty")
        except ValueError:
            messagebox.showerror("错误", "金额格式不正确")
            return
        if amount_decimal <= 0:
            messagebox.showerror("错误", "金额必须大于0")
            return
        try:
            tax_decimal = _decimal_money(tax_amount_str)
            if tax_decimal is None:
                raise ValueError("empty")
        except ValueError:
            messagebox.showerror("错误", "税额格式不正确")
            return
        if tax_decimal < 0 or tax_decimal > amount_decimal:
            messagebox.showerror("错误", "税额应大于等于0，且不能超过价税合计")
            return
        if invoice_type == "销项" and tax_decimal > 0 and tax_decimal >= amount_decimal:
            messagebox.showerror("错误", "销项票税额不能等于或超过价税合计")
            return
        amount = float(amount_decimal)
        tax_amount = float(tax_decimal)
        try:
            datetime.strptime(invoice_date, "%Y-%m-%d")
        except ValueError:
            messagebox.showerror("错误", "开票日期请填写为 YYYY-MM-DD，例如 2026-07-29")
            return

        # 收集确认数据
        self.confirmed_data = {
            "file_name": self.fields["file_name"].get(),
            "invoice_code": self.fields["invoice_code"].get().strip(),
            "invoice_no": self.fields["invoice_no"].get(),
            "original_invoice_no": self.fields["original_invoice_no"].get().strip(),
            "invoice_date": invoice_date,
            "amount": amount,
            "total_amount": amount,
            "tax_amount": tax_amount,
            "net_amount": float(amount_decimal - tax_decimal),
            "seller": self.fields["seller"].get(),
            "buyer": self.fields["buyer"].get(),
            "subject": subject,
            "counter_subject": counter_subject,
            "invoice_type": invoice_type,
            "direction": direction,
            "description": desc,
            "original_data": self.invoice_data
        }

        self.dlg.destroy()

    def show(self) -> Optional[Dict]:
        """显示对话框，返回确认数据"""
        self.dlg.wait_window()
        return self.confirmed_data if self.confirmed_data else None

def show_invoice_preview(
    parent,
    invoice_data: Dict,
    vocab: List[Dict],
    confirm_label: str = "确认入账",
    title: str = "票据信息确认",
) -> Optional[Dict]:
    """显示票据预览确认对话框"""
    dialog = InvoicePreviewDialog(
        parent,
        invoice_data,
        vocab,
        confirm_label=confirm_label,
        title=title,
    )
    return dialog.show()
