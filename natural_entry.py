#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Turn a colloquial business sentence into a reviewable two-line voucher."""

import hashlib
import json
import math
import re
import uuid
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Dict, Optional

from account_catalog import load_account_catalog


REVENUE_CODES = {"5001", "5051", "5111", "5301"}
EXPENSE_CODES = {"5401", "5403", "5601", "5602", "5603", "5711", "5801"}
LIABILITY_CODES = {"2001", "2201", "2202", "2203", "2211", "2221", "2241", "2501"}
EQUITY_CODES = {"3001", "3002", "3103", "3104"}
SUPPORTED_PRIMARY_CODES = (
    REVENUE_CODES
    | EXPENSE_CODES
    | LIABILITY_CODES
    | EQUITY_CODES
    | {"1122", "1123", "1221", "1401", "1405", "1601", "1602", "1701", "1702"}
)


@lru_cache(maxsize=1)
def _official_codes() -> set[str]:
    return {
        str(account.get("code") or "")
        for account in load_account_catalog().get("accounts", [])
    }
BUSINESS_CONTENT_WORDS = (
    "购买", "采购", "买了", "费用", "服务", "会员", "订阅", "办公",
    "差旅", "招待", "培训", "会议", "销售", "收入", "成本", "资产",
)
SETTLEMENT_PHRASES = (
    "老板垫付", "股东垫付", "法人垫付", "个人垫付", "自己先付",
    "微信支付", "支付宝支付", "银行卡支付", "公司卡支付", "现金支付",
    "客户未付款", "对方未付款", "未收款", "未付款",
)


def _subject_code(subject: str) -> str:
    match = re.match(r"\s*(\d{4})(?!\d)", str(subject or ""))
    return match.group(1) if match else ""


def _scaled_amount(number: str, unit: str = "") -> float:
    value = _parse_number(str(number))
    if unit in {"万", "万元"}:
        value *= 10000
    elif unit in {"千", "千元"}:
        value *= 1000
    return round(value, 2)


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _parse_number(value: str) -> float:
    text = str(value or "").strip()
    negative = False
    parenthesized = False
    if (
        (text.startswith("(") and text.endswith(")"))
        or (text.startswith("（") and text.endswith("）"))
    ):
        negative = True
        parenthesized = True
        text = text[1:-1].strip()
    if text[:1] in {"-", "－", "−", "﹣", "负", "+", "＋"}:
        if parenthesized:
            raise ValueError(f"金额括号与正负号冲突：{value!r}")
        if text[0] in {"-", "－", "−", "﹣", "负"}:
            negative = True
        text = text[1:].strip()
    if "," in text and not re.fullmatch(
        r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.\d+)?", text
    ):
        raise ValueError(f"金额千分位格式非法：{value!r}")
    if re.fullmatch(r"[0-9][0-9,]*(?:\.\d+)?", text):
        numeric = float(text.replace(",", ""))
        return -numeric if negative else numeric
    decimal_parts = re.split(r"[点.]", text, maxsplit=1)
    if len(decimal_parts) == 2:
        whole = _parse_number(decimal_parts[0])
        fraction_text = decimal_parts[1]
        if not fraction_text or any(ch not in _CN_DIGITS for ch in fraction_text):
            raise ValueError(f"无法解析金额数字：{value!r}")
        fraction = int("".join(str(_CN_DIGITS[ch]) for ch in fraction_text))
        numeric = whole + fraction / (10 ** len(fraction_text))
        return -numeric if negative else numeric
    total, section, number = 0, 0, 0
    for char in text:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
        elif char in {"十", "百", "千"}:
            unit = {"十": 10, "百": 100, "千": 1000}[char]
            section += (number or 1) * unit
            number = 0
        elif char == "万":
            section += number
            total += (section or 1) * 10000
            section, number = 0, 0
        else:
            raise ValueError(f"无法解析金额数字：{value!r}")
    numeric = float(total + section + number)
    return -numeric if negative else numeric


_CN_DIGITS_TEXT = "零一二两三四五六七八九"
_CN_NUMBER_PATTERN = (
    r"[零一二两三四五六七八九十百千万]+"
    r"(?:点[零一二两三四五六七八九]+)?"
)
_NUMBER_PATTERN = (
    r"(?:[0-9][0-9,]*(?:\.\d+)?|" + _CN_NUMBER_PATTERN + r")"
)
_SIGNED_NUMBER_PATTERN = (
    r"(?:[（(]\s*)?[+\-＋－−﹣负]?\s*(?:"
    + _NUMBER_PATTERN
    + r")(?:\s*[）)]|(?<=[+\-＋－−﹣负0-9零一二两三四五六七八九十百千万.])[）)])?"
)
_LABELED_AMOUNT_RE = re.compile(
    r"(价税合计|不含税销售额|不含税金额|不含税总额|不含税价|未税金额|未税价|"
    r"含税总额|含税金额|含税价|其中税额|税额|合计|共计|总计|总额|金额)"
    r"\s*[:：]?\s*(?P<number>"
    + _SIGNED_NUMBER_PATTERN
    + r")\s*(万元|千元|万|千|元|块钱|块)?"
)


def _cents(value: float) -> int:
    return int(round(float(value) * 100))


