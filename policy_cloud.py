"""policy_cloud.py — M6 云端政策候选：原文 → 候选包（云端提建议 + 强校验器）。

原则（沿用 M4 产品决定）：**云端模型只提建议，人点击确认才生效**。
所以这里产出的永远是 `PENDING` 候选，且必须过强校验器：

- 缺文号 / 文号格式不对 → 拒
- 税率、阈值超范围（> 50%、< 0、单位不明）→ 拒
- 未知 rule kind、未知 rule_id → 拒
- 幻觉字段（pack 或 rule body 里多出白名单外的键）→ 拒
- 生效日早于发文日、发文年份与文号年份差 > 10 → 拒
- 提取不出任何规则（纯通知）→ 拒

模型不可达或输出不是合法 JSON 时，降级为本地强解析器
（`parse_policy_text`），并在候选上标 `degraded=True`。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

from policy_pack import (
    ALLOWED_INCOMING_KEYS_BY_KIND,
    ALLOWED_PACK_KINDS_BY_RULE,
    PACK_KINDS,
    RULE_ID_BY_KIND,
    canonical_json,
    pack_sha256,
    validate_threshold_contract,
)

# ------------------------------------------------------------------ 常量
MAX_RATE = Fraction(1, 2)          # 税率上限 50%
MAX_THRESHOLD = 10_000_000_000     # 阈值上限（元）
MAX_DOC_NO = 999                   # 文号序号上限（超出视为幻觉）
YEAR_TOLERANCE = 10                # 文号年份最多比发文年份早 10 年

PACK_KEYS = {"pack_id", "version", "issued_at", "effective_from", "effective_to",
             "basis", "rules", "note", "source", "signature", "sha256"}
BASIS_KEYS = {"doc_no", "title", "date", "expires", "url", "issuer"}
RULE_KEYS = {"rule_id", "kind", "body", "effective_from", "effective_to", "note"}
BODY_KEYS = {"rate", "threshold", "unit", "note", "applies_to", "form", "formula",
             "mapping", "window", "expires", "title", "doc_no", "date", "period"}
RULE_IDS = set(RULE_ID_BY_KIND.values())

DOC_NO_RE = re.compile(
    r"((?:财政部|国家税务总局|税务总局|国务院|全国人大常委会)[^\n，。；]{0,24}?公告)"
    r"\s*(\d{4})\s*年第\s*(\d+)\s*号")
TITLE_RE = re.compile(r"《([^》\n]{4,80})》")
DATE_RE = re.compile(r"(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?")
RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([%‰])")
THRESHOLD_RE = re.compile(
    r"(年应纳税所得额|应纳税所得额|销售额|资产总额|从业人数|所得额|营业额)"
    r"[^\d\n]{0,12}?(\d+(?:\.\d+)?)\s*(万元|亿元|元|万|亿|万名|千人|人)?")
EXPIRES_RE = re.compile(r"(?:执行至|有效期至|截至|施行到|适用到)"
                        r"\s*(\d{4})\s*[年\-/.]\s*(\d{1,2})?\s*[月\-/.]?(\d{1,2})?\s*日?")
START_RE = re.compile(
    r"(?:自|从)\s*(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})日?\s*起"
)

KEYWORDS = {
    "vat-levy": ("增值税", "征收率", "简易计税", "小规模纳税人"),
    "surtax-levy": ("城建税", "城市维护建设税", "教育费附加", "地方教育附加", "附加率"),
    "cit-small-micro": ("小型微利", "企业所得税", "应纳税所得额", "所得税"),
    "stamp-duty-rates": ("印花税", "印花税率", "购销合同"),
}


class CloudPolicyError(ValueError):
    """候选生成失败（不可降级时抛）。"""


# ------------------------------------------------------------------ 本地解析
def _date(year: str, month: str | None, day: str | None) -> Optional[str]:
    try:
        return dt.date(int(year), int(month or 1), int(day or 1)).isoformat()
    except ValueError:
        return None


def _rate(number_text: str, symbol: str = "%") -> Fraction:
    """「3」这种百分数前缀数字 → Fraction(3, 100)。"""
    return Fraction(number_text) / (1000 if symbol == "‰" else 100)


def _nearest_tax(text: str, start: int, end: int) -> str:
    best = ("", 10**9)
    for tax_id, words in KEYWORDS.items():
        for word in words:
            cursor = 0
            while True:
                found = text.find(word, cursor)
                if found < 0:
                    break
                if found + len(word) <= start:
                    distance = start - (found + len(word))
                elif found >= end:
                    distance = found - end
                else:
                    distance = 0
                if distance < best[1]:
                    best = (tax_id, distance)
                cursor = found + len(word)
    return best[0] if best[1] <= 80 else ""


def _tax_for_rate(text: str, start: int, end: int) -> str:
    """Assign a rate using the governing tax phrase before it."""
    delimiters = "。；;\n，,"
    clause_start = max(
        (text.rfind(delim, 0, start) + 1 for delim in delimiters),
        default=0,
    )
    clause_end_candidates = [
        text.find(delim, end) for delim in delimiters
        if text.find(delim, end) >= 0
    ]
    clause_end = min(clause_end_candidates) if clause_end_candidates else len(text)
    segment = text[clause_start:clause_end]
    local_start = start - clause_start
    local_end = end - clause_start
    best = ("", -1)
    for tax_id, words in KEYWORDS.items():
        for word in words:
            cursor = 0
            while True:
                found = segment.find(word, cursor)
                if found < 0:
                    break
                cursor = found + len(word)
                if found + len(word) > local_start:
                    continue
                # "增值税额" is usually the surtax calculation base, not a
                # statement that the nearby rate belongs to VAT itself.
                if word == "增值税" and segment.startswith("增值税额", found):
                    continue
                if local_start - (found + len(word)) <= 80 and found > best[1]:
                    best = (tax_id, found)
    if best[0]:
        return best[0]
    return _nearest_tax(segment, local_start, local_end)


def parse_policy_text(text: str) -> dict:
    """从政策原文里抠出：文号、标题、发文日、税率、阈值、有效期、涉及税种。"""
    out: dict = {"doc_no": "", "title": "", "date": "", "expires": "",
                 "source_text": str(text or ""),
                 "rates": {}, "thresholds": {}, "rate_entries": [],
                 "threshold_entries": [], "rate_markers": [], "taxes": [], "errors": []}
    if not (text or "").strip():
        out["errors"].append("政策原文为空")
        return out

    m = DOC_NO_RE.search(text)
    if m:
        out["doc_no"] = f"{m.group(1)}{m.group(2)}年第{m.group(3)}号"
        out["doc_year"] = int(m.group(2))
        out["doc_seq"] = int(m.group(3))
    else:
        loose = re.search(r"公告[^\n]{0,20}?(\d{4})[^\n]{0,10}?第?\s*(\d+)\s*号", text)
        if loose:
            out["doc_no"] = f"公告{loose.group(1)}年第{loose.group(2)}号"
            out["doc_year"] = int(loose.group(1))
            out["doc_seq"] = int(loose.group(2))
        else:
            out["errors"].append("缺文号（未匹配到「XXXX年第N号」）")

    t = TITLE_RE.search(text)
    if t:
        out["title"] = t.group(1).strip()

    d = DATE_RE.search(text)
    if d:
        parsed = _date(d.group(1), d.group(2), d.group(3))
        if parsed:
            out["date"] = parsed
        else:
            out["errors"].append(f"发文日非法：{d.group(0)}")
    else:
        out["errors"].append("缺发文日")

    ex = EXPIRES_RE.search(text)
    if ex:
        out["expires"] = _date(ex.group(1), ex.group(2), ex.group(3)) or ""
    start_date = START_RE.search(text)
    if start_date:
        out["effective_from"] = (
            _date(
                start_date.group(1),
                start_date.group(2),
                start_date.group(3),
            )
            or ""
        )

    for rule_id, words in KEYWORDS.items():
        if any(w in text for w in words):
            out["taxes"].append(rule_id)

    for match in RATE_RE.finditer(text):
        raw, symbol = match.group(1), match.group(2)
        try:
            value = _rate(raw, symbol)
            out["rates"][raw + symbol] = value
            out["rate_entries"].append({
                "raw": raw + symbol,
                "value": value,
                "start": match.start(),
                "end": match.end(),
                "tax": _tax_for_rate(text, match.start(), match.end()),
            })
        except (ValueError, ZeroDivisionError):
            out["errors"].append(f"税率无法解析：{raw}{symbol}")
    # A regional variant such as “市区7%，县城5%” shares the tax identity
    # of the preceding rate in the same sentence. Assigning it to that tax
    # makes the later uniqueness check fail closed instead of silently
    # keeping only the first/last region rate.
    for index, entry in enumerate(out["rate_entries"]):
        if entry.get("tax"):
            continue
        for previous in reversed(out["rate_entries"][:index]):
            between = text[int(previous.get("end", 0)):int(entry.get("start", 0))]
            if any(delimiter in between for delimiter in "。；;\n"):
                break
            if previous.get("tax"):
                entry["tax"] = previous["tax"]
                break
    out["rate_markers"] = [
        {"marker": item.group(0), "pos": item.start()}
        for item in re.finditer(r"调整为|调整至|减按|改为|降至|提高至|恢复按", text)
    ]

    for match in THRESHOLD_RE.finditer(text):
        metric, number, unit = match.group(1), match.group(2), match.group(3) or ""
        scale = {
            "万元": 10_000, "万": 10_000, "亿元": 100_000_000,
            "亿": 100_000_000, "元": 1, "万名": 10_000,
            "千人": 1_000, "人": 1,
        }.get(unit, 0)
        if not scale:
            out["errors"].append(f"阈值单位不明：{match.group(0)}")
            continue
        is_people = metric == "从业人数"
        people_units = {"人", "万名", "千人"}
        if (is_people and unit not in people_units) or (
            not is_people and unit in people_units
        ):
            out["errors"].append(
                f"阈值指标与单位不匹配：{match.group(0)}"
            )
            continue
        out["thresholds"][metric + unit] = float(number) * scale
        out["threshold_entries"].append({
            "raw": match.group(0),
            "value": float(number) * scale,
            "metric": metric,
            "dimension": "person" if is_people else "money",
            "unit": "人" if is_people else "元",
            "raw_unit": unit,
            "start": match.start(),
            "end": match.end(),
        })

    out["doc_no"] = (out["doc_no"] or "").strip()
    return out


# ------------------------------------------------------------------ 校验器
def validate_candidate(pack: dict) -> list:
    """强校验：返回错误列表（空 = 可提为候选）。"""
    errors: list = []
    if not isinstance(pack, dict):
        return ["pack 不是对象"]

    unknown = set(pack) - PACK_KEYS
    if unknown:
        errors.append(f"幻觉字段（pack）：{sorted(unknown)}")
    for key in ("pack_id", "version", "issued_at", "effective_from"):
        if not str(pack.get(key) or "").strip():
            errors.append(f"缺必填：{key}")
    for key in ("issued_at", "effective_from", "effective_to"):
        value = str(pack.get(key) or "").strip()
        if value and not _valid_date(value):
            errors.append(f"{key} 日期非法：{value}")
    pack_eff = str(pack.get("effective_from") or "").strip()
    pack_to = str(pack.get("effective_to") or "").strip()
    if (
        _valid_date(pack_eff)
        and _valid_date(pack_to)
        and pack_to <= pack_eff
    ):
        errors.append("包失效日必须晚于生效日")

    basis = pack.get("basis")
    if not isinstance(basis, list) or not basis:
        errors.append("basis 不能为空（政策依据必填）")
        basis = []
    for i, item in enumerate(basis):
        if not isinstance(item, dict):
            errors.append(f"basis[{i}] 不是对象")
            continue
        bad = set(item) - BASIS_KEYS
        if bad:
            errors.append(f"幻觉字段（basis[{i}]）：{sorted(bad)}")
        doc_no = str(item.get("doc_no") or "").strip()
        if not doc_no:
            errors.append(f"basis[{i}] 缺文号")
        seq = re.search(r"年第\s*(\d+)\s*号", doc_no)
        if not re.search(r"\d{4}\s*年第\s*\d+\s*号", doc_no):
            errors.append(f"basis[{i}] 文号格式不对：{doc_no}")
        elif seq is not None and int(seq.group(1)) > MAX_DOC_NO:
            errors.append(f"basis[{i}] 文号序号超范围：{doc_no}")
        date = str(item.get("date") or "").strip()
        if not date:
            errors.append(f"basis[{i}] 缺发文日")
        elif not _valid_date(date):
            errors.append(f"basis[{i}] 发文日非法：{date}")
        expires = str(item.get("expires") or "").strip()
        if expires and not _valid_date(expires):
            errors.append(f"basis[{i}] 有效期非法：{expires}")
        if date and expires and expires < date:
            errors.append(f"basis[{i}] 有效期早于发文日")

    rules = pack.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("rules 不能为空（提取不出规则 = 没有可生效的东西）")
        rules = []
    seen_ids: set = set()
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            errors.append(f"rules[{i}] 不是对象")
            continue
        bad = set(rule) - RULE_KEYS
        if bad:
            errors.append(f"幻觉字段（rules[{i}]）：{sorted(bad)}")
        kind = str(rule.get("kind") or "")
        if kind not in PACK_KINDS:
            errors.append(f"rules[{i}] 未知 kind：{kind}")
        rule_id = str(rule.get("rule_id") or "")
        if rule_id not in RULE_IDS:
            errors.append(f"rules[{i}] 未知 rule_id：{rule_id}")
        elif rule_id in seen_ids:
            errors.append(f"rules[{i}] rule_id 重复：{rule_id}")
        elif (
            kind in PACK_KINDS
            and rule_id in ALLOWED_PACK_KINDS_BY_RULE
            and kind not in ALLOWED_PACK_KINDS_BY_RULE[rule_id]
        ):
            errors.append(
                f"rules[{i}] rule_id 与 kind 不兼容：{rule_id}/{kind}"
            )
        seen_ids.add(rule_id)
        body = rule.get("body")
        if not isinstance(body, dict) or not body:
            errors.append(f"rules[{i}] body 不能为空")
            continue
        bad_body = set(body) - BODY_KEYS
        if bad_body:
            errors.append(f"幻觉字段（rules[{i}].body）：{sorted(bad_body)}")
        if (
            rule_id in ALLOWED_PACK_KINDS_BY_RULE
            and kind in ALLOWED_INCOMING_KEYS_BY_KIND
        ):
            unexpected = sorted(
                set(body) - ALLOWED_INCOMING_KEYS_BY_KIND[kind]
            )
            if unexpected:
                errors.append(
                    f"rules[{i}] kind={kind} 携带未授权字段：{unexpected}"
                )
        errors.extend(_validate_body(rule_id, kind, body, errors_prefix=f"rules[{i}]"))
        eff = str(rule.get("effective_from") or "")
        if eff and not _valid_date(eff):
            errors.append(f"rules[{i}] 生效日非法：{eff}")
        issued = str(pack.get("issued_at") or "")
        if eff and issued and eff < issued:
            errors.append(f"rules[{i}] 生效日早于发文日：{eff} < {issued}")
        rule_to = str(rule.get("effective_to") or "")
        if rule_to and not _valid_date(rule_to):
            errors.append(f"rules[{i}] 失效日非法：{rule_to}")
        if eff and rule_to and rule_to < eff:
            errors.append(f"rules[{i}] 失效日早于生效日")
        effective_start = max(pack_eff, eff) if pack_eff and eff else (pack_eff or eff)
        effective_end = min(
            [value for value in (pack_to, rule_to) if value]
        ) if (pack_to or rule_to) else ""
        if (
            effective_start
            and effective_end
            and _valid_date(effective_start)
            and _valid_date(effective_end)
            and effective_end <= effective_start
        ):
            errors.append(
                f"rules[{i}] 有效窗口为空：{effective_start}–{effective_end}"
            )

    eff_from = str(pack.get("effective_from") or "")
    issued = str(pack.get("issued_at") or "")
    if eff_from and issued and eff_from < issued:
        errors.append(f"包生效日早于发文日：{eff_from} < {issued}")
    year = str(pack.get("issued_at") or "")[:4]
    doc_years = [str(b.get("date") or "")[:4] for b in basis
                 if isinstance(b, dict) and b.get("date")]
    if year.isdigit():
        issued_year = int(year)
        for y in doc_years:
            if not y.isdigit():
                continue
            doc_year = int(y)
            if doc_year > issued_year:
                errors.append(f"文号年份晚于发文年份（{y} > {year}，疑似幻觉）")
            elif issued_year - doc_year > YEAR_TOLERANCE:
                errors.append(f"文号年份过早（{y} vs {year}，疑似幻觉文号）")
    return errors


def _valid_date(value: str) -> bool:
    return _date(value[:4], value[5:7] if len(value) >= 7 else None,
                 value[8:10] if len(value) >= 10 else None) == value[:10]


def _validate_body(rule_id: str, kind: str, body: dict,
                   errors_prefix: str) -> list:
    errors: list = []
    if kind != "TAX_RATE" and any(
        key in body for key in (
            "rate", "levy_rate", "surcharge_rate", "cit_rate",
            "stamp_rate", "ratio", "loan_rate",
        )
    ):
        errors.append(f"{errors_prefix} {kind} 规则不允许携带税率字段")
    if kind == "THRESHOLD" and "threshold" not in body:
        errors.append(f"{errors_prefix} THRESHOLD 缺 threshold")
    if kind == "TAX_RATE":
        raw = body.get("rate")
        if raw is None:
            errors.append(f"{errors_prefix} 缺 rate")
        else:
            try:
                value = Fraction(str(raw))
            except (ValueError, ZeroDivisionError):
                errors.append(f"{errors_prefix} rate 无法解析：{raw}")
                value = None
            if value is not None:
                if value < 0:
                    errors.append(f"{errors_prefix} rate 为负：{value}")
                if value > MAX_RATE:
                    errors.append(f"{errors_prefix} rate 超上限 {MAX_RATE}：{value}")
    elif kind == "THRESHOLD":
        errors.extend(
            validate_threshold_contract(
                rule_id,
                body,
                prefix=errors_prefix,
            )
        )
    elif kind == "POLICY_WINDOW":
        if not body.get("expires") and not body.get("window"):
            errors.append(f"{errors_prefix} POLICY_WINDOW 缺 expires/window")
    elif kind == "QUALIFICATION":
        if not body.get("applies_to") and not body.get("note"):
            errors.append(f"{errors_prefix} QUALIFICATION 缺 applies_to/note")
    return errors


# ------------------------------------------------------------------ 组装
def _auto_pack_id(doc_no: str, issued: str) -> str:
    seed = f"{doc_no}|{issued}".encode("utf-8")
    slug = re.sub(r"[^0-9A-Za-z]+", "-", doc_no).strip("-").lower()[:24]
    return f"pack-{slug or hashlib.sha1(seed).hexdigest()[:8]}"


def _rate_str(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def rules_from_text(parsed: dict) -> list:
    """按原文里出现的税种与数字，拼出规则体（rate 用分数串，与 M4 桥接同构）。"""
    rules: list = []
    rate_entries = parsed.get("rate_entries") or []
    text = str(parsed.get("source_text") or "")

    def rate_for(rule_id: str):
        assigned = []
        if rate_entries:
            assigned = [
                item for item in rate_entries
                if str(item.get("tax") or "") == rule_id
            ]
        elif rule_id in (parsed.get("taxes") or []) and len(parsed.get("rates") or {}) == 1:
            raw, value = next(iter((parsed.get("rates") or {}).items()))
            assigned = [{"raw": raw, "value": value}]
        if not assigned:
            return None
        markers = parsed.get("rate_markers") or []
        marked = []
        for item in assigned:
            item_start = int(item.get("start", -1))
            clause_start = max(
                (
                    text.rfind(delim, 0, item_start) + 1
                    for delim in "。；;\n，,"
                ),
                default=0,
            )
            prior = [
                m for m in markers
                if clause_start <= int(m.get("pos", 0)) < item_start
            ]
            if prior:
                nearest = max(prior, key=lambda marker: int(marker["pos"]))
                if int(item["start"]) - int(nearest["pos"]) <= 80:
                    marked.append((int(nearest["pos"]), int(item["start"]), item))
        if marked:
            marked.sort(key=lambda row: (row[0], row[1]))
            marked_values = {item[2]["value"] for item in marked}
            if len(marked_values) != 1:
                parsed.setdefault("errors", []).append(
                    f"{rule_id} 的同一调整语义对应多个不同税率，"
                    "无法唯一确定适用范围"
                )
                return None
            selected = marked[-1][2]
            marker_pos = marked[-1][0]
            old_base_count = 0
            unexpected_rate = False
            for item in assigned:
                if item is selected or item.get("value") == selected.get("value"):
                    continue
                item_start = int(item.get("start", 0))
                sentence_start = max(
                    (text.rfind(delim, 0, marker_pos) + 1 for delim in "。；;\n"),
                    default=0,
                )
                between = text[int(item.get("end", 0)):marker_pos + 4]
                if not (
                    sentence_start <= item_start < marker_pos
                    and len(between) <= 40
                    and any(word in between for word in ("由", "减按", "调整为", "调整至", "改为"))
                ):
                    unexpected_rate = True
                    break
                old_base_count += 1
            if unexpected_rate or old_base_count > 1:
                parsed.setdefault("errors", []).append(
                    f"{rule_id} 存在未标记税率与调整后税率并存，无法确定适用范围"
                )
                return None
            return marked[-1][2]
        if len({item["value"] for item in assigned}) > 1:
            # Multiple distinct rates without an explicit adjustment marker
            # cannot be ordered safely by magnitude.
            parsed.setdefault("errors", []).append(
                f"{rule_id} 存在多个不同税率，无法唯一确定，请人工补充适用范围"
            )
            return None
        assigned.sort(key=lambda item: item["value"])
        return assigned[0]

    for rule_id in parsed.get("taxes") or []:
        selected = rate_for(rule_id)
        if rule_id == "vat-levy" and selected:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(selected["value"]),
                                   "note": f"征收率 {selected['raw']}（自动提取）"}})
            sale_entries = [
                item for item in (parsed.get("threshold_entries") or [])
                if item.get("metric") in {"销售额", "营业额"}
                and item.get("dimension") == "money"
            ]
            if sale_entries:
                parsed.setdefault("errors", []).append(
                    "同一原文同时包含征收率与销售额阈值，请人工拆分并确认"
                )
        elif rule_id == "vat-levy":
            sale_entries = [
                item for item in (parsed.get("threshold_entries") or [])
                if item.get("metric") in {"销售额", "营业额"}
                and item.get("dimension") == "money"
            ]
            periods = []
            for item in sale_entries:
                local = text[max(0, int(item.get("start", 0)) - 24):
                             int(item.get("start", 0)) + 32]
                if "季度" in local or "按季" in local:
                    periods.append("按季")
                elif (
                    "月度" in local or "每月" in local or "按月" in local
                    or "月销售" in local
                ):
                    periods.append("按月")
            source_text = str(parsed.get("source_text") or "")
            exempt_semantics = any(
                word in source_text
                for word in ("免征", "免税", "起征点", "减征范围")
            )
            local_ok = all(
                any(
                    word in source_text[
                        max(0, int(entry.get("start", 0)) - 45):
                        int(entry.get(
                            "end",
                            int(entry.get("start", 0))
                            + len(str(entry.get("raw") or "")),
                        )) + 45
                    ]
                    for word in ("免征", "免税", "起征点", "减征范围")
                )
                and not any(
                    word in source_text[
                        max(0, int(entry.get("start", 0)) - 45):
                        int(entry.get(
                            "end",
                            int(entry.get("start", 0))
                            + len(str(entry.get("raw") or "")),
                        )) + 45
                    ]
                    for word in ("报送", "登记", "统计", "举例", "不含税销售额")
                )
                and not re.search(
                    r"(?<![<≤])<(?!=)",
                    source_text[
                        int(entry.get("start", 0)):
                        int(entry.get(
                            "end",
                            int(entry.get("start", 0))
                            + len(str(entry.get("raw") or "")),
                        )) + 10
                    ],
                )
                for entry in sale_entries
            )
            if sale_entries and (not exempt_semantics or not local_ok):
                parsed.setdefault("errors", []).append(
                    "销售额阈值缺少免征/免税语义，不能编译为免征额度"
                )
            elif sale_entries and len(sale_entries) == 1 and len(set(periods)) == 1:
                rules.append({
                    "rule_id": rule_id,
                    "kind": "THRESHOLD",
                    "body": {
                        "threshold": float(sale_entries[0]["value"]),
                        "unit": "元",
                        "period": periods[0],
                        "note": f"{sale_entries[0]['metric']}免税额度（自动提取）",
                    },
                })
        elif rule_id == "surtax-levy" and selected:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(selected["value"]),
                                   "note": f"附加率 {selected['raw']}（自动提取）"}})
        elif rule_id == "cit-small-micro":
            body: dict = {"note": "小型微利所得优惠（自动提取）"}
            threshold_entries = parsed.get("threshold_entries") or []
            if threshold_entries:
                preferred = [
                    item for item in threshold_entries
                    if item.get("metric") in {"年应纳税所得额", "应纳税所得额"}
                    and item.get("dimension") == "money"
                ]
                if preferred:
                    body["threshold"] = preferred[0]["value"]
                    body["unit"] = "元"
            else:
                for _key, value in (parsed.get("thresholds") or {}).items():
                    body["threshold"] = value
                    body["unit"] = "元"
                    break
            if "threshold" in body:
                rules.append({"rule_id": rule_id, "kind": "THRESHOLD", "body": body})
        elif rule_id == "stamp-duty-rates" and selected:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(selected["value"]),
                                   "note": f"印花税 {selected['raw']}（自动提取）"}})
    return rules


def _rate_sort_key(value: Fraction):
    return (0, value) if value <= Fraction(3, 100) else (1, value)


def build_candidate(text: str, *, llm: Optional[dict] = None, source: str = "cloud",
                    device: str = "", issued_at: str = "",
                    effective_from: str = "") -> dict:
    """原文 → 候选包 + 校验结果。

    `llm` 是云端模型的输出（`{"pack": {...}}` 或 `{"error": ...}`）；
    云端字段过不了校验就整体回落到本地解析器，并把原因记进 `errors`。
    """
    parsed = parse_policy_text(text)
    local_pack = _local_pack(parsed, issued_at=issued_at,
                             effective_from=effective_from, source=source)
    local_errors = validate_candidate(local_pack)

    llm_pack = (llm or {}).get("pack") if isinstance(llm, dict) else None
    degraded = bool(isinstance(llm, dict) and llm.get("error"))
    errors = list(parsed["errors"])
    if llm_pack:
        llm_pack = _normalize_pack(llm_pack, parsed, source=source)
        llm_errors = validate_candidate(llm_pack)
        if not llm_errors:
            return {"pack": llm_pack, "errors": errors,
                    "blocking_errors": errors, "degraded": degraded,
                    "source": source, "device": device,
                    "sha256": pack_sha256(llm_pack), "used": "llm"}
        errors.extend(f"云端候选被拒：{e}" for e in llm_errors)
        errors.extend(local_errors)
    else:
        errors.extend(local_errors)
        degraded = degraded or True
    return {"pack": local_pack, "errors": errors,
            "blocking_errors": errors, "degraded": True,
            "source": source, "device": device,
            "sha256": pack_sha256(local_pack) if not local_errors else "",
            "used": "local"}


def _local_pack(parsed: dict, *, issued_at: str, effective_from: str,
                source: str) -> dict:
    issued = issued_at or parsed.get("date") or ""
    effective = effective_from or parsed.get("effective_from") or issued
    effective_to = ""
    if parsed.get("expires"):
        try:
            # Human policy wording "执行至 YYYY-MM-DD" is inclusive; the
            # execution engine stores a half-open effective_to boundary.
            effective_to = (
                dt.date.fromisoformat(parsed["expires"]) + dt.timedelta(days=1)
            ).isoformat()
        except ValueError:
            effective_to = ""
    basis = []
    if parsed.get("doc_no"):
        basis.append({"doc_no": parsed["doc_no"],
                      "title": parsed.get("title") or parsed["doc_no"],
                      "date": issued or parsed.get("date") or "",
                      **({"expires": parsed["expires"]} if parsed.get("expires") else {})})
    pack = {
        "pack_id": _auto_pack_id(parsed.get("doc_no", ""), issued),
        "version": (issued[:7] or "draft").replace("-", "."),
        "issued_at": issued,
        "effective_from": effective,
        **({"effective_to": effective_to} if effective_to else {}),
        "basis": basis,
        "rules": rules_from_text(parsed),
        "note": f"云端候选（{source}）",
        "source": source,
    }
    return {k: v for k, v in pack.items() if k in PACK_KEYS}


def _normalize_pack(pack: dict, parsed: dict, *, source: str) -> dict:
    """云端输出补齐/纠正：文号、发文日、pack_id、version、sha256。"""
    out = dict(pack)
    basis = out.get("basis") or []
    if basis and isinstance(basis[0], dict):
        first = dict(basis[0])
        if not first.get("doc_no") and parsed.get("doc_no"):
            first["doc_no"] = parsed["doc_no"]
        if parsed.get("date") or not first.get("date"):
            first["date"] = parsed["date"]
        basis[0] = first
    out["basis"] = basis
    normalized_rules = []
    for rule in out.get("rules") or []:
        if not isinstance(rule, dict):
            normalized_rules.append(rule)
            continue
        copied = dict(rule)
        body = dict(copied.get("body") or {}) if isinstance(copied.get("body"), dict) else copied.get("body")
        if copied.get("kind") == "TAX_RATE" and isinstance(body, dict):
            raw_rate = str(body.get("rate") or "").strip()
            try:
                if raw_rate.endswith("%"):
                    body["rate"] = _rate_str(Fraction(raw_rate[:-1]) / 100)
                elif raw_rate.endswith("‰"):
                    body["rate"] = _rate_str(Fraction(raw_rate[:-1]) / 1000)
            except (ValueError, ZeroDivisionError):
                pass
        if (
            copied.get("kind") == "THRESHOLD"
            and isinstance(body, dict)
            and str(body.get("unit") or "") in {"万元", "亿元"}
        ):
            raw_threshold = body.get("threshold")
            valid_raw_number = (
                not isinstance(raw_threshold, bool)
                and isinstance(raw_threshold, (int, float))
                and math.isfinite(float(raw_threshold))
            )
            try:
                if not valid_raw_number:
                    raise TypeError("原始 threshold 类型非法")
                scale = 10_000 if body.get("unit") == "万元" else 100_000_000
                body["threshold"] = float(raw_threshold) * scale
                body["unit"] = "元"
            except (KeyError, TypeError, ValueError):
                # Leave the invalid raw value/unit intact so the shared
                # candidate validator rejects it instead of laundering a
                # bool or string into a legal numeric threshold.
                pass
        copied["body"] = body
        normalized_rules.append(copied)
    if "rules" in out:
        out["rules"] = normalized_rules
    if parsed.get("date"):
        out["issued_at"] = parsed["date"]
    elif not out.get("issued_at"):
        out["issued_at"] = ""
    if parsed.get("effective_from"):
        out["effective_from"] = parsed["effective_from"]
    elif not out.get("effective_from"):
        out["effective_from"] = out.get("issued_at") or ""
    if parsed.get("expires"):
        try:
            out["effective_to"] = (
                dt.date.fromisoformat(parsed["expires"])
                + dt.timedelta(days=1)
            ).isoformat()
        except ValueError:
            pass
    elif isinstance(out.get("effective_to"), str):
        out["effective_to"] = out["effective_to"].strip() or None
        if out["effective_to"] is None:
            out.pop("effective_to", None)
    if not out.get("pack_id"):
        out["pack_id"] = _auto_pack_id(str(basis[0].get("doc_no", "")) if basis else "",
                                       str(out.get("issued_at") or ""))
    if not out.get("version"):
        out["version"] = str(out.get("issued_at") or "draft")[:7].replace("-", ".")
    out.setdefault("source", source)
    out["note"] = str(out.get("note") or "") + f"（云端 {source}）"
    return {k: v for k, v in out.items() if k in PACK_KEYS}


# ------------------------------------------------------------------ 云端调用
def llm_candidate(text: str, *, model: str = "hermes-current",
                  base_url: str = "http://127.0.0.1:8010/v1", api_key: str = "",
                  timeout: float = 120.0) -> dict:
    """调 broker 要一份 JSON 候选。任何异常都转成 `{"error": ...}`（降级用）。"""
    system = (
        "你是小微企业会计政策助理。读政策原文，只输出一个 JSON 对象，不要 markdown、"
        "不要解释。结构：\n"
        '{"pack_id": str, "version": str, "issued_at": "YYYY-MM-DD", '
        '"effective_from": "YYYY-MM-DD", "effective_to": str|null, '
        '"basis": [{"doc_no": str, "title": str, "date": "YYYY-MM-DD", '
        '"expires": str|null, "url": "https://*.gov.cn/..."}], '
        '"rules": [{"rule_id": str, "kind": str, "body": dict, "note": str}]}\n'
        f"kind 只能是 {sorted(PACK_KINDS)}；rule_id 只能是 {sorted(RULE_IDS)}。\n"
        "TAX_RATE 的 body.rate 用 \"1/100\" 这种分数串或百分数；"
        "THRESHOLD 的 body.threshold 用数字、body.unit 用 元/万元/亿元/人。\n"
        "文号和 basis.url 必须是原文里出现过的，不许编；"
        "URL 必须为 https 官方 .gov.cn 地址。提取不出就返回空 rules。"
    )
    payload = {"model": model, "temperature": 0,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": text[:12000]}],
               "chat_template_kwargs": {"enable_thinking": False}}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        return {"error": f"broker 不可达：{exc.reason}"}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return {"error": f"响应缺 choices：{json.dumps(body, ensure_ascii=False)[:200]}"}
    pack = _extract_json(content)
    if pack is None:
        return {"error": f"模型输出不是合法 JSON：{content[:200]}"}
    return {"pack": pack, "usage": body.get("usage") or {},
            "model": body.get("model") or model}


def _extract_json(content: str) -> Optional[dict]:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def main(argv: Optional[list] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="政策原文 → 候选包")
    ap.add_argument("text", nargs="?", help="政策原文（缺省读 stdin 或 --file）")
    ap.add_argument("--file", type=Path)
    ap.add_argument("--ledger", type=Path, help="给了就 propose 成候选（PENDING）")
    ap.add_argument("--source", default="cloud")
    ap.add_argument("--device", default="")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--base-url", default="http://127.0.0.1:8010/v1")
    ap.add_argument("--model", default="hermes-current")
    args = ap.parse_args(argv)

    text = args.text
    if args.file:
        text = args.file.read_text(encoding="utf-8")
    elif text is None:
        text = "" if __import__("sys").stdin.isatty() else __import__("sys").stdin.read()

    llm = None
    if not args.no_llm and (text or "").strip():
        llm = llm_candidate(text, model=args.model, base_url=args.base_url)
    result = build_candidate(text or "", llm=llm, source=args.source,
                             device=args.device)
    if args.ledger:
        from ledger import Ledger
        from policy_pack import PolicyPackStore
        led = Ledger(args.ledger)
        try:
            store = PolicyPackStore(led)
            cid = store.propose(
                result["pack"], source=args.source,
                extra_errors=result.get("blocking_errors") or result.get("errors") or [],
                refs=result.get("source_refs") or [],
            )
            result["candidate_id"] = cid if isinstance(cid, str) else cid.get("id")
        finally:
            led.close()
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
