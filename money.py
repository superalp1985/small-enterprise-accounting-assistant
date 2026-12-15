#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""money.py — v2.0 金额、比率与舍入（数据层核心）。

规范：docs/v2/02-金额与舍入.md

约定：
- 金额一律整数「分」（amount_minor）；禁止 float 参与金额运算
- 比率用 Fraction 精确表示（Rate）
- 每次量化生成 RoundingEvent（精确输入 / 模式 / 目标小数位 / 输出 / 残差 / 规则）
- 分摊用确定性最大余数法，结果守恒
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP
from fractions import Fraction
from typing import Iterable, Optional, Sequence

MINOR_SCALE = 2                      # 分 = 2 位小数
_MODES = {
    "HALF_UP": ROUND_HALF_UP,
    "HALF_EVEN": ROUND_HALF_EVEN,
    "DOWN": ROUND_DOWN,
    "UP": ROUND_UP,
}
_NUM_RE = re.compile(r"^-?[\d,]+(?:\.\d+)?$")
_RATE_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:/(\d+(?:\.\d+)?))?$")


class FloatAmountError(TypeError):
    """float 进入金额运算时抛出（守卫）。"""


class AllocationError(ValueError):
    """分摊不守恒或输入非法时抛出。"""


def _to_fraction(value) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        raise FloatAmountError(f"float 金额不允许：{value!r}（用 int 分或 Decimal/str）")
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not _NUM_RE.match(text):
            raise ValueError(f"无法解析金额文本：{value!r}")
        return Fraction(Decimal(text))
    raise FloatAmountError(f"不支持的金额类型：{type(value).__name__}")


@dataclass(frozen=True)
class RoundingEvent:
    """一次量化的完整证据：输出、残差与规则来源。"""

    exact_input: str          # Fraction 的规范文本，如 "3433.333333…"
    scope: str                # LINE / INVOICE / BATCH / PERIOD / EVENT
    mode: str                 # HALF_UP / HALF_EVEN / DOWN / UP
    target_scale: int         # 目标小数位（分 = 2）
    output_minor: int         # 输出（分）
    residual: str             # 输出 - 精确输入（Fraction 文本）
    rule_id: Optional[str] = None
    rule_version: int = 1
    occurred_at: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "exact_input": self.exact_input,
                "scope": self.scope,
                "mode": self.mode,
                "target_scale": self.target_scale,
                "output_minor": self.output_minor,
                "residual": self.residual,
                "rule_id": self.rule_id,
                "rule_version": self.rule_version,
                "occurred_at": self.occurred_at,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, text: str) -> "RoundingEvent":
        d = json.loads(text)
        return cls(**{k: d[k] for k in d})


@dataclass(frozen=True)
class Rate:
    """精确比率，如 1% = Rate(1, 100)。"""

    numerator: int
    denominator: int

    def __post_init__(self):
        if self.denominator == 0:
            raise ValueError("比率分母不能为 0")

    @classmethod
    def from_text(cls, text) -> "Rate":
        if isinstance(text, Rate):
            return text
        if isinstance(text, (int, float, Fraction, Decimal)):
            return cls.from_fraction(_to_fraction(text))
        s = str(text).strip().replace(",", "")
        if s.endswith("%"):
            return cls.from_fraction(_to_fraction(s[:-1]) / 100)
        if "/" in s:
            num_s, den_s = s.split("/", 1)
            if not (_NUM_RE.match(num_s.strip()) and _NUM_RE.match(den_s.strip())):
                raise ValueError(f"无法解析比率：{text!r}")
            den = Fraction(Decimal(den_s.strip()))
            if den == 0:
                raise ValueError(f"比率分母为 0：{text!r}")
            return cls.from_fraction(Fraction(Decimal(num_s.strip())) / den)
        if not _NUM_RE.match(s):
            raise ValueError(f"无法解析比率：{text!r}")
        return cls.from_fraction(Fraction(Decimal(s)))

    @classmethod
    def from_fraction(cls, value: Fraction) -> "Rate":
        value = Fraction(value)
        return cls(value.numerator, value.denominator)

    @classmethod
    def from_percent(cls, percent) -> "Rate":
        return cls.from_fraction(_to_fraction(percent) / 100)

    @property
    def fraction(self) -> Fraction:
        return Fraction(self.numerator, self.denominator)

    def __mul__(self, other) -> Rate:
        return Rate.from_fraction(self.fraction * Fraction(other))

    def __truediv__(self, other) -> Rate:
        return Rate.from_fraction(self.fraction / Fraction(other))

    def as_text(self) -> str:
        return f"{self.fraction.numerator}/{self.fraction.denominator}"

    def percent_text(self, scale: int = 4) -> str:
        pct = self.fraction * 100
        d = Decimal(pct.numerator) / Decimal(pct.denominator)
        q = Decimal(1).scaleb(-scale)
        return f"{d.quantize(q, rounding=ROUND_HALF_UP)}%"