def _normalize_mixed_amounts(text: str) -> str:
    """Expand forms such as 1万2千元 before any amount tokenizer runs."""
    normalized = re.sub(
        r"([+\-＋－−﹣负])\s*([￥¥])", r"\2\1", str(text or "")
    )
    normalized = re.sub(r"[（(]\s*([￥¥])", r"\1（", normalized)
    pattern = re.compile(
        r"(?<![\d.])"
        r"(?P<sign>[+\-＋－−﹣负]?)"
        r"(?P<wan>[0-9][0-9,]*(?:\.\d+)?)万\s*"
        r"(?P<qian>[0-9][0-9,]*(?:\.\d+)?)千"
    )

    def replace(match):
        sign = -1 if match.group("sign") in {"-", "－", "−", "﹣", "负"} else 1
        value = sign * (
            float(match.group("wan").replace(",", "")) * 10000
            + float(match.group("qian").replace(",", "")) * 1000
        )
        return f"{value:.2f}".rstrip("0").rstrip(".")

    return pattern.sub(replace, normalized)


def _extract_labeled_amounts(text: str) -> Dict[str, list[float]]:
    buckets: Dict[str, list[float]] = {
        "gross": [], "exclusive": [], "tax": [], "generic": [],
    }
    for match in _LABELED_AMOUNT_RE.finditer(text):
        label = match.group(1)
        raw_number = match.group("number").strip()
        unit = match.group(3) or ""
        value = _scaled_amount(raw_number, unit)
        if label.startswith("不含税") or label.startswith("未税"):
            bucket = "exclusive"
        elif "税额" in label:
            bucket = "tax"
        elif label == "金额":
            bucket = "generic"
        else:
            bucket = "gross"
        buckets[bucket].append(value)
    return buckets


def _unique_amount(values: list[float], label: str) -> Optional[float]:
    if not values:
        return None
    normalized = {round(float(value), 2) for value in values}
    if len(normalized) > 1:
        raise ValueError(f"同一金额标签“{label}”出现冲突金额")
    return next(iter(normalized))


def _unlabeled_amounts(
    text: str, excluded_spans: Optional[list[tuple[int, int]]] = None,
) -> list[tuple[int, int, float]]:
    """Return amount-with-unit expressions while consuming mixed forms."""
    excluded_spans = excluded_spans or []

    def excluded(start: int, end: int) -> bool:
        return any(
            left <= start and end <= right
            for left, right in excluded_spans
        )
    mixed_pattern = re.compile(
        r"(?P<prefix>(?:人民币|CNY|￥|¥)?\s*[（(]?\s*[+\-＋－−﹣负]?\s*)"
        r"(?P<wan>[0-9][0-9,]*(?:\.\d+)?)万"
        r"(?P<qian>[0-9][0-9,]*(?:\.\d+)?)千"
        r"(?:元|块钱|块)"
    )
    found: list[tuple[int, int, float]] = []
    consumed: list[tuple[int, int]] = []
    for match in mixed_pattern.finditer(text):
        if excluded(match.start(), match.end()):
            continue
        sign = -1.0 if any(
            ch in match.group("prefix") for ch in ("-", "－", "−", "﹣", "负")
        ) else 1.0
        sign_text = "-" if sign < 0 else ""
        wan = _parse_number(sign_text + match.group("wan"))
        qian = _parse_number(sign_text + match.group("qian"))
        value = round(abs(wan) * 10000 + abs(qian) * 1000, 2) * sign
        found.append((match.start(), match.end(), value))
        consumed.append((match.start(), match.end()))
    generic_pattern = re.compile(
        r"(?P<prefix>(?:人民币|CNY|￥|¥)?\s*[（(]?\s*[+\-＋－−﹣负]?\s*)"
        r"(?P<number>[0-9][0-9,]*(?:\.\d+)?|"
        r"[零一二两三四五六七八九十百千万]+(?:点[零一二两三四五六七八九]+)?)\s*"
        r"(?P<close_before>[）)]?)\s*"
        r"(?P<unit>万元|千元|万|千|元|块钱|块)(?P<close_after>[）)]?)"
    )
    for match in generic_pattern.finditer(text):
        if excluded(match.start(), match.end()):
            continue
        if any(
            start <= match.start() and match.end() <= end
            for start, end in consumed
        ):
            continue
        prefix = match.group("prefix")
        negative = (
            any(ch in prefix for ch in ("-", "－", "−", "﹣", "负"))
            or (
                ("(" in prefix or "（" in prefix)
                and bool(
                    match.group("close_before") or match.group("close_after")
                )
            )
        )
        value = _scaled_amount(
            ("-" if negative else "") + match.group("number"),
            match.group("unit"),
        )
        found.append((match.start(), match.end(), value))
    return sorted(found)


