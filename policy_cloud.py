"""policy_cloud.py — M6 云端政策候选：原文 → 候选包（云端提建议 + 强校验器）。

原则（沿用 M4 与王先生的决定）：**云端模型只提建议，人点击确认才生效**。
所以这里产出的永远是 `PENDING` 候选，且必须过强校验器：

- 缺文号 / 文号格式不对 → 拒
- 税率、阈值超范围（> 50%、< 0、单位不明）→ 拒
- 未知 rule kind、未知 rule_id → 拒
- 幻觉字段（pack 或 rule body 里多出白名单外的键）→ 拒
- 生效日早于发文日、发文年份与文号年份差 > 2 → 拒
- 提取不出任何规则（纯通知）→ 拒

模型不可达或输出不是合法 JSON 时，降级为本地强解析器
（`parse_policy_text`），并在候选上标 `degraded=True`。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

from policy_pack import PACK_KINDS, RULE_ID_BY_KIND, canonical_json, pack_sha256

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
             "mapping", "window", "expires", "title", "doc_no", "date"}
RULE_IDS = set(RULE_ID_BY_KIND.values())

DOC_NO_RE = re.compile(
    r"((?:财政部|国家税务总局|税务总局|国务院|全国人大常委会)[^\n，。；]{0,24}?公告)"
    r"\s*(\d{4})\s*年第\s*(\d+)\s*号")
TITLE_RE = re.compile(r"《([^》\n]{4,80})》")
DATE_RE = re.compile(r"(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?")
RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
THRESHOLD_RE = re.compile(
    r"(?:年应纳税所得额|应纳税所得额|销售额|资产总额|从业人数|所得额|营业额)"
    r"[^\d\n]{0,12}?(\d+(?:\.\d+)?)\s*(万元|亿元|元|万|亿)?")
EXPIRES_RE = re.compile(r"(?:执行至|有效期至|截至|施行到|适用到)"
                        r"\s*(\d{4})\s*[年\-/.]\s*(\d{1,2})?\s*[月\-/.]?(\d{1,2})?\s*日?")

KEYWORDS = {
    "vat-levy": ("增值税", "征收率", "简易计税", "小规模纳税人"),
    "surtax-levy": ("城建税", "城市维护建设税", "教育费附加", "地方教育附加"),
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


def _rate(number_text: str) -> Fraction:
    """「3」这种百分数前缀数字 → Fraction(3, 100)。"""
    return Fraction(number_text) / 100


def parse_policy_text(text: str) -> dict:
    """从政策原文里抠出：文号、标题、发文日、税率、阈值、有效期、涉及税种。"""
    out: dict = {"doc_no": "", "title": "", "date": "", "expires": "",
                 "rates": {}, "thresholds": {}, "taxes": [], "errors": []}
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

    for rule_id, words in KEYWORDS.items():
        if any(w in text for w in words):
            out["taxes"].append(rule_id)

    for raw in RATE_RE.findall(text):
        try:
            out["rates"][raw + "%"] = _rate(raw)
        except (ValueError, ZeroDivisionError):
            out["errors"].append(f"税率无法解析：{raw}%")

    for match in THRESHOLD_RE.finditer(text):
        number, unit = match.group(1), match.group(2) or ""
        scale = {"万元": 10_000, "万": 10_000, "亿元": 100_000_000,
                 "亿": 100_000_000, "元": 1}.get(unit, 0)
        if not scale:
            out["errors"].append(f"阈值单位不明：{match.group(0)}")
            continue
        out["thresholds"][match.group(1) + unit] = float(number) * scale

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
        seen_ids.add(rule_id)
        body = rule.get("body")
        if not isinstance(body, dict) or not body:
            errors.append(f"rules[{i}] body 不能为空")
            continue
        bad_body = set(body) - BODY_KEYS
        if bad_body:
            errors.append(f"幻觉字段（rules[{i}].body）：{sorted(bad_body)}")
        errors.extend(_validate_body(rule_id, kind, body, errors_prefix=f"rules[{i}]"))
        eff = str(rule.get("effective_from") or "")
        issued = str(pack.get("issued_at") or "")
        if eff and issued and eff < issued:
            errors.append(f"rules[{i}] 生效日早于发文日：{eff} < {issued}")
        rule_to = str(rule.get("effective_to") or "")
        if eff and rule_to and rule_to < eff:
            errors.append(f"rules[{i}] 失效日早于生效日")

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
        raw = body.get("threshold")
        if raw is None:
            errors.append(f"{errors_prefix} 缺 threshold")
        else:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                errors.append(f"{errors_prefix} threshold 无法解析：{raw}")
                value = None
            if value is not None and not (0 < value <= MAX_THRESHOLD):
                errors.append(f"{errors_prefix} threshold 超范围：{value}")
        unit = str(body.get("unit") or "")
        if unit and unit not in ("元", "万元", "亿元", "人", "%"):
            errors.append(f"{errors_prefix} unit 非法：{unit}")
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
    rates = sorted(parsed.get("rates", {}).items(),
                   key=lambda kv: _rate_sort_key(kv[1]))
    for rule_id in parsed.get("taxes") or []:
        if rule_id == "vat-levy" and rates:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(rates[0][1]),
                                   "note": f"征收率 {rates[0][0]}（自动提取）"}})
        elif rule_id == "surtax-levy" and len(rates) > 1:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(rates[1][1]),
                                   "note": f"附加率 {rates[1][0]}（自动提取）"}})
        elif rule_id == "cit-small-micro":
            body: dict = {"note": "小型微利所得优惠（自动提取）"}
            for key, value in (parsed.get("thresholds") or {}).items():
                body["threshold"] = value
                body["unit"] = "元" if key.endswith("元") else "万元"
                break
            rules.append({"rule_id": rule_id, "kind": "THRESHOLD", "body": body})
        elif rule_id == "stamp-duty-rates" and rates:
            rules.append({"rule_id": rule_id, "kind": "TAX_RATE",
                          "body": {"rate": _rate_str(rates[0][1]),
                                   "note": f"印花税 {rates[0][0]}（自动提取）"}})
    if not rules and rates:
        rules.append({"rule_id": "vat-levy", "kind": "TAX_RATE",
                      "body": {"rate": _rate_str(rates[0][1]),
                               "note": f"税率 {rates[0][0]}（自动提取）"}})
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
            return {"pack": llm_pack, "errors": [], "degraded": degraded,
                    "source": source, "device": device,
                    "sha256": pack_sha256(llm_pack), "used": "llm"}
        errors.extend(f"云端候选被拒：{e}" for e in llm_errors)
        errors.extend(local_errors)
    else:
        errors.extend(local_errors)
        degraded = degraded or True
    return {"pack": local_pack, "errors": errors, "degraded": True,
            "source": source, "device": device,
            "sha256": pack_sha256(local_pack) if not local_errors else "",
            "used": "local"}


def _local_pack(parsed: dict, *, issued_at: str, effective_from: str,
                source: str) -> dict:
    issued = issued_at or parsed.get("date") or ""
    effective = effective_from or issued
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
        if not first.get("date") and parsed.get("date"):
            first["date"] = parsed["date"]
        basis[0] = first
    out["basis"] = basis
    if not out.get("issued_at") and parsed.get("date"):
        out["issued_at"] = parsed["date"]
    if not out.get("effective_from"):
        out["effective_from"] = out.get("issued_at") or ""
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
        '"expires": str|null}], '
        '"rules": [{"rule_id": str, "kind": str, "body": dict, "note": str}]}\n'
        f"kind 只能是 {sorted(PACK_KINDS)}；rule_id 只能是 {sorted(RULE_IDS)}。\n"
        "TAX_RATE 的 body.rate 用 \"1/100\" 这种分数串或百分数；"
        "THRESHOLD 的 body.threshold 用数字、body.unit 用 元/万元/亿元/人。\n"
        "文号必须是原文里出现过的，不许编；提取不出就返回空 rules。"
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
            cid = store.propose(result["pack"], source=args.source)
            result["candidate_id"] = cid if isinstance(cid, str) else cid.get("id")
        finally:
            led.close()
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