@dataclass(frozen=True)
class Money:
    """不可变金额：整数分 + 币种。"""

    amount_minor: int
    currency: str = "CNY"

    # ---- 构造 ----
    @classmethod
    def of(cls, value, currency: str = "CNY") -> "Money":
        """同 from_text：元（文本/Decimal/Fraction）→ 精确分。"""
        return cls(_exact_minor(value), currency)

    @classmethod
    def from_text(cls, text, currency: str = "CNY") -> "Money":
        """元文本（"1,030.00"）→ 精确分；除不尽 2 位小数则报错。"""
        return cls(_exact_minor(text), currency)

    @classmethod
    def from_minor(cls, minor: int, currency: str = "CNY") -> "Money":
        if isinstance(minor, bool) or not isinstance(minor, int):
            raise FloatAmountError(f"金额必须是整数分：{minor!r}")
        return cls(minor, currency)

    @classmethod
    def from_decimal(cls, value: Decimal, currency: str = "CNY") -> "Money":
        """Decimal → 精确分（不四舍五入，除不尽则报错）。"""
        return cls(_exact_minor(value), currency)

    # ---- 运算 ----
    @property
    def minor(self) -> int:
        return self.amount_minor

    @property
    def fraction(self) -> Fraction:
        return Fraction(self.amount_minor, 10 ** MINOR_SCALE)

    def __add__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.amount_minor + other.amount_minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.amount_minor - other.amount_minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount_minor, self.currency)

    def _same_currency(self, other: "Money"):
        if other.currency != self.currency:
            raise ValueError(f"币种不同不可运算：{self.currency} vs {other.currency}")

    def scaled_by(self, rate, scope: str = "LINE", rule_id: Optional[str] = None,
                  rule_version: int = 1, occurred_at: Optional[str] = None,
                  mode: str = "HALF_UP") -> "tuple[Money, RoundingEvent]":
        """金额 × 比率，精确量化到分，并返回舍入事件。"""
        r = Rate.from_text(rate)
        exact = self.fraction * r.fraction
        minor, ev = _quantize(exact, scope=scope, mode=mode, rule_id=rule_id,
                              rule_version=rule_version, occurred_at=occurred_at)
        return Money(minor, self.currency), ev

    # ---- 展示 ----
    def text(self, with_currency: bool = False) -> str:
        d = Decimal(self.amount_minor).scaleb(-MINOR_SCALE)
        s = f"{d:,.2f}"
        return f"{s} {self.currency}" if with_currency else s

    def __repr__(self):
        return f"Money({self.amount_minor}, '{self.currency}')"