def _extract_amount_components(
    text: str,
) -> tuple[float, Optional[float], Optional[float]]:
    normalized = _normalize_mixed_amounts(
        str(text or "").replace("，", ",")
    )
    labeled_spans = [
        match.span() for match in _LABELED_AMOUNT_RE.finditer(normalized)
    ]
    buckets = _extract_labeled_amounts(normalized)
    gross = _unique_amount(buckets["gross"], "价税合计/含税金额")
    exclusive = _unique_amount(buckets["exclusive"], "不含税金额")
    tax = _unique_amount(buckets["tax"], "税额")
    generic = _unique_amount(buckets["generic"], "金额")
    unlabeled = _unlabeled_amounts(normalized, labeled_spans)
    if unlabeled:
        if len(unlabeled) > 1:
            raise ValueError("摘要包含多个金额，请拆分成多笔业务后再入账")
        unique_unlabeled = {round(value, 2) for _s, _e, value in unlabeled}
        inferred = next(iter(unique_unlabeled))
        explicit_total = gross
        if explicit_total is None and exclusive is not None and tax is not None:
            explicit_total = round(exclusive + tax, 2)
        elif explicit_total is None and exclusive is not None and tax is None:
            explicit_total = exclusive
        if (
            explicit_total is not None
            and _cents(explicit_total) != _cents(inferred)
        ):
            raise ValueError(
                f"金额冲突：价税金额{explicit_total:.2f}与摘要金额{inferred:.2f}不一致"
            )
        if gross is None and exclusive is None and tax is None:
            gross = inferred
        elif gross is None and exclusive is None and tax is not None:
            gross = inferred
    if generic is not None:
        if gross is not None and _cents(gross) != _cents(generic):
            raise ValueError(
                f"金额冲突：价税金额{gross:.2f}与金额标签{generic:.2f}不一致"
            )
        if gross is None:
            gross = generic
    if exclusive is not None and tax is not None and gross is not None:
        if _cents(exclusive + tax) != _cents(gross):
            raise ValueError(
                f"价税金额不一致：不含税{exclusive:.2f} + 税额{tax:.2f}"
                f" ≠ 价税合计{gross:.2f}"
            )
        return gross, exclusive, tax
    if exclusive is not None and gross is not None and tax is None:
        raise ValueError(
            "同时给出不含税金额和价税合计但未提供税额，请补充税额后重试"
        )
    if exclusive is not None and tax is not None:
        gross = round(exclusive + tax, 2)
        return gross, exclusive, tax
    if gross is not None and tax is not None:
        if tax < 0 or tax > gross:
            raise ValueError("税额必须在0与价税合计之间")
        return gross, round(gross - tax, 2), tax
    if gross is not None:
        return gross, None, None
    if exclusive is not None:
        return exclusive, exclusive, None
    if tax is not None:
        raise ValueError("只提供了税额，缺少交易总额或不含税金额")
    return 0.0, None, None


def extract_amount(text: str) -> float:
    """Extract settlement amount from explicit tax/gross/exclusive labels."""
    return _extract_amount_components(text)[0]


def extract_tax_amount(text: str) -> float:
    return _extract_amount_components(text)[2] or 0.0


def extract_date(text: str, reference_date: Optional[date] = None) -> str:
    reference_date = reference_date or date.today()
    value = str(text or "")
    full = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", value)
    if full:
        return date(int(full.group(1)), int(full.group(2)), int(full.group(3))).isoformat()
    short = re.search(r"(?<!\d)(\d{1,2})月(\d{1,2})日?", value)
    if short:
        return date(reference_date.year, int(short.group(1)), int(short.group(2))).isoformat()
    if "前天" in value:
        return (reference_date - timedelta(days=2)).isoformat()
    if "昨天" in value or "昨日" in value:
        return (reference_date - timedelta(days=1)).isoformat()
    return reference_date.isoformat()


def extract_invoice_no(text: str) -> str:
    match = re.search(
        r"(?:发票号码?|票号)\s*[:：]?\s*([A-Za-z0-9-]{6,30})",
        str(text or ""),
    )
    return match.group(1) if match else ""


def extract_counterparty(text: str) -> str:
    value = str(text or "")
    patterns = (
        r"(?:向|给)([\u4e00-\u9fffA-Za-z0-9（）()·]{2,24}?)(?:支付|付款|转账|采购|购买)",
        r"(?:从)([\u4e00-\u9fffA-Za-z0-9（）()·]{2,24}?)(?:收到|收款|取得)",
    )
    for pattern in patterns:
        match = re.search(pattern, value)
        if match:
            return match.group(1).strip()
    return ""


def extract_transaction_facts(text: str, reference_date: Optional[date] = None) -> Dict[str, Any]:
    amount = extract_amount(text)
    tax_amount = extract_tax_amount(text)
    return {
        "description": str(text or "").strip(),
        "amount": amount,
        "tax_amount": tax_amount,
        "date": extract_date(text, reference_date),
        "invoice_no": extract_invoice_no(text),
        "counterparty": extract_counterparty(text),
    }


def semantic_business_text(text: str) -> str:
    """Remove settlement-role facts only when a separate business object exists."""
    value = str(text or "").strip()
    if not any(word in value for word in BUSINESS_CONTENT_WORDS):
        return value
    for phrase in SETTLEMENT_PHRASES:
        value = value.replace(phrase, " ")
    value = re.sub(r"\s+", " ", value).strip(" ，,。")
    return value or str(text or "").strip()


def _is_red_revenue(value: str) -> bool:
    return any(
        word in str(value or "") for word in (
            "退款给客户", "退货退款", "冲减收入", "销售退回", "收入冲回",
            "红字发票", "开红票", "冲红", "红票", "冲回销售收入",
        )
    )


