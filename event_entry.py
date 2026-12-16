"""event_entry.py — 事件录入控制器（M3.5，无 GUI 依赖，可单测）。

把 94 类内置事件（+ 自定义事件）变成一张**能填的表单**：

- `field_specs(code)`  按模板参数生成字段（标签 / 类型 / 必填 / 默认值 / 可选值）
- `validate(code, p)`  逐字段校验，返回 {字段: 中文错误}
- `preview(code, p)`   借贷腿预览（科目名、方向、金额、平衡腿标记、尾差）
- `submit(code, p)`    落库：事件 + 凭证 + 分录 + 分摊（一分钱可追溯）
- `custom_types()` / `register_custom()`  自定义事件管理
- `recent()` / `open_differences()`       面板数据

GUI（`modules/event_center_module.py`）只做拼装，逻辑全在这里。
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

from events import EventEngine, TemplateError, _to_fraction
from ledger import Ledger
from money import Rate

REPO = Path(__file__).resolve().parent

# ---------------------------------------------------------------- 中文字段标签
FIELD_LABELS: dict = {
    "amount": "金额（元）", "gross": "价税合计（元）", "net": "不含税金额（元）",
    "date": "日期", "note": "摘要", "counterparty": "对方单位", "period": "所属期间",
    "tax_rate": "税率 / 征收率", "surcharge_rate": "附加税率", "cit_rate": "所得税率",
    "stamp_rate": "印花税率", "levy_rate": "征收率", "ratio": "比例", "loan_rate": "利率",
    "qty": "数量", "heads": "人数", "years": "年限（月/年）", "months": "月数",
    "progress": "进度", "contract_no": "合同号", "note_no": "单据号", "doc_no": "凭证/单据号",
    "invoice_no": "发票号", "writeoff_no": "核销单号", "original_doc": "原始凭证",
    "project": "项目", "asset_name": "资产名称", "platform": "平台", "vendor": "供应商",
    "buyer": "购方", "shareholder": "股东", "employee": "员工", "handler": "经办人",
    "department": "部门", "trip": "行程", "purpose": "用途", "reason": "原因",
    "bank": "银行", "term": "期限", "method": "方式", "basis": "依据", "result": "结果",
    "item": "项目", "target": "对象", "kind_text": "类别", "tax_item": "税种",
    "unit_price": "单价", "fee": "手续费", "commission": "佣金/手续费",
    "deposit": "押金", "interest": "利息", "refund": "退款", "tax": "税额",
    "forfeit": "罚金", "depreciation": "折旧额", "premium": "保险费",
    "process_fee": "加工费", "discount_interest": "贴现息", "endsoree": "背书人",
    "salary": "工资", "employer_social": "单位社保", "employee_social": "个人社保",
    "employer_part": "单位部分", "employee_part": "个人部分", "withheld_iit": "代扣个税",
    "withheld_social": "代扣社保", "proceeds": "处置收入", "salvage": "残值",
    "profit": "利润", "declared": "已申报额", "prepaid": "已预缴额", "deferred": "递延",
    "exempt": "免征", "original_voucher": "原凭证号", "template_id": "模板 ID",
    "values": "自定义值（JSON 对象）", "lines": "借贷行（JSON 数组）",
    "amount_from": "来源科目", "amount_to": "目标科目",
}
KIND_LABELS = {
    "money": "金额", "rate": "比率", "qty": "数量", "text": "文本", "date": "日期",
    "account": "科目", "bool": "开关", "json": "JSON 对象", "lines": "借贷行",
}
# 这些参数给默认值，用户一般不用改
AUTO_DEFAULTS = {"date", "period"}

# 引擎要求所有声明参数都出现，但文本类允许空 —— 过账时按下面的规则补占位值，
# 免得"没填对方单位"就过不了账。
OPTIONAL_TEXT_PARAMS = {
    "note", "note_no", "counterparty", "contract_no", "doc_no", "invoice_no",
    "writeoff_no", "original_doc", "project", "platform", "vendor", "buyer",
    "shareholder", "employee", "handler", "department", "trip", "purpose",
    "reason", "bank", "term", "method", "basis", "result", "item", "target",
    "kind_text", "tax_item", "asset_name", "endsoree", "endorsee",
    "original_voucher", "template_id",
}
# Some event templates contain additive money components (for example a
# platform settlement with no refund or deposit). Those components may be
# zero, while the primary transaction amount must still be positive.
ZERO_ALLOWED_MONEY_PARAMS = {
    "fee", "commission", "deposit", "refund", "tax", "forfeit",
    "process_fee", "proceeds", "depreciation", "salvage",
    "discount_interest", "employer_social", "employee_social",
    "withheld_iit", "withheld_social", "employer_part", "employee_part",
    "profit", "declared", "prepaid", "premium",
}
PLACEHOLDER = "—"


def money_text(minor: int) -> str:
    """整数分 → 元文本（两位小数，负号在前）。"""
    sign = "-" if minor < 0 else ""
    whole, frac = divmod(abs(int(minor)), 100)
    return f"{sign}{whole}.{frac:02d}"


@dataclass
class FieldSpec:
    """一个表单字段。GUI 按它渲染控件。"""
    name: str
    kind: str
    label: str
    required: bool = True
    default: Any = ""
    choices: list = field(default_factory=list)
    help: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "label": self.label,
                "required": self.required, "default": self.default,
                "choices": list(self.choices), "help": self.help}


class EventEntryController:
    """事件录入 / 追溯面板的后端。"""

    def __init__(self, ledger: Ledger, engine: Optional[EventEngine] = None):
        self.led = ledger
        self.eng = engine or EventEngine(ledger)

    # ------------------------------------------------------------------ 类型清单
    def type_info(self, code: str) -> dict:
        spec = self.eng._builtin.get(code)
        if spec is None:
            tmpl = self.eng.template(code)
            return {"code": code, "name": self.eng.event_name(code),
                    "group": "自定义", "scene": "", "legs": "", "fields": "",
                    "builtin": False,
                    "param_kinds": dict(tmpl.get("params") or {}),
                    "leg_count": len(tmpl.get("legs") or [])}
        return {"code": code, "name": spec["name"], "group": spec.get("group", ""),
                "scene": spec.get("scene", ""), "legs": spec.get("legs", ""),
                "fields": spec.get("fields", ""), "builtin": True,
                "param_kinds": dict((spec.get("template") or {}).get("params") or {}),
                "leg_count": len((spec.get("template") or {}).get("legs") or [])}

    def groups(self) -> list:
        seen = []
        for code in self.eng.builtin_codes():
            g = self.type_info(code)["group"]
            if g not in seen:
                seen.append(g)
        if self.eng.custom_codes():
            seen.append("自定义")
        return seen

    def catalog(self) -> list:
        """全部事件类型（内置 + 自定义），按组排序，供面板下拉/列表。"""
        rows = [self.type_info(c) for c in self.eng.all_codes()]
        rows.sort(key=lambda r: (r["group"], r["code"]))
        return rows

    def accounts(self) -> list:
        return [{"code": c, "name": a.get("name", "")}
                for c, a in sorted(self.eng.accounts.items())]

    # ------------------------------------------------------------------ 表单
    def field_specs(self, code: str) -> list:
        info = self.type_info(code)
        defaults = self.defaults(code)
        out = []
        for name, kind in info["param_kinds"].items():
            choices = []
            if kind == "account":
                choices = [f"{a['code']} {a['name']}" for a in self.accounts()]
            label = FIELD_LABELS.get(name, name)
            out.append(FieldSpec(name=name, kind=kind, label=label,
                                 required=True, default=defaults.get(name, ""),
                                 choices=choices,
                                 help=info["scene"] or f"{KIND_LABELS.get(kind, kind)}"))
        return out

    def defaults(self, code: str, today: Optional[str] = None) -> dict:
        """按参数类型给可直接过账的默认值。"""
        today = today or dt.date.today().isoformat()
        period = today[:7]
        info = self.type_info(code)
        out = {}
        for name, kind in info["param_kinds"].items():
            if kind in ("money", "qty"):
                out[name] = "0.00" if kind == "money" else "0"
            elif kind == "rate":
                out[name] = "0"
            elif kind == "date":
                out[name] = today
            elif kind == "text":
                if name == "period":
                    out[name] = period
                elif name in ("note", "purpose", "reason", "item"):
                    out[name] = info["name"]
                else:
                    out[name] = ""
            elif kind == "account":
                out[name] = next(iter(sorted(self.eng.accounts)), "")
            elif kind == "bool":
                out[name] = False
            elif kind == "json":
                out[name] = "{}"
            elif kind == "lines":
                out[name] = '[{"sub": "1002", "side": "D", "amount": "0.00"},' \
                            '{"sub": "1122", "side": "C", "amount": "0.00"}]'
            else:
                out[name] = ""
        return out

    def validate(self, code: str, params: dict) -> dict:
        """逐字段校验 → {字段名: 中文错误}。空字典即通过。"""
        errors: dict = {}
        for name, kind in self.type_info(code)["param_kinds"].items():
            value = (params or {}).get(name, "")
            if kind == "account":
                raw = str(value).strip()
                account_code = raw.split(None, 1)[0] if raw else ""
                if account_code not in self.eng.accounts:
                    errors[name] = "请选择科目"
                continue
            if kind == "bool":
                continue
            if kind == "json":
                try:
                    parsed = json.loads(value) if isinstance(value, str) else value
                except Exception:
                    errors[name] = "不是合法 JSON"
                    continue
                if not isinstance(parsed, dict):
                    errors[name] = "必须是 JSON 对象"
                continue
            if kind == "lines":
                try:
                    parsed = json.loads(value) if isinstance(value, str) else value
                except Exception:
                    errors[name] = "不是合法 JSON"
                    continue
                if not isinstance(parsed, list) or not parsed:
                    errors[name] = "至少一行借贷"
                    continue
                for i, line in enumerate(parsed):
                    if str(line.get("sub", "")).strip() not in self.eng.accounts:
                        errors[name] = f"第 {i + 1} 行科目不存在"
                        break
                    if str(line.get("side", "")).strip().upper() not in ("D", "C"):
                        errors[name] = f"第 {i + 1} 行方向须为借/贷"
                        break
                continue
            text = "" if value is None else str(value).strip()
            if not text:
                if kind == "text" and name in OPTIONAL_TEXT_PARAMS:
                    continue                      # 过账时自动补占位值
                errors[name] = "不能为空"
                continue
            try:
                if kind == "rate":
                    Rate.from_text(text)
                elif kind in ("money", "qty"):
                    number = _to_fraction(text)
                    if number < 0:
                        errors[name] = "金额不能为负数"
                    elif number == 0 and not (
                        kind == "money" and name in ZERO_ALLOWED_MONEY_PARAMS
                    ):
                        errors[name] = (
                            "金额必须大于0" if kind == "money"
                            else "数量必须大于0"
                        )
                elif kind == "text" and name == "date" and len(text) < 7:
                    errors[name] = "日期至少要精确到月（YYYY-MM）"
            except Exception as exc:
                errors[name] = str(exc) or f"不是有效{KIND_LABELS.get(kind, '值')}"
        missing = [n for n in self.type_info(code)["param_kinds"] if n not in (params or {})]
        for n in missing:
            errors.setdefault(n, "未填写")
        return errors

    # ------------------------------------------------------------------ 补全
    def autofill(self, code: str, params: dict) -> dict:
        """把空着的可选文本参数补成可过账的占位值（不改用户已填的）。"""
        out = dict(params or {})
        info = self.type_info(code)
        name = info["name"]
        for pname, kind in info["param_kinds"].items():
            if kind != "text" or str(out.get(pname, "") or "").strip():
                continue
            if pname == "period":
                out[pname] = str(out.get("date") or dt.date.today().isoformat())[:7]
            elif pname in ("note", "purpose", "reason", "item"):
                out[pname] = name
            elif pname == "original_voucher":
                row = self.led.db.execute(
                    "SELECT voucher_no FROM vouchers ORDER BY voucher_no DESC LIMIT 1"
                ).fetchone()
                out[pname] = row["voucher_no"] if row else "V-0000-0000"
            elif pname == "template_id":
                out[pname] = code
            else:
                out[pname] = PLACEHOLDER
        for pname, kind in info["param_kinds"].items():
            if kind == "account":
                raw = str(out.get(pname, "") or "").strip()
                if raw:
                    out[pname] = raw.split(None, 1)[0]
        return out

    # ------------------------------------------------------------------ 预览
    def preview(self, code: str, params: dict,
                occurred_at: Optional[str] = None) -> dict:
        """渲染借贷腿（不落库）。错误抛 TemplateError。"""
        params = self.autofill(code, params)
        rendered = self.eng.render(code, params, occurred_at=occurred_at)
        legs = []
        for leg in rendered.legs:
            acc = self.eng.accounts.get(leg.account, {})
            legs.append({
                "account": leg.account,
                "account_name": acc.get("name", "") if isinstance(acc, dict) else "",
                "side": "借" if leg.side == "D" else "贷",
                "side_code": leg.side,
                "amount": money_text(leg.minor),
                "amount_minor": leg.minor,
                "expr": leg.expr or "",
                "bal": leg.bal, "flipped": leg.flipped,
            })
        debit = 0
        credit = 0
        for l in legs:
            if l["side_code"] == "D":
                debit += int(l["amount_minor"])
            else:
                credit += int(l["amount_minor"])
        return {
            "code": code, "name": self.eng.event_name(code),
            "period": (occurred_at or "")[:7],
            "legs": legs,
            "debit_total": money_text(debit), "credit_total": money_text(credit),
            "balanced": debit == credit,
            "roundings": [r.to_json() for r in rendered.roundings
                          if r.residual not in ("0", "0/1")],
        }

    # ------------------------------------------------------------------ 过账
    def submit(self, code: str, params: dict, *, occurred_at: Optional[str] = None,
               memo: Optional[str] = None, source: Optional[str] = None,
               status: str = "POSTED", preview_first: bool = True) -> dict:
        """校验 → 落库。返回 {event_id, voucher_no, preview, period}。"""
        errors = self.validate(code, params)
        if errors:
            raise TemplateError("；".join(
                f"{FIELD_LABELS.get(k, k)}：{v}" for k, v in errors.items()))
        params = self.autofill(code, params)
        occurred_at = occurred_at or dt.date.today().isoformat()
        view = self.preview(code, params, occurred_at) if preview_first else None
        event_id = self.eng.post(code, params, occurred_at=occurred_at,
                                 memo=memo, source=source or "EVENT_ENTRY",
                                 status=status)
        return {"event_id": event_id, "voucher_no": self.eng.voucher_of(event_id),
                "period": occurred_at[:7], "preview": view,
                "type": self.eng.event_name(code)}

    # ------------------------------------------------------------------ 自定义事件
    def custom_types(self) -> list:
        out = []
        for code in self.eng.custom_codes():
            tmpl = self.eng.template(code)
            out.append({"code": code, "name": self.eng.event_name(code),
                        "params": dict(tmpl.get("params") or {}),
                        "legs": [dict(l) for l in (tmpl.get("legs") or [])]})
        return out

    def register_custom(self, code: str, name: str, params: dict, legs: list,
                        accounts: Optional[list] = None, version: int = 1) -> str:
        return self.eng.register_custom({
            "code": code, "name": name, "params": dict(params or {}),
            "legs": [dict(l) for l in (legs or [])],
            "accounts": list(accounts or []), "version": int(version)})

    def set_custom_active(self, code: str, active: bool = True) -> None:
        self.led.db.execute(
            "UPDATE event_type_defs SET active=? WHERE code=? AND builtin=0",
            (1 if active else 0, code))
        self.led.db.commit()

    def delete_custom(self, code: str) -> int:
        cur = self.led.db.execute(
            "DELETE FROM event_type_defs WHERE code=? AND builtin=0", (code,))
        self.led.db.commit()
        self.eng._custom.pop(code, None)
        return cur.rowcount

    # ------------------------------------------------------------------ 面板数据
    def recent(self, limit: int = 50) -> list:
        """最近事件（含凭证号），供"最近录入"列表。"""
        rows = self.led.db.execute(
            "SELECT event_id, type, occurred_at, status, payload_json FROM events "
            "ORDER BY recorded_at DESC, seq DESC LIMIT ?", (int(limit),)).fetchall()
        out = []
        for r in rows:
            code = r["type"]
            try:
                name = self.eng.event_name(code)
            except TemplateError:
                name = code
            voucher = self.led.db.execute(
                "SELECT voucher_no FROM postings WHERE event_id=? LIMIT 1",
                (r["event_id"],)).fetchone()
            out.append({"event_id": r["event_id"], "code": code, "name": name,
                        "occurred_at": r["occurred_at"], "status": r["status"],
                        "voucher_no": voucher["voucher_no"] if voucher else "",
                        "payload": json.loads(r["payload_json"] or "{}")})
        return out

    def open_differences(self, kind: Optional[str] = None) -> list:
        return self.eng.open_differences(kind)

    def resolve_difference(self, diff_id: str, status: str = "RESOLVED",
                           memo: str = "") -> None:
        self.eng.resolve_difference(diff_id, status=status,
                                    resolution={"memo": memo} if memo else None)


def main(argv: Optional[list] = None) -> int:
    """命令行：列出类型 / 生成表单模型 / 试算预览。"""
    import argparse

    ap = argparse.ArgumentParser(description="事件录入控制器 CLI")
    ap.add_argument("ledger_db", type=Path)
    ap.add_argument("--list", action="store_true", help="列出全部事件类型")
    ap.add_argument("--form", metavar="CODE", help="输出该类型的表单模型（JSON）")
    ap.add_argument("--preview", metavar="CODE", help="用默认参数预览借贷腿")
    ap.add_argument("--params", help="JSON 参数（配合 --preview/--submit）")
    ap.add_argument("--submit", metavar="CODE", help="落库")
    ap.add_argument("--date", help="发生日期 YYYY-MM-DD")
    args = ap.parse_args(argv)

    led = Ledger(args.ledger_db, device="cli")
    try:
        ctl = EventEntryController(led)
        if args.list:
            print(json.dumps(ctl.catalog(), ensure_ascii=False, indent=1))
        elif args.form:
            print(json.dumps([f.as_dict() for f in ctl.field_specs(args.form)],
                             ensure_ascii=False, indent=1))
        elif args.preview or args.submit:
            code = args.preview or args.submit
            params = json.loads(args.params) if args.params else ctl.defaults(code)
            if args.submit:
                print(json.dumps(ctl.submit(code, params, occurred_at=args.date),
                                 ensure_ascii=False, indent=1, default=str))
            else:
                print(json.dumps(ctl.preview(code, params), ensure_ascii=False, indent=1))
        else:
            print(json.dumps({"types": len(ctl.catalog()),
                              "groups": ctl.groups()}, ensure_ascii=False))
    finally:
        led.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