def _strict_int(value) -> int:
    if isinstance(value, bool):
        raise FloatAmountError(f"bool 不是金额：{value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise FloatAmountError(f"float 金额不允许：{value!r}")
    frac = _to_fraction(value)
    if frac.denominator != 1:
        raise FloatAmountError(f"金额必须是整数分，除不尽：{frac}")
    return int(frac)


def _exact_minor(value) -> int:
    """元（文本/Decimal/Fraction/int）→ 整数分；除不尽 2 位小数即报错。"""
    if isinstance(value, bool):
        raise FloatAmountError(f"bool 不是金额：{value!r}")
    if isinstance(value, float):
        raise FloatAmountError(f"float 金额不允许：{value!r}")
    if isinstance(value, int):
        return value * 10 ** MINOR_SCALE
    if isinstance(value, Fraction):
        scaled = value * 10 ** MINOR_SCALE
        if scaled.denominator != 1:
            raise FloatAmountError(f"金额除不尽 2 位小数：{value!r}")
        return int(scaled)
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", ""))
    except Exception as exc:
        raise ValueError(f"无法解析金额文本：{value!r}") from exc
    scaled = d.scaleb(MINOR_SCALE)
    if scaled != scaled.to_integral_value(rounding=ROUND_HALF_UP):
        raise FloatAmountError(f"金额除不尽 2 位小数：{value!r}")
    return int(scaled)


def _quantize(exact: Fraction, scope: str = "LINE", mode: str = "HALF_UP",
              target_scale: int = MINOR_SCALE, rule_id: Optional[str] = None,
              rule_version: int = 1,
              occurred_at: Optional[str] = None) -> "tuple[int, RoundingEvent]":
    """Fraction（元）→ 整数分，返回 (分, RoundingEvent)。"""
    if mode not in _MODES:
        raise ValueError(f"未知舍入模式：{mode}")
    factor = 10 ** target_scale
    scaled = exact * factor
    decimal = Decimal(scaled.numerator) / Decimal(scaled.denominator)
    output = int(decimal.quantize(Decimal(1), rounding=_MODES[mode]))
    residual = Fraction(output, factor) - exact
    ev = RoundingEvent(
        exact_input=str(exact),
        scope=scope,
        mode=mode,
        target_scale=target_scale,
        output_minor=output,
        residual=str(residual),
        rule_id=rule_id,
        rule_version=rule_version,
        occurred_at=_now_text(occurred_at),
    )
    return output, ev



def _round_units(value: Fraction, scope: str = "BATCH", mode: str = "DOWN",
                 rule_id: Optional[str] = None, rule_version: int = 1,
                 occurred_at=None) -> "tuple[int, RoundingEvent]":
    """把「分」量级的精确值量化成整数分（target_scale=0），返回 (分, 舍入事件)。"""
    if mode not in _MODES:
        raise ValueError(f"未知舍入模式：{mode}")
    decimal = Decimal(value.numerator) / Decimal(value.denominator)
    output = int(decimal.quantize(Decimal(1), rounding=_MODES[mode]))
    residual = Fraction(output) - value
    ev = RoundingEvent(
        exact_input=str(value), scope=scope, mode=mode, target_scale=0,
        output_minor=output, residual=str(residual), rule_id=rule_id,
        rule_version=rule_version, occurred_at=_now_text(occurred_at),
    )
    return output, ev

def _now_text(value) -> str:
    if value is None:
        return datetime.now().isoformat(timespec="seconds")
    if isinstance(value, (date, datetime)):
        return value.isoformat() if isinstance(value, date) and not isinstance(value, datetime) else value.isoformat(timespec="seconds")
    return str(value)


def tax_split(gross, rate, mode: str = "HALF_UP", scope: str = "INVOICE") -> "tuple[int, int, list[RoundingEvent]]":
    """含税总额（分）按征收率拆分 → (不含税分, 税额分, 舍入事件)。

    销售额 = 含税 / (1 + 税率)；税额 = 含税 - 销售额（差额法，保证恒等）。
    """
    gross_minor = _strict_int(gross)
    r = Rate.from_text(rate)
    exact_net = Fraction(gross_minor, 1) / (Fraction(1) + r.fraction)
    net_minor, ev_net = _round_units(exact_net, scope=scope, mode=mode)
    tax_minor = gross_minor - net_minor
    return net_minor, tax_minor, [ev_net]


def allocate(total_minor: int, weights: Sequence, keys: Optional[Sequence[str]] = None,
             rule_id: Optional[str] = None, rule_version: int = 1,
             occurred_at=None) -> "tuple[list[int], list[RoundingEvent]]":
    """最大余数法分摊，结果严格守恒。

    weights 可为 Fraction/Decimal/str/int（正数占比）；keys 用于同余数稳定排序。
    """
    total = _strict_int(total_minor)
    if not weights:
        if total != 0:
            raise AllocationError("无接收方却有非零总额")
        return [], []
    fracs = []
    for i, w in enumerate(weights):
        f = Fraction(w) if not isinstance(w, (Fraction,)) else w
        if isinstance(w, float):
            raise FloatAmountError(f"float 权重：{w!r}")
        f = _to_fraction(w) if not isinstance(f, Fraction) else f
        if f < 0:
            raise AllocationError(f"权重不能为负：{w!r}")
        fracs.append((keys[i] if keys else str(i), i, f))
    total_w = sum(f for _, _, f in fracs)
    if total_w == 0:
        raise AllocationError("权重合计为 0")
    floors: list[list] = []          # [key, idx, exact_fraction, minor]
    for key, idx, f in fracs:
        exact = Fraction(total, 1) * f / total_w
        minor, _ev = _round_units(exact, scope="BATCH", mode="DOWN", rule_id=rule_id,
                                  rule_version=rule_version, occurred_at=occurred_at)
        floors.append([key, idx, exact, minor])
    leftover = total - sum(x[3] for x in floors)
    if leftover:
        # 余数从大到小；同余数按业务键、再按下标稳定排序
        order = sorted(floors, key=lambda x: (-(x[2] - Fraction(x[3])), x[0], x[1]))
        step = 1 if leftover > 0 else -1
        for i in range(abs(leftover)):
            floors[order[i][1]][3] += step
    result = [0] * len(fracs)
    out_events = []
    for key, idx, exact, minor in floors:
        result[idx] = minor
        out_events.append(RoundingEvent(
            exact_input=str(exact), scope="BATCH", mode="DOWN",
            target_scale=0, output_minor=minor, residual=str(Fraction(minor) - exact),
            rule_id=rule_id, rule_version=rule_version, occurred_at=_now_text(occurred_at)))
    if sum(result) != total:
        raise AllocationError(f"分摊不守恒：{sum(result)} != {total}")
    return result, out_events


def money_list(values: Iterable) -> list[Money]:
    return [Money.from_text(v) if not isinstance(v, Money) else v for v in values]