def infer_primary_direction(subject: str, text: str) -> str:
    code = _subject_code(subject)
    value = str(text or "")
    reversal = _is_red_revenue(value)
    unpaid = _is_unpaid_description(value)
    settle_liability = not unpaid and (
        any(
            word in value for word in (
                "偿还", "归还借款", "还贷款", "支付货款", "付供应商",
                "缴纳", "交税", "发工资", "归还垫款", "还老板",
                "兑付", "支付应付票据", "到期支付票据",
            )
        )
        or bool(re.search(
            r"(支付|付款|付给|结清|清偿|偿还|归还|发放|缴纳|兑付).{0,20}"
            r"(货款|欠款|工资|借款|贷款|税费|账款|票据)",
            value,
        ))
    )
    collect_receivable = code in {"1122", "1221"} and any(
        word in value for word in ("收到回款", "收回", "客户付款", "回款到账")
    )

    if code in REVENUE_CODES:
        return "借方" if reversal else "贷方"
    if code in EXPENSE_CODES and any(
        word in value for word in ("冲回", "转回", "冲减", "多计提")
    ):
        return "贷方"
    if code == "3104" and any(word in value for word in ("分红", "分配利润", "利润分配")):
        return "借方"
    if code in {"1602", "1702"}:
        return "借方" if any(
            word in value for word in (
                "处置", "转销", "冲回", "出售", "转回", "多计提",
            )
        ) else "贷方"
    if code in LIABILITY_CODES:
        if code == "2211" and any(
            word in value for word in ("冲回", "转回", "多计提")
        ):
            return "借方"
        if code == "2211" and any(
            word in value for word in ("计提", "应计", "本月工资", "这个月工资")
        ) and not any(word in value for word in ("发放", "支付", "已发")):
            return "贷方"
        return "借方" if settle_liability else "贷方"
    if code in EQUITY_CODES:
        return "贷方"
    if collect_receivable:
        return "贷方"
    return "借方"


def _is_unpaid_description(value: str) -> bool:
    text = str(value or "")
    hard_negative = any(
        marker in text for marker in (
            "尚未支付", "尚未付款", "尚未付", "未支付", "未付款",
            "还没支付", "还没付款", "还没付", "还没有支付", "还没有付款",
            "没有支付", "没有付款", "无需支付", "不需支付", "不用付款",
            "不需要支付", "无须支付", "不用支付", "准备支付", "待支付",
            "客户未付款", "对方未付款", "未收款",
        )
    )
    if hard_negative:
        return True
    if any(
        marker in text for marker in (
            "已经支付", "已支付", "已经付款", "已付款", "已结清",
            "结清", "偿还了", "已偿还", "已经偿还", "已经还清",
            "还清", "已发放", "已经发放", "发放完毕",
            "付清", "付清了",
        )
    ):
        return False
    return any(marker in text for marker in ("赊购", "挂账", "欠供应商"))


