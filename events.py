"""事件中心（M2）：模板 → 参数 → 分摊腿 → 凭证 → 分录 → 过账。

一条业务事件（94 类内置或用户自定义）在这里变成账本事实：

    render(code, params)  →  Rendered(legs, payload)     纯计算，不落库
    post(code, params)    →  event_id                    落库：事件+凭证+分录+分摊

不变量（由 `ledger.invariants()` 与本文档共同保证）：

1. 金额一律整数分；参数里的「元」文本/Decimal/Fraction 精确转换，float 拒绝。
2. 每条腿量化都产生 `RoundingEvent`（scope=EVENT，rule_id=事件码）。
3. 模板里 `bal=True` 的那条腿是**平衡腿**：由其余腿倒挤，保证 Σ借 = Σ贷；
   倒挤为负时自动翻方向，必要时改用 `alt` 科目（如 营业外收入 ↔ 营业外支出）。
4. 事件 `alloc_total_minor` == Σ allocations == Σ 腿金额（一分钱不差）。
5. 分录必挂事件；未过账（DRAFT）不进余额。
6. 舍入残差不为 0 时自动进差异队列（differences），可查可处理。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Optional

from ledger import Ledger, LedgerError, ulid
from money import Rate, allocate, _quantize, _round_units, _to_fraction

REPO = Path(__file__).resolve().parent
REGISTRY = REPO / "event_types_builtin.json"
CATALOG = REPO / "account_catalog_small_enterprise.json"

PARAM_KINDS = {"money", "rate", "qty", "text", "date", "account", "bool", "lines", "json"}
PL_CREDIT = ("5001", "5051", "5111", "5301")      # 贷方正常损益 → 结转时借记
PL_DEBIT = ("5401", "5402", "5403", "5601", "5602", "5603", "5711", "5801")


class TemplateError(ValueError):
    """模板缺失、参数不合法、腿不平衡。"""


@dataclass(frozen=True)
class Leg:
    account: str
    side: str              # D | C
    minor: int
    expr: Optional[str]
    bal: bool = False
    flipped: bool = False


@dataclass(frozen=True)
class Rendered:
    code: str
    legs: tuple
    params: dict
    payload: dict
    roundings: tuple

    @property
    def total_minor(self) -> int:
        return sum(leg.minor for leg in self.legs)

    def debit_total(self) -> int:
        return sum(leg.minor for leg in self.legs if leg.side == "D")

    def credit_total(self) -> int:
        return sum(leg.minor for leg in self.legs if leg.side == "C")


def _flip(side: str) -> str:
    return "C" if side == "D" else "D"


def _jsonable(value: Any) -> Any:
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return str(value)


class EventEngine:
    """事件模板引擎。`EventEngine(ledger)` 自动装载内置 + 自定义类型。"""

    def __init__(self, ledger: Ledger, registry: Path | str = REGISTRY,
                 catalog: Path | str = CATALOG):
        self.led = ledger
        self.registry = Path(registry)
        self._builtin = {d["code"]: d for d in
                         json.loads(self.registry.read_text(encoding="utf-8"))}
        cat = json.loads(Path(catalog).read_text(encoding="utf-8"))
        self.accounts = {a["code"]: a for a in (cat["accounts"] if isinstance(cat, dict) else cat)}
        self._custom: dict[str, dict] = {}
        self._load_custom()

    # ------------------------------------------------------------------ 注册表
    def _load_custom(self) -> None:
        try:
            rows = self.led.db.execute(
                "SELECT code, name, template_json, version, active FROM event_type_defs "
                "WHERE builtin = 0").fetchall()
        except Exception:
            return
        for r in rows:
            self._custom[r["code"]] = {"code": r["code"], "name": r["name"],
                                       "version": r["version"],
                                       **json.loads(r["template_json"])}

    def builtin_codes(self) -> list:
        return sorted(self._builtin)

    def custom_codes(self) -> list:
        return sorted(self._custom)

    def all_codes(self) -> list:
        return sorted(set(self._builtin) | set(self._custom))

    def template(self, code: str) -> dict:
        if code in self._builtin:
            return self._builtin[code]["template"]
        if code in self._custom:
            return self._custom[code]
        raise TemplateError(f"未知事件类型：{code}")

    def event_name(self, code: str) -> str:
        if code in self._builtin:
            return self._builtin[code]["name"]
        if code in self._custom:
            return self._custom[code].get("name", code)
        raise TemplateError(f"未知事件类型：{code}")

    def register_custom(self, defn: dict) -> str:
        """登记自定义事件模板（与内置同权同校验）。defn 需含 code/name/params/legs。"""
        code = str(defn.get("code", "")).strip()
        if not code:
            raise TemplateError("自定义事件缺少 code")
        if code in self._builtin:
            raise TemplateError(f"{code} 与内置类型重名")
        params = defn.get("params") or {}
        legs = defn.get("legs") or []
        if not legs:
            raise TemplateError(f"{code} 自定义模板没有任何借贷腿")
        for pname, kind in params.items():
            if kind not in PARAM_KINDS:
                raise TemplateError(f"{code}.{pname} 参数类型非法：{kind}")
        flagged = 0
        for leg in legs:
            sub = str(leg.get("sub", ""))
            if sub not in self.accounts:
                if sub not in params or params[sub] != "account":
                    raise TemplateError(f"{code} 腿科目不存在：{sub}")
            if leg.get("side") not in ("D", "C"):
                raise TemplateError(f"{code} 腿方向非法：{leg.get('side')}")
            if leg.get("bal"):
                flagged += 1
        if flagged > 1:
            raise TemplateError(f"{code} 自定义模板只能有一条平衡腿")
        version = int(defn.get("version", 1))
        template = {"params": dict(params), "legs": [dict(l) for l in legs]}
        if defn.get("accounts"):
            template["accounts"] = list(defn["accounts"])
        payload = json.dumps(template, ensure_ascii=False, sort_keys=True)
        self.led.db.execute(
            """INSERT INTO event_type_defs(code, builtin, name, template_json, version, active)
               VALUES(?,0,?,?,?,1)
               ON CONFLICT(code) DO UPDATE SET name=excluded.name,
                 template_json=excluded.template_json, version=excluded.version""",
            (code, defn.get("name", code), payload, version))
        self.led.db.commit()
        self._custom[code] = {"code": code, "name": defn.get("name", code),
                              "version": version, **template}
        return code

    # ------------------------------------------------------------------ 参数
    def _coerce_value(self, code: str, name: str, kind: str, value: Any) -> Any:
        if kind == "money":
            return _to_fraction(value)
        if kind == "rate":
            return Rate.from_text(value).fraction
        if kind == "qty":
            if isinstance(value, bool):
                raise TemplateError(f"{code}.{name} 数量非法：{value!r}")
            if isinstance(value, int):
                return Fraction(value)
            return _to_fraction(value)
        if kind in ("text", "date"):
            text = str(value).strip()
            if not text:
                raise TemplateError(f"{code}.{name} 不能为空")
            return text
        if kind == "account":
            text = str(value).strip()
            if text not in self.accounts:
                raise TemplateError(f"{code}.{name} 不是有效科目：{value!r}")
            return text
        if kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "y", "是")
            return bool(value)
        if kind == "json":
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except Exception as exc:
                    raise TemplateError(f"{code}.{name} 不是合法 JSON：{exc}") from exc
            if not isinstance(value, dict):
                raise TemplateError(f"{code}.{name} 必须是对象")
            return dict(value)
        if kind == "lines":
            if not isinstance(value, list) or not value:
                raise TemplateError(f"{code}.{name} 必须是借贷行列表")
            out = []
            for i, line in enumerate(value):
                sub = str(line.get("sub", "")).strip()
                side = str(line.get("side", "")).strip().upper()
                if sub not in self.accounts:
                    raise TemplateError(f"{code}.{name}[{i}] 科目非法：{sub!r}")
                if side not in ("D", "C"):
                    raise TemplateError(f"{code}.{name}[{i}] 方向非法：{side!r}")
                if "amount" not in line:
                    raise TemplateError(f"{code}.{name}[{i}] 缺少金额")
                try:
                    amount = _to_fraction(line["amount"])
                except Exception as exc:
                    raise TemplateError(f"{code}.{name}[{i}] 金额非法：{line['amount']!r}") from exc
                out.append({"sub": sub, "side": side, "amount": amount})
            return out
        raise TemplateError(f"{code}.{name} 未知参数类型：{kind}")

    def coerce(self, code: str, params: dict) -> dict:
        spec = self.template(code)
        declared = spec.get("params") or {}
        given = dict(params or {})
        missing = [k for k, v in declared.items() if k not in given]
        if missing:
            raise TemplateError(f"{code} 缺少参数：{'、'.join(missing)}")
        extra = [k for k in given if k not in declared]
        if extra:
            raise TemplateError(f"{code} 有多余参数：{'、'.join(extra)}")
        return {k: self._coerce_value(code, k, kind, given[k]) for k, kind in declared.items()}

    # ------------------------------------------------------------------ 渲染
    def render(self, code: str, params: dict, *, occurred_at: Optional[str] = None) -> Rendered:
        spec = self.template(code)
        p = self.coerce(code, params)
        roundings: list = []
        dynamic = spec.get("dynamic")
        if dynamic:
            legs = self._dynamic_legs(code, dynamic, spec, p, roundings, occurred_at)
        else:
            legs = self._static_legs(code, spec, p, roundings, occurred_at)
        legs = tuple(l for l in legs if l.minor != 0)
        if not legs:
            raise TemplateError(f"{code} 渲染后没有任何非零腿")
        d = sum(l.minor for l in legs if l.side == "D")
        c = sum(l.minor for l in legs if l.side == "C")
        if d != c:
            raise TemplateError(f"{code} 渲染后借贷不平：借 {d} 贷 {c}")
        payload = {
            "template": code,
            "params": {k: _jsonable(v) for k, v in p.items()},
            "legs": [{"sub": l.account, "side": l.side, "minor": l.minor,
                      "expr": l.expr, "bal": l.bal, "flipped": l.flipped} for l in legs],
            "alloc_total_minor": sum(l.minor for l in legs),
            "rounding_events": [ev.to_json() for ev in roundings],
            "occurred_at": occurred_at,
        }
        return Rendered(code, legs, p, payload, tuple(roundings))

    def _static_legs(self, code, spec, p, roundings, occurred_at) -> list:
        ns = {k: v for k, v in p.items() if isinstance(v, Fraction)}
        legs: list[Leg] = []
        bal_idx = spec.get("bal")
        for i, leg in enumerate(spec["legs"]):
            sub, side, expr = leg["sub"], leg["side"], leg.get("expr")
            account = sub if sub in self.accounts else p.get(sub)
            if account not in self.accounts:
                raise TemplateError(f"{code} 腿科目无法解析：{sub}")
            if leg.get("bal"):
                continue
            value = _eval_expr(expr, ns, code, i)
            minor, ev = _quantize(value, scope="EVENT", rule_id=code,
                                  occurred_at=occurred_at)
            roundings.append(ev)
            flipped = minor < 0
            legs.append(Leg(account, _flip(side) if flipped else side, abs(minor), expr, False, flipped))
        if bal_idx is not None:
            bal_leg = spec["legs"][bal_idx]
            account = (bal_leg["sub"] if bal_leg["sub"] in self.accounts
                       else p.get(bal_leg["sub"]))
            d_other = sum(l.minor for l in legs if l.side == "D")
            c_other = sum(l.minor for l in legs if l.side == "C")
            side = bal_leg["side"]
            figure = (d_other - c_other) if side == "C" else (c_other - d_other)
            flipped = figure < 0
            if flipped:
                account = bal_leg.get("alt") or account
                side = _flip(side)
            legs.append(Leg(account, side, abs(figure), bal_leg.get("expr"), True, flipped))
        return legs

    def _dynamic_legs(self, code, kind, spec, p, roundings, occurred_at) -> list:
        if kind == "json":
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except Exception as exc:
                    raise TemplateError(f"{code}.{name} 不是合法 JSON：{exc}") from exc
            if not isinstance(value, dict):
                raise TemplateError(f"{code}.{name} 必须是对象")
            return dict(value)
        if kind == "lines":
            return self._lines_legs(code, p["lines"], roundings, occurred_at)
        if kind == "period_close":
            return self._period_close_legs(p["period"])
        if kind == "year_close":
            return self._year_close_legs(p["period"])
        if kind == "reversal":
            return self._reversal_legs(p["original_voucher"], p.get("ratio", Fraction(1)))
        if kind == "custom":
            tmpl = self._custom.get(p["template_id"])
            if not tmpl:
                raise TemplateError(f"自定义模板不存在：{p['template_id']}")
            values = p.get("values") or {}
            declared = tmpl.get("params") or {}
            coerced = {}
            for name, kind_name in declared.items():
                if name not in values:
                    raise TemplateError(f"自定义模板 {p['template_id']} 缺少参数：{name}")
                coerced[name] = self._coerce_value(code, name, kind_name, values[name])
            sub_spec = {"legs": tmpl["legs"], "bal": _bal_index(tmpl)}
            return self._static_legs(code, sub_spec, coerced, roundings, occurred_at)
        raise TemplateError(f"{code} 未知动态类型：{kind}")

    def _lines_legs(self, code, lines, roundings, occurred_at) -> list:
        legs = []
        for i, line in enumerate(lines):
            minor, ev = _quantize(line["amount"], scope="EVENT", rule_id=code,
                                  occurred_at=occurred_at)
            roundings.append(ev)
            flipped = minor < 0
            legs.append(Leg(line["sub"], _flip(line["side"]) if flipped else line["side"],
                            abs(minor), f"lines[{i}]", False, flipped))
        return legs

    def _movements(self, period: str, upto: bool = False) -> dict:
        """期间发生额（分）：{科目: (借, 贷)}。upto=True 表示截至该期间累计。"""
        sql = ("SELECT p.account_code AS code, "
               "SUM(CASE WHEN p.side='D' THEN p.amount_minor ELSE 0 END) AS d, "
               "SUM(CASE WHEN p.side='C' THEN p.amount_minor ELSE 0 END) AS c "
               "FROM postings p JOIN vouchers v ON v.voucher_no = p.voucher_no "
               "WHERE v.status='POSTED' AND v.period " + ("<= ? " if upto else "= ? ") +
               "GROUP BY p.account_code")
        out = {}
        for r in self.led.db.execute(sql, (period,)):
            out[r["code"]] = (r["d"], r["c"])
        return out

    def _period_close_legs(self, period: str) -> list:
        mov = self._movements(period)
        legs: list[Leg] = []
        for acc in PL_CREDIT:
            d, c = mov.get(acc, (0, 0))
            if c - d > 0:                      # 贷方余额 → 结转：借该科目，贷本年利润
                legs.append(Leg(acc, "D", c - d, "period_close"))
                legs.append(Leg("3103", "C", c - d, "period_close"))
        for acc in PL_DEBIT:
            d, c = mov.get(acc, (0, 0))
            if d - c > 0:                      # 借方余额 → 结转：借本年利润，贷该科目
                legs.append(Leg("3103", "D", d - c, "period_close"))
                legs.append(Leg(acc, "C", d - c, "period_close"))
        if not legs:
            raise TemplateError(f"{period} 没有需要结转的损益科目")
        return legs

    def _year_close_legs(self, period: str) -> list:
        d, c = self._movements(period, upto=True).get("3103", (0, 0))
        net = c - d                            # 贷方余额 = 累计净利润
        if net == 0:
            raise TemplateError(f"{period} 本年利润为零，无需结转")
        if net > 0:
            return [Leg("3103", "D", net, "year_close"), Leg("3104", "C", net, "year_close")]
        return [Leg("3104", "D", -net, "year_close"), Leg("3103", "C", -net, "year_close")]

    def _reversal_legs(self, original_voucher: str, ratio: Fraction) -> list:
        """整单/部分冲销：原凭证每条腿反向，金额按 ratio 缩放（最大余数法保证两侧各自守恒）。"""
        rows = self.led.db.execute(
            """SELECT p.account_code AS code, p.side AS side, p.amount_minor AS minor,
                      p.line_no AS line_no
               FROM postings p WHERE p.voucher_no = ? ORDER BY p.line_no""",
            (original_voucher,)).fetchall()
        if not rows:
            raise TemplateError(f"原凭证没有分录，无法冲销：{original_voucher}")
        legs: list[Leg] = []
        for side in ("D", "C"):
            sel = [r for r in rows if r["side"] == side]
            if not sel:
                continue
            exact = sum(Fraction(r["minor"]) for r in sel) * ratio   # 已是「分」量级
            minor, _ev = _round_units(exact, scope="EVENT", rule_id="REVERSAL")
            scaled, _ = allocate(minor, [Fraction(r["minor"]) for r in sel])
            for r, value in zip(sel, scaled):
                legs.append(Leg(r["code"], _flip(side), value, f"reversal:{r['line_no']}"))
        return legs

    # ------------------------------------------------------------------ 过账
    def _next_voucher_no(self, period: str) -> str:
        row = self.led.db.execute(
            "SELECT COUNT(*) AS n FROM vouchers WHERE period = ?", (period,)).fetchone()
        return f"V-{period}-{row['n'] + 1:04d}"

    def post(self, code: str, params: dict, *, occurred_at: str,
             voucher_no: Optional[str] = None, status: str = "POSTED",
             source: Optional[str] = None, memo: Optional[str] = None,
             audit_rounding: bool = True) -> str:
        """渲染并落库：事件 + 凭证 + 分录 + 分摊。返回 event_id。"""
        if not occurred_at or len(occurred_at) < 7:
            raise TemplateError("occurred_at 至少要精确到月（YYYY-MM）")
        rendered = self.render(code, params, occurred_at=occurred_at)
        period = occurred_at[:7]
        vn = voucher_no or self._next_voucher_no(period)
        self.led.add_voucher(vn, occurred_at, source or code,
                             status="POSTED" if status == "POSTED" else "DRAFT")
        event_id = self.led.append_event(code, occurred_at, rendered.payload, status="DRAFT")
        for line_no, leg in enumerate(rendered.legs, start=1):
            posting_id = self.led.add_posting(vn, line_no, leg.account, leg.side,
                                              leg.minor, event_id, memo=memo)
            self.led.add_allocation(event_id, "POSTING", posting_id, leg.minor, rule_id=code)
        if status == "POSTED":
            self.led.post_event(event_id, vn)
        if audit_rounding:
            self._audit_roundings(code, event_id, vn, rendered)
        return event_id

    def _audit_roundings(self, code, event_id, voucher_no, rendered) -> None:
        for ev in rendered.roundings:
            if ev.residual not in ("0", "0/1"):
                self.add_difference("ROUNDING", ref_event=event_id, ref_voucher=voucher_no,
                                    severity="INFO", payload={"rounding": ev.to_json()})

    # ------------------------------------------------------------------ 追溯
    def voucher_of(self, event_id: str) -> Optional[str]:
        """事件 → 凭证号（事件表不存凭证号，凭证号挂在分录上）。"""
        row = self.led.db.execute(
            "SELECT voucher_no FROM postings WHERE event_id = ? LIMIT 1", (event_id,)).fetchone()
        return row["voucher_no"] if row else None

    def trace_legs(self, event_id: str) -> list:
        """事件 → 分摊 → 分录（一分钱追溯）。"""
        allocs = self.led.db.execute(
            """SELECT a.alloc_id, a.target_id, a.amount_minor, a.rule_id,
                      p.account_code, p.side, p.line_no, p.voucher_no
               FROM allocations a LEFT JOIN postings p ON p.posting_id = a.target_id
               WHERE a.event_id = ? ORDER BY p.line_no""", (event_id,)).fetchall()
        return [dict(r) for r in allocs]

    # ------------------------------------------------------------------ 差异队列
    def add_difference(self, kind: str, *, ref_event: Optional[str] = None,
                       ref_voucher: Optional[str] = None, ref_doc: Optional[str] = None,
                       severity: str = "WARN", expected_minor: Optional[int] = None,
                       actual_minor: Optional[int] = None,
                       payload: Optional[dict] = None) -> str:
        if kind not in ("ROUNDING", "TAX", "MATCH", "POLICY", "MANUAL"):
            raise TemplateError(f"差异类型非法：{kind}")
        if severity not in ("INFO", "WARN", "BLOCK"):
            raise TemplateError(f"差异级别非法：{severity}")
        delta = (expected_minor - actual_minor) if (
            expected_minor is not None and actual_minor is not None) else None
        diff_id = "diff-" + ulid()[:16]
        self.led.db.execute(
            """INSERT INTO differences(diff_id, kind, ref_event, ref_voucher, ref_doc,
                    severity, status, expected_minor, actual_minor, delta_minor,
                    payload_json, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (diff_id, kind, ref_event, ref_voucher, ref_doc, severity, "OPEN",
             expected_minor, actual_minor, delta,
             json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
             datetime.now().isoformat(timespec="seconds")))
        self.led.db.commit()
        return diff_id

    def resolve_difference(self, diff_id: str, status: str = "RESOLVED",
                           resolution: Optional[dict] = None) -> None:
        if status not in ("RESOLVED", "IGNORED", "ESCALATED", "OPEN"):
            raise TemplateError(f"差异状态非法：{status}")
        cur = self.led.db.execute(
            "UPDATE differences SET status=?, resolution_json=?, resolved_at=? WHERE diff_id=?",
            (status, json.dumps(resolution or {}, ensure_ascii=False, sort_keys=True),
             datetime.now().isoformat(timespec="seconds") if status != "OPEN" else None,
             diff_id))
        if cur.rowcount == 0:
            raise TemplateError(f"差异不存在：{diff_id}")
        self.led.db.commit()

    def open_differences(self, kind: Optional[str] = None) -> list:
        sql = "SELECT * FROM differences WHERE status='OPEN'"
        args: tuple = ()
        if kind:
            sql += " AND kind=?"
            args = (kind,)
        return [dict(r) for r in self.led.db.execute(sql + " ORDER BY created_at", args)]


def _bal_index(tmpl: dict) -> Optional[int]:
    for i, leg in enumerate(tmpl.get("legs", [])):
        if leg.get("bal"):
            return i
    return None


def _eval_expr(expr: Optional[str], ns: dict, code: str, index: int) -> Fraction:
    if expr is None:
        raise TemplateError(f"{code} 腿 #{index} 缺少表达式")
    try:
        value = eval(compile(expr, f"<{code}#{index}>", "eval"),
                     {"__builtins__": {}}, dict(ns))       # noqa: S307
    except Exception as exc:
        raise TemplateError(f"{code} 腿 #{index} 表达式求值失败：{expr!r}（{exc}）") from exc
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
        raise TemplateError(f"{code} 腿 #{index} 表达式不是数：{expr!r}")
    return Fraction(value) if not isinstance(value, Fraction) else value