def infer_counter_subject(primary_subject: str, direction: str, text: str) -> Dict[str, str]:
    code = _subject_code(primary_subject)
    value = str(text or "")
    unpaid = _is_unpaid_description(value)
    if code == "5401" and direction == "借方" and any(
        word in value for word in ("结转", "销售成本", "已售商品成本")
    ):
        return {
            "subject": "1405 库存商品",
            "basis": "结转已售商品成本应冲减库存商品，不涉及银行收付",
        }
    if code == "5801" and direction == "借方":
        return {
            "subject": "2221 应交税费-应交企业所得税",
            "basis": "计提企业所得税应同时确认应交企业所得税",
        }
    if code == "3104" and direction == "借方":
        return {
            "subject": "2232 应付股利",
            "basis": "宣告股东分红应确认应付股利，不直接贷记银行存款",
        }

    if direction == "借方":
        if code in {"1602", "1702", "2211"} and any(
            word in value for word in ("冲回", "转回", "多计提")
        ):
            if code in {"1602", "1702"}:
                if any(word in value for word in ("生产车间", "生产设备", "生产部门", "车间", "生产用")):
                    return {
                        "subject": "4101 制造费用-折旧费",
                        "basis": "生产部门原折旧冲回，反向冲减制造费用",
                    }
                if any(word in value for word in ("销售部门", "销售用", "门店")):
                    return {
                        "subject": "5601 销售费用-折旧费",
                        "basis": "销售部门原折旧冲回，反向冲减销售费用",
                    }
                return {
                    "subject": (
                        "5602 管理费用-无形资产摊销"
                        if code == "1702"
                        else "5602 管理费用-折旧费"
                    ),
                    "basis": (
                        "冲回原无形资产摊销，反向冲减管理费用"
                        if code == "1702"
                        else "冲回原折旧计提，反向冲减管理费用"
                    ),
                }
            if "生产工人" in value:
                return {
                    "subject": "4001 生产成本-直接人工",
                    "basis": "冲回生产工人原工资计提",
                }
            if any(word in value for word in ("生产车间", "生产部门", "车间管理", "制造部门")):
                return {
                    "subject": "4101 制造费用-工资",
                    "basis": "冲回生产车间原工资计提",
                }
            if any(word in value for word in ("销售人员", "销售部门", "门店")):
                return {
                    "subject": "5601 销售费用-工资",
                    "basis": "冲回销售人员原工资计提",
                }
            return {
                "subject": "5602 管理费用-工资",
                "basis": "冲回原工资计提，反向冲减管理费用",
            }
        if any(word in value for word in (
            "老板垫付", "股东垫付", "个人垫付", "自己先付",
            "自己先掏钱", "自己掏钱", "个人先垫付", "老板先垫付",
            "法人垫付", "法人自己掏钱", "法人先垫付", "股东自己掏钱",
            "老板先付", "老板自己先垫",
        )):
            return {"subject": "2241 其他应付款", "basis": "摘要表明由股东或个人先行垫付"}
        if unpaid:
            return {"subject": "2202 应付账款", "basis": "摘要表明款项尚未支付"}
        if "现金" in value and not any(word in value for word in ("微信", "支付宝", "银行卡")):
            return {"subject": "1001 库存现金", "basis": "摘要明确使用现金结算"}
        return {"subject": "1002 银行存款", "basis": "已付款业务默认使用企业银行结算科目"}

    if code in {"1602", "1702"}:
        if any(word in value for word in (
            "生产车间", "生产设备", "生产部门", "车间", "生产用",
        )):
            subject = "4101 制造费用-折旧费"
            basis = "生产部门折旧/摊销计入制造费用，贷记累计折旧或累计摊销"
        elif any(word in value for word in ("销售部门", "销售用", "门店")):
            subject = "5601 销售费用-折旧费"
            basis = "销售部门折旧/摊销计入销售费用，贷记累计折旧或累计摊销"
        else:
            subject = (
                "5602 管理费用-无形资产摊销"
                if code == "1702"
                else "5602 管理费用-折旧费"
            )
            basis = (
                "计提无形资产摊销应贷记累计摊销，借方计入管理费用"
                if code == "1702"
                else "计提折旧应贷记累计折旧，借方计入管理部门成本费用"
            )
        return {
            "subject": subject,
            "basis": basis,
        }
    if code == "2211":
        if "生产工人" in value:
            subject = "4001 生产成本-直接人工"
            basis = "生产工人工资直接计入生产成本"
        elif any(word in value for word in (
            "生产车间", "生产部门", "车间管理", "制造部门",
        )):
            subject = "4101 制造费用-工资"
            basis = "车间管理人员工资计入制造费用"
        elif any(word in value for word in ("销售人员", "销售部门", "门店")):
            subject = "5601 销售费用-工资"
            basis = "销售人员工资计入销售费用"
        else:
            subject = "5602 管理费用-工资"
            basis = "工资计提应贷记应付职工薪酬，借方计入管理部门费用"
        return {
            "subject": subject,
            "basis": basis,
        }
    if code == "2201" and direction == "贷方":
        if any(word in value for word in ("抵偿应付账款", "抵偿账款", "抵应付账款")):
            return {
                "subject": "2202 应付账款",
                "basis": "开出商业汇票抵偿原有应付账款，不减少企业银行存款",
            }
        return {
            "subject": "2202 应付账款",
            "basis": "商业汇票结算应通过应付账款核对原采购/工程债务",
        }
    if code == "2202" and direction == "贷方" and unpaid:
        if "货款" in value or "采购" in value:
            return {
                "subject": "1405 库存商品",
                "basis": "尚未支付供应商货款，借方计入采购商品",
            }
        if "费用" in value or "服务" in value:
            return {
                "subject": "5602 管理费用",
                "basis": "尚未支付供应商费用款，借方计入对应费用",
            }
        return {
            "subject": "5602 管理费用",
            "basis": "尚未付款业务按待核对采购费用挂应付账款",
        }
    if code in REVENUE_CODES and any(
        word in value for word in (
            "未收款", "客户未付款", "对方未付款", "赊销", "挂账", "待收", "客户欠款",
        )
    ):
        return {"subject": "1122 应收账款", "basis": "摘要表明收入已确认但款项尚未收取"}
    if "现金" in value and not any(word in value for word in ("微信", "支付宝", "银行卡")):
        return {"subject": "1001 库存现金", "basis": "摘要明确使用现金收款"}
    return {"subject": "1002 银行存款", "basis": "已收款或融资业务默认进入企业银行账户"}


def build_voucher_plan(
    text: str,
    match: Dict[str, Any],
    reference_date: Optional[date] = None,
    *,
    tax_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    record = match.get("record", match)
    if bool(
        match.get("manual_review_required")
        or record.get("manual_review_required")
    ):
        message = match.get("review_message", record.get("review_message", ""))
        raise ValueError(
            message or "这笔业务包含需要拆分的项目，请核对原始结算单后手工录入多科目凭证"
        )
    if (
        match.get("posting_eligible") is False
        or record.get("posting_eligible") is False
    ):
        raise ValueError(
            "该结果只是检索建议，尚未通过入账资格校验；"
            "请使用高置信规则或模型复核后的凭证方案"
        )

    facts = extract_transaction_facts(text, reference_date)
    if facts["amount"] < 0 or facts["tax_amount"] < 0:
        raise ValueError("金额为负数，请明确使用红字、退款或冲回业务后再入账")
    if facts["amount"] <= 0:
        raise ValueError("没有识别到交易金额，请在描述中写明“299元”或“2万元”")
    if facts["tax_amount"] > facts["amount"]:
        raise ValueError("税额不能大于交易总额")

    primary_subject = str(record.get("subject", "")).strip()
    if not primary_subject:
        raise ValueError("语义结果缺少会计科目")
    code = _subject_code(primary_subject)
    if code not in _official_codes():
        raise ValueError(f"科目不在《小企业会计准则》正式目录中：{primary_subject}")
    if code not in SUPPORTED_PRIMARY_CODES:
        raise ValueError(
            f"当前自然语言凭证模板暂不支持直接以该科目为主科目：{primary_subject}，"
            "请使用手工凭证或先选择业务内容科目"
        )
    description_text = str(text or "")
    is_revenue = code in REVENUE_CODES
    purchase_red_invoice = (
        not is_revenue
        and any(word in description_text for word in ("红字", "红票", "冲红"))
    )
    if purchase_red_invoice:
        raise ValueError(
            "采购红字发票涉及进项税和成本费用反向，请人工复核后录入"
        )
    non_deductible_fact = any(
        word in description_text for word in (
            "普通发票", "不得抵扣", "不可抵扣", "不能抵扣",
            "集体福利", "个人消费",
        )
    )
    explicit_special_invoice = any(
        word in description_text for word in ("专票", "专用发票")
    )
    # This product is fixed to small-scale taxpayers by default. Callers that
    # support an explicitly deductible context must pass it; otherwise the
    # preview and the final voucher both keep tax in cost and never silently
    # rewrite lines later.
    input_vat_deductible = bool(
        tax_context is not None
        and tax_context.get("input_vat_deductible")
        and not is_revenue
        and not non_deductible_fact
        and explicit_special_invoice
    )
    if code == "2202" and _is_unpaid_description(description_text):
        if not any(
            word in description_text
            for word in ("采购", "购入", "进货", "买入", "收到货", "新采购")
        ):
            raise ValueError(
                "仅有未付款状态不能证明发生了新的采购，请补充采购事实或修改原凭证"
            )
    if code == "2211" and _is_unpaid_description(description_text):
        if not any(
            word in description_text
            for word in ("计提", "应计", "本月工资", "这个月工资", "当月工资")
        ):
            raise ValueError(
                "仅有未付款状态不能证明应新增工资计提，请核对原工资凭证"
            )
    direction = infer_primary_direction(primary_subject, text)
    counter = infer_counter_subject(primary_subject, direction, text)
    if counter["subject"] == primary_subject:
        counter = {
            "subject": "1002 银行存款" if primary_subject != "1002 银行存款" else "2241 其他应付款",
            "basis": "为保持凭证科目有效，采用默认结算或往来科目",
        }

    amount = facts["amount"]
    tax_amount = facts["tax_amount"]
    if is_revenue and tax_amount > 0:
        net_amount = round(amount - tax_amount, 2)
        lines = [
            {
                "subject": primary_subject,
                "debit": net_amount if direction == "借方" else 0.0,
                "credit": net_amount if direction == "贷方" else 0.0,
            },
            {
                "subject": counter["subject"],
                "debit": amount if direction == "贷方" else 0.0,
                "credit": amount if direction == "借方" else 0.0,
            },
            {
                "subject": "2221 应交税费-应交增值税",
                "debit": tax_amount if direction == "借方" else 0.0,
                "credit": tax_amount if direction == "贷方" else 0.0,
            },
        ]
    elif tax_amount > 0 and input_vat_deductible:
        net_amount = round(amount - tax_amount, 2)
        primary_debit = net_amount if direction == "借方" else 0.0
        primary_credit = net_amount if direction == "贷方" else 0.0
        lines = [
            {
                "subject": primary_subject,
                "debit": primary_debit,
                "credit": primary_credit,
            },
            {
                "subject": "2221 应交税费-应交增值税",
                "debit": tax_amount if direction == "借方" else 0.0,
                "credit": tax_amount if direction == "贷方" else 0.0,
            },
            {
                "subject": counter["subject"],
                "debit": amount if direction == "贷方" else 0.0,
                "credit": amount if direction == "借方" else 0.0,
            },
        ]
    else:
        # Non-deductible purchase tax remains part of the expense cost. The
        # invoice still records the tax for audit, but no input VAT line is
        # created and the preview equals the final posting payload.
        primary_debit = amount if direction == "借方" else 0.0
        primary_credit = amount if direction == "贷方" else 0.0
        lines = [
            {"subject": primary_subject, "debit": primary_debit, "credit": primary_credit},
            {"subject": counter["subject"], "debit": primary_credit, "credit": primary_debit},
        ]
    request_id = str(match.get("request_id") or f"natural-{uuid.uuid4().hex}")
    plan = {
        **facts,
        "primary_subject": primary_subject,
        "counter_subject": counter["subject"],
        "direction": direction,
        "counter_basis": counter["basis"],
        "match": match,
        "lines": lines,
        "input_vat_deductible": input_vat_deductible,
        "request_id": request_id,
    }
    plan["plan_digest"] = _plan_payload_digest(plan)
    return plan


def _plan_payload_digest(plan: Dict[str, Any]) -> str:
    material = {
        "date": plan.get("date"),
        "description": plan.get("description"),
        "primary_subject": plan.get("primary_subject"),
        "counter_subject": plan.get("counter_subject"),
        "direction": plan.get("direction"),
        "amount": plan.get("amount"),
        "tax_amount": plan.get("tax_amount"),
        "invoice_no": plan.get("invoice_no"),
        "counterparty": plan.get("counterparty"),
        "input_vat_deductible": bool(plan.get("input_vat_deductible")),
        "lines": plan.get("lines"),
    }
    return hashlib.sha256(
        json.dumps(
            material, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
    ).hexdigest()


def post_voucher_plan(store, plan: Dict[str, Any]):
    required = (
        "description", "date", "primary_subject", "counter_subject",
        "amount", "lines",
    )
    missing = [key for key in required if key not in plan]
    if missing:
        raise ValueError("凭证方案缺少必要字段：" + "、".join(missing))
    expected_digest = str(plan.get("plan_digest") or "")
    if not expected_digest:
        raise ValueError("凭证方案缺少确认摘要，请重新生成并确认")
    if expected_digest != _plan_payload_digest(plan):
        raise ValueError("凭证方案在预览后被修改，请重新生成并确认")
    if not str(plan.get("description") or "").strip():
        raise ValueError("凭证摘要不能为空")
    try:
        date.fromisoformat(str(plan.get("date") or ""))
    except ValueError as exc:
        raise ValueError("凭证日期必须是有效的 YYYY-MM-DD") from exc
    if not isinstance(plan["lines"], list) or len(plan["lines"]) < 2:
        raise ValueError("凭证方案至少需要两条分录")
    if not math.isfinite(float(plan.get("amount") or 0)) or float(plan["amount"]) <= 0:
        raise ValueError("凭证金额必须为正的有限数字")
    primary_code = _subject_code(plan["primary_subject"])
    if primary_code not in _official_codes() or primary_code not in SUPPORTED_PRIMARY_CODES:
        raise ValueError("凭证主科目不在正式支持范围内")
    if _subject_code(plan["counter_subject"]) not in _official_codes():
        raise ValueError("凭证对方科目不在正式科目目录中")
    allowed_direction = str(plan.get("direction") or "")
    if allowed_direction not in {"借方", "贷方"}:
        raise ValueError("凭证方向只能是借方或贷方")
    is_revenue = primary_code in REVENUE_CODES
    tax_amount = float(plan.get("tax_amount", 0) or 0)
    if not math.isfinite(tax_amount) or tax_amount < 0 or tax_amount > float(plan["amount"]):
        raise ValueError("凭证税额非法")
    plan_deductible = bool(plan.get("input_vat_deductible"))
    primary_identity = re.sub(r"\s+", "", str(plan["primary_subject"]))
    counter_identity = re.sub(r"\s+", "", str(plan["counter_subject"]))
    normalized_lines = []
    for index, raw in enumerate(plan["lines"]):
        if not isinstance(raw, dict):
            raise ValueError("凭证分录格式无效")
        subject = str(raw.get("subject") or "").strip()
        code = _subject_code(subject)
        if code not in _official_codes():
            raise ValueError(f"第{index + 1}条分录科目不在正式目录中")
        debit = float(raw.get("debit", 0) or 0)
        credit = float(raw.get("credit", 0) or 0)
        if (
            not math.isfinite(debit)
            or not math.isfinite(credit)
            or debit < 0
            or credit < 0
            or (debit > 0) == (credit > 0)
        ):
            raise ValueError(f"第{index + 1}条分录金额或方向非法")
        normalized_lines.append({
            "subject": subject,
            "debit": round(debit, 2),
            "credit": round(credit, 2),
        })
    debit_total = round(sum(item["debit"] for item in normalized_lines), 2)
    credit_total = round(sum(item["credit"] for item in normalized_lines), 2)
    if abs(debit_total - credit_total) >= 0.01:
        raise ValueError(
            f"凭证借贷不平衡：借{debit_total:.2f}贷{credit_total:.2f}"
        )
    if abs(debit_total - float(plan["amount"])) >= 0.01:
        raise ValueError("凭证分录总额与方案金额不一致")
    if any(
        _subject_code(item["subject"]) == primary_code
        and re.sub(r"\s+", "", item["subject"]) != primary_identity
        for item in normalized_lines
    ):
        raise ValueError("凭证不得把主科目替换为同编码兄弟明细")
    main_lines = [
        item for item in normalized_lines
        if re.sub(r"\s+", "", item["subject"]) == primary_identity
    ]
    if len(main_lines) != 1:
        raise ValueError("凭证方案必须且只能包含一条主科目分录")
    counter_lines = [
        item for item in normalized_lines
        if re.sub(r"\s+", "", item["subject"]) == counter_identity
    ]
    if len(counter_lines) != 1:
        raise ValueError("凭证必须且只能包含一条声明的对方科目分录")
    tax_lines = [
        item for item in normalized_lines
        if _subject_code(item["subject"]) == "2221"
        and "增值税" in item["subject"]
        and re.sub(r"\s+", "", item["subject"]) != primary_identity
        and re.sub(r"\s+", "", item["subject"]) != counter_identity
    ]
    expected_tax_line = bool(tax_amount > 0 and (is_revenue or plan_deductible))
    if expected_tax_line:
        if len(tax_lines) != 1:
            raise ValueError("含税凭证缺少或重复设置应交税费分录")
        tax_line_amount = tax_lines[0]["debit"] or tax_lines[0]["credit"]
        if abs(tax_line_amount - tax_amount) >= 0.01:
            raise ValueError("应交税费分录金额与方案税额不一致")
        tax_is_debit = tax_lines[0]["debit"] > 0
        if tax_is_debit != (allowed_direction == "借方"):
            raise ValueError("应交税费分录方向与业务方向不一致")
    elif tax_lines:
        raise ValueError("不可抵扣或零税额业务不得包含进项/销项税分录")
    expected_main = (
        float(plan["amount"]) - tax_amount
        if expected_tax_line
        else float(plan["amount"])
    )
    actual_main = main_lines[0]["debit"] or main_lines[0]["credit"]
    if abs(actual_main - expected_main) >= 0.01:
        raise ValueError("主科目分录金额与价税分离结果不一致")
    if allowed_direction == "借方" and main_lines[0]["debit"] <= 0:
        raise ValueError("凭证方向与主科目借贷分录不一致")
    if allowed_direction == "贷方" and main_lines[0]["credit"] <= 0:
        raise ValueError("凭证方向与主科目借贷分录不一致")
    counter_amount = counter_lines[0]["debit"] or counter_lines[0]["credit"]
    if abs(counter_amount - float(plan["amount"])) >= 0.01:
        raise ValueError("结算分录金额与方案总额不一致")
    if allowed_direction == "借方" and counter_lines[0]["credit"] <= 0:
        raise ValueError("借方业务的对方科目必须位于贷方")
    if allowed_direction == "贷方" and counter_lines[0]["debit"] <= 0:
        raise ValueError("贷方业务的对方科目必须位于借方")
    allowed_codes = {primary_code, _subject_code(plan["counter_subject"])}
    if expected_tax_line:
        allowed_codes.add("2221")
    if any(_subject_code(item["subject"]) not in allowed_codes for item in normalized_lines):
        raise ValueError("凭证包含方案未声明的额外科目分录")

    settings = store.get_settings()
    if (
        not is_revenue
        and plan_deductible
        and tax_amount > 0
        and not bool(settings["tax"].get("input_vat_deductible"))
    ):
        raise ValueError("企业进项抵扣设置已变化，请重新生成并确认凭证方案")

    common = {
        "description": plan["description"],
        "date": plan["date"],
        "source": "natural_language",
        "counterparty": plan.get("counterparty", ""),
    }
    invoice_no = str(plan.get("invoice_no", "")).strip()
    description = str(plan.get("description", ""))
    lines = []
    for index, line in enumerate(normalized_lines):
        payload = {**common, **line}
        if index == 0:
            payload.update({
                "invoice_no": plan.get("invoice_no", ""),
                "tax_amount": plan.get("tax_amount", 0),
            })
        lines.append(payload)

    request_id = str(plan.get("request_id") or f"natural-{uuid.uuid4().hex}")
    document_type = (
        "未开票收入" if is_revenue and "未开票" in description else
        "红字发票" if is_revenue and _is_red_revenue(description) else
        "正常发票"
    )
    invoice = None
    if invoice_no or document_type == "未开票收入":
        invoice_form = (
            "增值税专用发票" if "专票" in description or "专用发票" in description else
            "无票" if document_type == "未开票收入" else "普通发票"
        )
        invoice = {
            "invoice_no": invoice_no,
            "invoice_date": plan["date"],
            "invoice_type": "销项" if is_revenue else "进项",
            "document_type": document_type,
            "invoice_form": invoice_form,
            "price_tax_mode": "含税",
            "seller": settings["company"].get("name", "") if is_revenue else plan.get("counterparty", ""),
            "buyer": plan.get("counterparty", "") if is_revenue else settings["company"].get("name", ""),
            "amount": max(0.0, plan["amount"] - tax_amount),
            "tax_amount": tax_amount,
            "total_amount": plan["amount"],
            "deductible": bool(plan_deductible and not is_revenue),
            "status": "已确认",
            "source": "natural_language",
            "posting_request_id": request_id,
        }
        invoice.pop("posting_request_id", None)
    for line in lines:
        line["posting_request_id"] = request_id
    request_material = {
        "date": plan["date"],
        "description": plan["description"],
        "primary_subject": plan["primary_subject"],
        "counter_subject": plan.get("counter_subject", ""),
        "amount": plan.get("amount"),
        "tax_amount": plan.get("tax_amount"),
        "invoice_no": invoice_no,
        "lines": normalized_lines,
        "counterparty": plan.get("counterparty", ""),
        "invoice": invoice,
    }
    request_digest = hashlib.sha256(
        json.dumps(
            request_material, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
    ).hexdigest()
    if invoice is None:
        for line in lines:
            line["posting_request_id"] = request_id
        return store.add_voucher_lines(
            lines,
            voucher_date=plan["date"],
            request_id=request_id,
            request_fingerprint=request_digest,
        )

    invoice["posting_request_id"] = request_id
    entry = {
        "voucher_date": plan["date"],
        "voucher_no": plan.get("voucher_no", ""),
        "lines": lines,
        "invoice": invoice,
    }
    # The voucher and its invoice record are one SQLite transaction and one
    # document batch. Replaying the same request ID is idempotent.
    results = store.post_invoice_vouchers([entry])
    if not results:
        return []
    return list(results[0].get("lines") or [])
