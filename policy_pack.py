"""policy_pack.py — 政策包（M4）。

云端只出**候选**，人点「确认」才生效，签名留痕、可回滚、按事件日期回放。

    pack = {"pack_id": "pack-2027-q1", "version": "2027.1",
            "issued_at": "2027-01-15", "effective_from": "2027-01-01",
            "basis": [{"doc_no": "财政部 税务总局公告2023年第19号",
                       "title": "小规模纳税人减免增值税", "date": "2023-08-02",
                       "expires": "2027-12-31", "url": "…"}],
            "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                       "effective_from": "2027-01-01",
                       "body": {"rate": "1/100", "note": "3% 减按 1%"}}]}

    store = PolicyPackStore(ledger)
    store.propose(pack)                 # 校验 → PENDING（带 errors/impact）
    store.confirm(cand_id, by="王秉钦")  # 人工确认 → 写 rules + 审计
    store.rollback("pack-2026-q4")      # 回滚，不删记录
    store.rule_for("2027-06-01", "vat-levy")   # 按事件日期回放
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from events import TemplateError
from ledger import Ledger
from fractions import Fraction

from money import Rate
from tax_rules import RULE_ID_BY_KIND, activate_rule, propose_rule

REPO = Path(__file__).resolve().parent
RULE_ID_TO_KIND = {v: k for k, v in RULE_ID_BY_KIND.items()}
ALLOWED_PACK_KINDS_BY_RULE = {
    "vat-levy": {"TAX_RATE", "THRESHOLD"},
    "surtax-levy": {"TAX_RATE"},
    "cit-small-micro": {"TAX_RATE", "THRESHOLD"},
    "stamp-duty-rates": {"TAX_RATE"},
}
ALLOWED_INCOMING_KEYS_BY_KIND = {
    "TAX_RATE": {"rate", "note"},
    "THRESHOLD": {"threshold", "unit", "note", "period"},
    "QUALIFICATION": {"applies_to", "note"},
    "POLICY_WINDOW": {"expires", "window", "note"},
}

PACK_KINDS = ("TAX_RATE", "THRESHOLD", "QUALIFICATION", "ALLOCATION_RULE",
              "REPORT_FORMULA", "SUBJECT_MAP", "POLICY_WINDOW")
PACK_STATUS = ("IMPORTED", "ACTIVE", "RETIRED", "ROLLED_BACK")
CAND_STATE = ("PENDING", "CONFIRMED", "REJECTED", "APPLIED")
# 政策依据表 / 增值税测算 / 所得税 等受政策影响的报表
AFFECTED_REPORTS = ("增值税测算", "所得税预缴", "所得税测算", "年度汇算准备",
                    "申报校验", "政策依据", "月度总览")
TAX_EVENT_PREFIXES = ("VAT_", "CIT_", "STAMP_", "SURTAX_", "TAX_")
MAX_THRESHOLD = 10_000_000_000
EXECUTABLE_THRESHOLD_UNITS = ("元",)


class PackError(ValueError):
    """政策包校验/生效失败。"""


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def pack_sha256(pack: dict) -> str:
    """对 pack_id → rules 的规范化 JSON 计算 sha256（同包两台设备必一致）。

    规范化 = 键排序 + basis 按（文号, 日期）排序 + rules 按 rule_id 排序，
    所以同一份政策即使条目顺序不同，sha256 也一致。
    """
    core = {k: pack.get(k) for k in (
        "pack_id", "version", "issued_at", "effective_from",
        "effective_to", "basis", "rules",
    )}
    for key in ("pack_id", "version", "issued_at", "effective_from"):
        if isinstance(core.get(key), str):
            core[key] = core[key].strip()
    if isinstance(core.get("effective_to"), str):
        core["effective_to"] = core["effective_to"].strip() or None
    elif core.get("effective_to") is None:
        core["effective_to"] = None
    basis = core.get("basis")
    if isinstance(basis, list):
        core["basis"] = sorted(basis, key=lambda b: canonical_json(b) if not isinstance(b, dict)
                               else (str(b.get("doc_no") or ""), str(b.get("date") or "")))
    rules = core.get("rules")
    if isinstance(rules, list):
        core["rules"] = sorted(rules, key=lambda r: canonical_json(r) if not isinstance(r, dict)
                               else (str(r.get("rule_id") or ""), str(r.get("kind") or "")))
    return hashlib.sha256(canonical_json(core).encode("utf-8")).hexdigest()


def validate_threshold_contract(
    rule_id: str,
    body: dict,
    *,
    prefix: str = "",
) -> list[str]:
    """Single threshold contract shared by model, pack and execution layers."""
    errors: list[str] = []
    prefix = f"{prefix} " if prefix else ""
    raw = body.get("threshold")
    if raw is None:
        errors.append(f"{prefix}THRESHOLD 缺 threshold")
    elif isinstance(raw, bool) or not isinstance(raw, (int, float)):
        errors.append(
            f"{prefix}threshold 无法解析：必须是数字，"
            f"不能是布尔值、字符串或 null：{raw!r}"
        )
    elif not math.isfinite(float(raw)) or not (0 < float(raw) <= MAX_THRESHOLD):
        errors.append(
            f"{prefix}threshold 超范围：必须在 (0, {MAX_THRESHOLD}] 元内：{raw!r}"
        )
    unit = str(body.get("unit") or "")
    if unit not in EXECUTABLE_THRESHOLD_UNITS:
        errors.append(
            f"{prefix}unit 非法：可执行 THRESHOLD 必须明确 unit=元，"
            f"收到：{unit!r}"
        )
    period = body.get("period")
    if rule_id == "vat-levy" and period is None:
        errors.append(f"{prefix}VAT THRESHOLD 必须明确 period=按月或按季")
    elif period is not None:
        if rule_id != "vat-levy":
            errors.append(f"{prefix}仅 VAT THRESHOLD 可指定 period")
        elif period not in ("按月", "按季"):
            errors.append(f"{prefix}period 只能是按月或按季")
    return errors


def _fraction_text(value: Any) -> Optional[str]:
    """比率写成 "1/100" 字符串分数；也接受 0.01 / "1%"。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("%", "‰")):
            parsed = _fraction_value(text)
            if parsed is None:
                return None
            frac = Fraction(str(parsed))
            return f"{frac.numerator}/{frac.denominator}"
        try:
            frac = Fraction(text)
            return f"{frac.numerator}/{frac.denominator}"
        except (ValueError, ZeroDivisionError):
            return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        frac = Fraction(str(value)).limit_denominator(1000000)
        return f"{frac.numerator}/{frac.denominator}"
    return None


def _fraction_value(value: Any) -> Optional[float]:
    """比率 → 小数。支持 "1/100" / "3%" / 0.03 / "0.03"。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("‰"):
            value_fraction = Fraction(text[:-1].strip()) / 1000
        elif text.endswith("%"):
            value_fraction = Fraction(text[:-1].strip()) / 100
        elif "/" in text:
            value_fraction = Fraction(text)
        else:
            value_fraction = Rate.from_text(text).fraction
        return float(value_fraction)
    except (ValueError, ZeroDivisionError, TypeError, ArithmeticError):
        return None


def _valid_iso_date(value: Any) -> bool:
    text = str(value or "")
    if len(text) != 10:
        return False
    try:
        dt.date.fromisoformat(text)
        return True
    except ValueError:
        return False


@dataclass
class ValidateResult:
    ok: bool = True
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    impact: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "errors": list(self.errors),
                "warnings": list(self.warnings), "impact": self.impact}


class PolicyPackStore:
    """政策包存储：校验 → 候选 → 人工确认 → 生效 / 回滚 / 回放 / 审计链。"""

    def __init__(self, ledger: Ledger):
        self.led = ledger
        self.accounts = {}
        try:
            cat = json.loads((REPO / "account_catalog_small_enterprise.json")
                             .read_text(encoding="utf-8"))
            rows = cat["accounts"] if isinstance(cat, dict) else cat
            self.accounts = {a["code"]: a.get("name", "") for a in rows}
        except Exception:
            self.accounts = {}

    # ------------------------------------------------------------------ 校验
    def validate(self, pack: dict) -> ValidateResult:
        """规范 §4 六项校验。任一项失败 → ok=False（候选保持 PENDING）。"""
        res = ValidateResult()
        if not isinstance(pack, dict):
            res.ok = False
            res.errors.append("政策包必须是对象")
            return res

        # 1 schema
        for key in ("pack_id", "version", "effective_from"):
            if not str(pack.get(key) or "").strip():
                res.ok = False
                res.errors.append(f"缺必填字段：{key}")
        rules = pack.get("rules")
        if not isinstance(rules, list) or not rules:
            res.ok = False
            res.errors.append("rules 必须是非空数组")
            rules = rules if isinstance(rules, list) else []
        seen_rule_ids: set[str] = set()
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                res.ok = False
                res.errors.append(f"rules[{i}] 不是对象")
                continue
            rule_id = str(rule.get("rule_id") or "").strip()
            if not rule_id:
                res.ok = False
                res.errors.append(f"rules[{i}] 缺 rule_id")
            elif rule_id in seen_rule_ids:
                res.ok = False
                res.errors.append(f"rules[{i}] rule_id 重复：{rule_id}")
            else:
                seen_rule_ids.add(rule_id)
            if rule.get("kind") not in PACK_KINDS:
                res.ok = False
                res.errors.append(f"rules[{i}].kind 非法：{rule.get('kind')}")
            elif (
                rule_id in ALLOWED_PACK_KINDS_BY_RULE
                and rule.get("kind") not in ALLOWED_PACK_KINDS_BY_RULE[rule_id]
            ):
                res.ok = False
                res.errors.append(
                    f"rules[{i}] rule_id 与 kind 不兼容：{rule_id}/{rule.get('kind')}"
                )
            if not isinstance(rule.get("body"), dict) or not rule["body"]:
                res.ok = False
                res.errors.append(f"rules[{i}] 缺 body")
            elif (
                rule_id in ALLOWED_PACK_KINDS_BY_RULE
                and rule.get("kind") in ALLOWED_INCOMING_KEYS_BY_KIND
            ):
                allowed_keys = ALLOWED_INCOMING_KEYS_BY_KIND[rule["kind"]]
                unexpected = sorted(set(rule["body"]) - allowed_keys)
                if unexpected:
                    res.ok = False
                    res.errors.append(
                        f"rules[{i}] kind={rule['kind']} 携带未授权字段：{unexpected}"
                    )
                if (
                    rule.get("kind") == "THRESHOLD"
                    and str(rule["body"].get("unit") or "") != "元"
                ):
                    res.ok = False
                    res.errors.append(
                        f"rules[{i}] 可执行 THRESHOLD 必须明确 unit=元"
                    )
                if rule.get("kind") == "THRESHOLD":
                    threshold_errors = validate_threshold_contract(
                        rule_id,
                        rule["body"],
                        prefix=f"rules[{i}]",
                    )
                    if threshold_errors:
                        res.ok = False
                        res.errors.extend(threshold_errors)

        # 2 basis 完整性：文号 + 日期，日期不得晚于 effective_from
        basis = pack.get("basis")
        eff = str(pack.get("effective_from") or "")
        pack_to = str(pack.get("effective_to") or "").strip()
        if eff and not _valid_iso_date(eff):
            res.ok = False
            res.errors.append(f"effective_from 日期非法：{eff}")
        if pack_to:
            if not _valid_iso_date(pack_to):
                res.ok = False
                res.errors.append(f"effective_to 日期非法：{pack_to}")
            elif eff and pack_to <= eff:
                res.ok = False
                res.errors.append("政策包 effective_to 必须晚于 effective_from")
        if not isinstance(basis, list) or not basis:
            res.ok = False
            res.errors.append("basis 至少一条（文号 + 日期）")
            basis = basis if isinstance(basis, list) else []
        for i, item in enumerate(basis):
            if not isinstance(item, dict):
                res.ok = False
                res.errors.append(f"basis[{i}] 不是对象")
                continue
            if not str(item.get("doc_no") or "").strip():
                res.ok = False
                res.errors.append(f"basis[{i}] 缺文号 doc_no")
            date = str(item.get("date") or "").strip()
            if not date:
                res.ok = False
                res.errors.append(f"basis[{i}] 缺日期")
            elif eff and date > eff:
                res.ok = False
                res.errors.append(f"basis[{i}] 日期 {date} 晚于生效日 {eff}")

        # 3 数值范围
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            kind = rule.get("kind")
            body = rule.get("body") or {}
            rule_from = str(rule.get("effective_from") or eff or "").strip()
            rule_to = str(rule.get("effective_to") or "").strip()
            if rule_from and not _valid_iso_date(rule_from):
                res.ok = False
                res.errors.append(f"rules[{i}] effective_from 日期非法：{rule_from}")
            if rule_to and not _valid_iso_date(rule_to):
                res.ok = False
                res.errors.append(f"rules[{i}] effective_to 日期非法：{rule_to}")
            constrained_end = rule_to or pack_to
            effective_start = max(eff, rule_from) if eff and rule_from else (eff or rule_from)
            if (
                constrained_end
                and effective_start
                and _valid_iso_date(effective_start)
                and _valid_iso_date(constrained_end)
                and constrained_end <= effective_start
            ):
                res.ok = False
                res.errors.append(
                    f"rules[{i}] 有效窗口为空：{effective_start}–{constrained_end}"
                )
            rate_keys = {
                "rate", "levy_rate", "surcharge_rate", "cit_rate",
                "stamp_rate", "ratio", "loan_rate",
            }
            if kind != "TAX_RATE" and any(key in body for key in rate_keys):
                res.ok = False
                res.errors.append(
                    f"rules[{i}] kind={kind} 不允许携带税率字段"
                )
            if kind == "TAX_RATE" and "rate" not in body:
                res.ok = False
                res.errors.append(f"rules[{i}] TAX_RATE 缺少 rate")
            for key, value in body.items():
                if key in (
                    "note", "title", "doc_no", "url", "method", "form",
                    "unit", "metric", "dimension", "period",
                ):
                    continue
                if kind in ("TAX_RATE", "QUALIFICATION", "ALLOCATION_RULE"):
                    frac = _fraction_value(value)
                    if frac is None:
                        res.ok = False
                        res.errors.append(
                            f"rules[{i}].body.{key} 不是可解析比率：{value!r}")
                    elif kind == "TAX_RATE" and not (0.0 <= frac <= 1.0):
                        res.ok = False
                        res.errors.append(
                            f"rules[{i}].body.{key} 税率须在 0–1：{value!r}")
                elif kind == "THRESHOLD":
                    if key == "threshold":
                        if (
                            isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(float(value))
                            or not (0 < value <= MAX_THRESHOLD)
                        ):
                            res.ok = False
                            res.errors.append(
                                f"rules[{i}].body.{key} 阈值须在 "
                                f"(0, {MAX_THRESHOLD}] 范围内：{value!r}"
                            )
                    elif not isinstance(value, int) or value < 0:
                        res.ok = False
                        res.errors.append(
                            f"rules[{i}].body.{key} 阈值须为非负整数分：{value!r}")

        # 6 科目一致性（SUBJECT_MAP 引用的科目必须存在）
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict) or rule.get("kind") != "SUBJECT_MAP":
                continue
            for sub in _subject_refs(rule.get("body") or {}):
                if self.accounts and sub not in self.accounts:
                    res.ok = False
                    res.errors.append(f"rules[{i}] 科目不存在：{sub}")

        # 5 冲突：与现 ACTIVE 规则重叠且取值不同
        res.impact = self.impact(pack)
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            rule_id = str(rule.get("rule_id") or "")
            current = self._current_body(rule_id, str(rule.get("effective_from") or eff))
            if current and current != _normalized_body(rule.get("body") or {}):
                res.warnings.append(
                    f"{rule_id} 与现行规则不同：{json.dumps(current, ensure_ascii=False)}"
                    f" → {json.dumps(_normalized_body(rule.get('body') or {}), ensure_ascii=False)}")
        # pack_id + version 唯一；同 version 内容不同 → 拒收
        existing = self.get_pack(str(pack.get("pack_id") or ""))
        if existing and existing["version"] == str(pack.get("version") or ""):
            if existing["sha256"] != pack_sha256(pack):
                res.ok = False
                res.errors.append("同 pack_id/version 内容不同（sha256 不一致）")
        return res

    def _current_body(self, rule_id: str, before: str) -> Optional[dict]:
        row = self.led.db.execute(
            "SELECT body_json FROM rules WHERE rule_id=? AND status='ACTIVE' "
            "AND (effective_from IS NULL OR effective_from<=?) "
            "AND (effective_to IS NULL OR effective_to>?) "
            "ORDER BY version DESC LIMIT 1", (rule_id, before, before)).fetchone()
        return json.loads(row["body_json"]) if row else None

    def impact(self, pack: dict) -> dict:
        """影响面：受影响事件数、报表、金额变动区间。"""
        out: dict = {"affected_events": 0, "affected_reports": list(AFFECTED_REPORTS),
                     "tax_base": 0.0, "deltas": {}}
        try:
            n = self.led.db.execute(
                "SELECT COUNT(*) FROM events WHERE " +
                " OR ".join(["type LIKE ?"] * len(TAX_EVENT_PREFIXES)),
                tuple(p + "%" for p in TAX_EVENT_PREFIXES)).fetchone()[0]
            out["affected_events"] = int(n)
            base = self.led.db.execute(
                "SELECT COALESCE(SUM(amount_minor),0) s FROM postings "
                "WHERE side='C' AND account_code IN "
                "('5001','5051','6001','6051')").fetchone()["s"]
            out["tax_base"] = round(int(base) / 100.0, 2)
        except Exception:
            return out
        for rule in pack.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            kind = RULE_ID_TO_KIND.get(str(rule.get("rule_id") or ""))
            if not kind:
                continue
            eff = str(rule.get("effective_from") or pack.get("effective_from") or "")
            old = self._current_body(str(rule["rule_id"]), eff) or {}
            new = _normalized_body(rule.get("body") or {})
            delta: dict = {}
            for key in ("rate", "levy_rate", "surcharge_rate", "cit_rate", "stamp_rate"):
                if key not in new:
                    continue
                old_v, new_v = _fraction_value(old.get(key)), _fraction_value(new.get(key))
                if old_v is None or new_v is None:
                    continue
                delta[key] = {"old": old_v, "new": new_v,
                              "delta": round(new_v - old_v, 6),
                              "amount_delta": round(out["tax_base"] * (new_v - old_v), 2)}
            if delta:
                out["deltas"][kind] = delta
        return out

    # ------------------------------------------------------------------ 候选
    def propose(self, pack: dict, *, source: str = "cloud",
                refs: Optional[list] = None, actor: str = "cloud-model",
                commit: bool = True,
                extra_errors: Optional[list] = None) -> dict:
        """校验并登记候选。**不自动生效**。"""
        started = False
        try:
            if commit and self.led.db.in_transaction:
                raise PackError(
                    "调用方已开启事务，登记政策候选时必须传入 commit=False"
                )
            if commit:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            res = self.validate(pack)
            if extra_errors:
                for error in extra_errors:
                    message = str(error or "").strip()
                    if message and message not in res.errors:
                        res.errors.append(message)
                if res.errors:
                    res.ok = False
            cand_id = "PC-" + uuid.uuid4().hex[:12]
            pack_id = str(pack.get("pack_id") or "")
            state = "PENDING"
            self.led.db.execute(
                "INSERT INTO policy_candidates(id, pack_id, state, diff_json, source_refs,"
                " candidate_json, errors_json, impact_json, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (cand_id, pack_id, state,
                 json.dumps(res.as_dict(), ensure_ascii=False),
                 json.dumps(refs or [], ensure_ascii=False),
                 canonical_json(pack), json.dumps(res.errors, ensure_ascii=False),
                 json.dumps(res.impact, ensure_ascii=False),
                 dt.datetime.now().isoformat(timespec="seconds")))
            self._audit(cand_id, "PROPOSE", actor, pack_id=pack_id,
                        detail={"valid": res.ok, "errors": res.errors,
                                "source": source, "sha256": pack_sha256(pack)})
            if started:
                self.led.db.commit()
            return {"id": cand_id, "pack_id": pack_id, "state": state,
                    "valid": res.ok, "errors": res.errors, "warnings": res.warnings,
                    "impact": res.impact, "sha256": pack_sha256(pack)}
        except Exception:
            if started and self.led.db.in_transaction:
                self.led.db.rollback()
            raise

    def candidates(self, state: Optional[str] = None) -> list:
        sql = "SELECT * FROM policy_candidates"
        args: tuple = ()
        if state:
            sql += " WHERE state=?"
            args = (state,)
        out = []
        for r in self.led.db.execute(sql + " ORDER BY created_at, id", args):
            row = dict(r)
            row["pack"] = json.loads(row.get("candidate_json") or "{}")
            row["errors"] = json.loads(row.get("errors_json") or "[]")
            row["impact"] = json.loads(row.get("impact_json") or "{}")
            row["validation"] = json.loads(row.get("diff_json") or "{}")
            row["confirmable"] = (row["state"] == "PENDING" and not row["errors"])
            out.append(row)
        return out

    def confirm(self, candidate_id: str, by: str = "当前用户",
                signature: Optional[str] = None, notes: str = "",
                commit: bool = True) -> dict:
        """人工确认 → 包入库 + 规则生效 + 审计。**无确认永不自生效。**"""
        started = False
        try:
            if commit and self.led.db.in_transaction:
                raise PackError("调用方已开启事务，确认政策包时必须传入 commit=False")
            if commit:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            cand = self._candidate(candidate_id)
            if cand["state"] != "PENDING":
                raise PackError(f"候选状态非法：{cand['state']}（只有 PENDING 可确认）")
            errors = json.loads(cand.get("errors_json") or "[]")
            if errors:
                raise PackError("校验未过，不能确认：" + "；".join(errors))
            pack = json.loads(cand.get("candidate_json") or "{}")
            existing_pack = self.get_pack(str(pack.get("pack_id") or ""))
            if existing_pack and existing_pack.get("status") == "ACTIVE":
                raise PackError("该政策包已经生效，不能由重复候选取代再次应用")
            pack_id = self.import_pack(pack, notes=notes, commit=False)
            applied = self.apply(
                pack_id, by=by, signature=signature, actor=cand["id"], commit=False
            )
            cursor = self.led.db.execute(
                "UPDATE policy_candidates SET state='APPLIED', decided_at=?, "
                "decided_by=?, reason=? WHERE id=? AND state='PENDING'",
                (dt.datetime.now().isoformat(timespec="seconds"), by,
                 notes or "确认生效", candidate_id),
            )
            if cursor.rowcount != 1:
                raise PackError("候选已被其他操作确认或拒绝")
            if commit:
                self.led.db.commit()
            return {
                "candidate_id": candidate_id, "pack_id": pack_id, "applied": True,
                "by": by, "pack": self.get_pack(pack_id),
                "rules": list(applied.get("rules") or []),
                "application_id": applied.get("application_id", ""),
            }
        except Exception:
            if started:
                self.led.db.rollback()
            raise

    def reject(self, candidate_id: str, by: str = "当前用户", reason: str = "",
               *, commit: bool = True) -> dict:
        started = False
        try:
            if commit and self.led.db.in_transaction:
                raise PackError("调用方已开启事务，驳回候选时必须传入 commit=False")
            if commit:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            cand = self._candidate(candidate_id)
            cursor = self.led.db.execute(
                "UPDATE policy_candidates SET state='REJECTED', decided_at=?, "
                "decided_by=?, reason=? WHERE id=? AND state='PENDING'",
                (dt.datetime.now().isoformat(timespec="seconds"), by, reason,
                 candidate_id),
            )
            if cursor.rowcount != 1:
                raise PackError(
                    f"候选状态非法或已被其他操作处理：{cand['state']}"
                )
            self._audit(candidate_id, "REJECT", by, pack_id=cand["pack_id"],
                        detail={"reason": reason})
            if commit:
                self.led.db.commit()
            return {"candidate_id": candidate_id, "state": "REJECTED", "by": by}
        except Exception:
            if started:
                self.led.db.rollback()
            raise

    def _candidate(self, candidate_id: str) -> dict:
        row = self.led.db.execute(
            "SELECT * FROM policy_candidates WHERE id=?", (candidate_id,)).fetchone()
        if row is None:
            raise PackError(f"候选不存在：{candidate_id}")
        return dict(row)

    # ------------------------------------------------------------------ 包
    def import_pack(self, pack: dict, notes: str = "",
                    *, commit: bool = True) -> str:
        """入库为 IMPORTED（不生效）。同包同 version 同 sha → 幂等。"""
        started = False
        try:
            if commit and self.led.db.in_transaction:
                raise PackError("调用方已开启事务，导入政策包时必须传入 commit=False")
            if commit:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            sha = pack_sha256(pack)
            pack_id = str(pack["pack_id"])
            existing = self.get_pack(pack_id)
            if existing and existing["sha256"] == sha:
                if started:
                    self.led.db.commit()
                return pack_id
            if existing:
                if existing["version"] == str(pack.get("version")):
                    raise PackError(f"{pack_id} 已存在同 version 不同内容")
                raise PackError(
                    f"{pack_id} 已存在版本 {existing['version']}，"
                    "政策包版本必须使用新的 pack_id，禁止复用旧 ID"
                )
            effective_to = str(pack.get("effective_to") or "").strip() or None
            self.led.db.execute(
                """INSERT INTO policy_packs(pack_id, version, sha256, issued_at,
                        applied_at, applied_by, notes, signature,
                        basis_json, rules_json, effective_from, effective_to, status, source)
                   VALUES(?,?,?,?,NULL,NULL,?,?,?,?,?,?, 'IMPORTED', ?)""",
                (pack_id, str(pack.get("version") or ""), sha, pack.get("issued_at"),
                 notes, pack.get("signature"),
                 canonical_json(pack.get("basis") or []),
                 canonical_json(pack.get("rules") or []),
                 pack.get("effective_from"), effective_to,
                 str(pack.get("source") or "offline")))
            self._audit(pack_id, "IMPORT", pack.get("applied_by") or "import",
                        pack_id=pack_id, detail={"sha256": sha, "version": pack.get("version")})
            if commit:
                self.led.db.commit()
            return pack_id
        except Exception:
            if started and self.led.db.in_transaction:
                self.led.db.rollback()
            raise

    def import_pack_file(self, path: Path | str) -> str:
        """离线导入：U 盘里的 pack-*.json。"""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return self.import_pack(data)

    def export_pack(self, pack_id: str) -> dict:
        row = self.get_pack(pack_id)
        if not row:
            raise PackError(f"政策包不存在：{pack_id}")
        out = dict(row)
        out["basis"] = json.loads(row.pop("basis_json") or "[]")
        out["rules"] = json.loads(row.pop("rules_json") or "[]")
        return out

    def packs(self, status: Optional[str] = None) -> list:
        sql = "SELECT * FROM policy_packs"
        args: tuple = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        rows = [dict(r) for r in self.led.db.execute(sql + " ORDER BY pack_id", args)]
        for r in rows:
            r["basis"] = json.loads(r.get("basis_json") or "[]")
            r["rules"] = json.loads(r.get("rules_json") or "[]")
        return rows

    def get_pack(self, pack_id: str) -> Optional[dict]:
        if not pack_id:
            return None
        row = self.led.db.execute(
            "SELECT * FROM policy_packs WHERE pack_id=?", (pack_id,)).fetchone()
        return dict(row) if row else None

    def active_pack(self) -> Optional[dict]:
        rows = self.packs(status="ACTIVE")
        return rows[0] if rows else None

    # ------------------------------------------------------------------ 生效 / 回滚
    def apply(self, pack_id: str, by: str = "当前用户",
              signature: Optional[str] = None, actor: Optional[str] = None,
              *, commit: bool = True) -> dict:
        """生效：旧包 RETIRED、新包 ACTIVE、规则写 rules 表、审计留痕。"""
        started = False
        try:
            if commit and self.led.db.in_transaction:
                raise PackError("调用方已开启事务，应用政策包时必须传入 commit=False")
            if commit:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            row = self.get_pack(pack_id)
            if row is None:
                raise PackError(f"政策包不存在：{pack_id}")
            if str(row.get("status") or "") != "IMPORTED":
                raise PackError(
                    f"政策包状态为 {row.get('status')}，不能重复应用；"
                    "历史重新生效请使用回滚"
                )
            eff = str(row.get("effective_from") or "")
            if not eff:
                raise PackError(f"{pack_id} 缺 effective_from，无法生效")
            pack_to = str(row.get("effective_to") or "").strip() or None
            rules_payload = json.loads(row.get("rules_json") or "[]")
            validation = self.validate({
                "pack_id": pack_id,
                "version": row.get("version"),
                "issued_at": row.get("issued_at"),
                "effective_from": eff,
                "effective_to": pack_to,
                "basis": json.loads(row.get("basis_json") or "[]"),
                "rules": rules_payload,
            })
            if not validation.ok:
                raise PackError(
                    "政策包生效前复核失败：" + "；".join(validation.errors[:8])
                )
            affected_rule_ids = sorted({
                str(item.get("rule_id") or "")
                for item in rules_payload
                if isinstance(item, dict) and item.get("rule_id")
            })
            before_rules = [
                dict(item) for item in self.led.db.execute(
                    "SELECT * FROM rules WHERE rule_id IN (%s) "
                    "ORDER BY rule_id, version"
                    % ",".join("?" for _ in affected_rule_ids),
                    tuple(affected_rule_ids),
                ).fetchall()
            ] if affected_rule_ids else []
            before_packs = [
                dict(item) for item in self.led.db.execute(
                    "SELECT pack_id, status, effective_to FROM policy_packs "
                    "ORDER BY pack_id"
                ).fetchall()
            ]
            for old in self.packs(status="ACTIVE"):
                if old["pack_id"] == pack_id:
                    continue
                self.led.db.execute(
                    "UPDATE policy_packs SET status='RETIRED', effective_to=? "
                    "WHERE pack_id=?",
                    (eff, old["pack_id"]))
            written = []
            for rule in rules_payload:
                declared_rule_id = str(rule.get("rule_id") or "")
                declared_kind = str(rule.get("kind") or "")
                kind = RULE_ID_TO_KIND.get(declared_rule_id)
                if (
                    not kind
                    or declared_kind not in ALLOWED_PACK_KINDS_BY_RULE.get(
                        declared_rule_id, set()
                    )
                ):
                    raise PackError(
                        f"{pack_id} 含不可执行或不兼容规则："
                        f"{declared_rule_id}/{declared_kind}"
                    )
                incoming = dict(rule.get("body") or {})
                allowed_incoming = ALLOWED_INCOMING_KEYS_BY_KIND.get(
                    declared_kind, set()
                )
                unexpected = sorted(set(incoming) - allowed_incoming)
                if unexpected:
                    raise PackError(
                        f"{declared_rule_id}/{declared_kind} 不得携带字段：{unexpected}"
                    )
                rule_eff = max(
                    eff, str(rule.get("effective_from") or eff).strip()
                )
                rule_to = str(rule.get("effective_to") or "").strip() or None
                if pack_to and (rule_to is None or pack_to < rule_to):
                    rule_to = pack_to
                if rule_to and rule_to <= rule_eff:
                    raise PackError(
                        f"{declared_rule_id} 有效窗口为空：{rule_eff}–{rule_to}"
                    )
                current_row = self.led.db.execute(
                    "SELECT body_json, effective_to FROM rules "
                    "WHERE rule_id=? AND status='ACTIVE' "
                    "AND (effective_from IS NULL OR effective_from<=?) "
                    "AND (effective_to IS NULL OR effective_to>?) "
                    "ORDER BY version DESC LIMIT 1",
                    (rule["rule_id"], rule_eff, rule_eff),
                ).fetchone()
                if current_row is not None:
                    current_end = str(current_row["effective_to"] or "").strip()
                    if current_end and (
                        rule_to is None or current_end < rule_to
                    ):
                        raise PackError(
                            f"{rule['rule_id']} 当前规则含有限期限字段，"
                            "不能用更长期政策自动继承并延长其有效期"
                        )
                    current = json.loads(current_row["body_json"] or "{}")
                else:
                    current = {}
                body = dict(current)
                body.update(_bridge_body(incoming))
                if (
                    declared_kind == "THRESHOLD"
                    and kind == "cit"
                    and body.get("unit") == "元"
                    and "threshold" in body
                ):
                    body["taxable_income_threshold"] = float(body["threshold"])
                    body.pop("threshold", None)
                    body.pop("unit", None)
                elif (
                    declared_kind == "THRESHOLD"
                    and kind == "vat"
                    and body.get("unit") == "元"
                    and "threshold" in body
                ):
                    frequency = str(
                        incoming.get("period")
                        or body.get("filing_frequency")
                        or "按季"
                    )
                    target = (
                        "monthly_exemption_threshold"
                        if frequency == "按月"
                        else "quarterly_exemption_threshold"
                    )
                    body[target] = float(body["threshold"])
                    body.pop("threshold", None)
                    body.pop("unit", None)
                body.pop("period", None)
                if rule.get("note"):
                    body.setdefault("note", str(rule["note"]))
                _validate_effective_body(
                    declared_rule_id,
                    declared_kind,
                    body,
                    incoming=incoming,
                )
                version = propose_rule(
                    self.led, kind, body, rule_eff, pack_id=pack_id,
                    created_by=str(actor or "policy-pack"), commit=False,
                    effective_to=rule_to,
                )
                activate_rule(
                    self.led, RULE_ID_BY_KIND[kind], version, on=rule_eff,
                    commit=False,
                )
                written.append({
                    "rule_id": rule["rule_id"], "kind": kind, "version": version,
                    "effective_from": rule_eff, "effective_to": rule_to or "",
                })
            applied_at = dt.datetime.now().isoformat(timespec="seconds")
            self.led.db.execute(
                """UPDATE policy_packs SET status='ACTIVE', applied_at=?, applied_by=?,
                     signature=? WHERE pack_id=?""",
                (applied_at, by, signature or "", pack_id))
            self.led.db.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) "
                "VALUES('policy_settings_sync_pending',"
                "lower(hex(randomblob(16))))"
            )
            after_rules = [
                dict(item) for item in self.led.db.execute(
                    "SELECT * FROM rules WHERE rule_id IN (%s) "
                    "ORDER BY rule_id, version"
                    % ",".join("?" for _ in affected_rule_ids),
                    tuple(affected_rule_ids),
                ).fetchall()
            ] if affected_rule_ids else []
            after_packs = [
                dict(item) for item in self.led.db.execute(
                    "SELECT pack_id, status, effective_to FROM policy_packs "
                    "ORDER BY pack_id"
                ).fetchall()
            ]
            application_id = self._audit(
                pack_id, "APPLY", by, pack_id=pack_id,
                detail={"effective_from": eff, "rules": written,
                        "sha256": row["sha256"], "candidate": actor,
                        "before_rules": before_rules,
                        "before_packs": before_packs,
                        "after_rules": after_rules,
                        "after_packs": after_packs},
            )
            if commit:
                self.led.db.commit()
            return {"pack_id": pack_id, "applied_at": applied_at, "by": by,
                    "rules": written, "effective_from": eff,
                    "application_id": application_id}
        except Exception:
            if started:
                self.led.db.rollback()
            raise

    def rollback(self, pack_id: str, by: str = "当前用户") -> dict:
        if self.led.db.in_transaction:
            raise PackError(
                "调用方已开启事务，不能嵌套执行独立政策回滚；"
                "请先完成或回滚外层事务"
            )
        started = False
        try:
            if not self.led.db.in_transaction:
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            result = self._rollback_impl(pack_id, by=by)
            if started:
                self.led.db.commit()
            return result
        except Exception:
            if started and self.led.db.in_transaction:
                self.led.db.rollback()
            raise

    def reverse_application(
        self, pack_id: str, by: str = "云端回滚", *, commit: bool = True,
        expected_rules: Optional[list] = None,
        expected_application_id: Optional[str] = None,
        allow_rolling_back_candidate_id: str = "",
    ) -> dict:
        """Reverse exactly one pack's latest APPLY snapshot."""
        started = False
        try:
            if commit:
                if self.led.db.in_transaction:
                    raise PackError("调用方事务中必须传入 commit=False")
                self.led.db.execute("BEGIN IMMEDIATE")
                started = True
            result = self._rollback_impl(
                pack_id, by=by, force_current=True,
                expected_rules=expected_rules,
                expected_application_id=expected_application_id,
                allow_rolling_back_candidate_id=allow_rolling_back_candidate_id,
            )
            if started:
                self.led.db.commit()
            return result
        except Exception:
            if started and self.led.db.in_transaction:
                self.led.db.rollback()
            raise

    def _rollback_impl(
        self, pack_id: str, by: str = "当前用户", *,
        force_current: bool = False,
        expected_rules: Optional[list] = None,
        expected_application_id: Optional[str] = None,
        allow_rolling_back_candidate_id: str = "",
    ) -> dict:
        """Return to a named pack by exactly reversing APPLY transactions."""
        target = self.get_pack(pack_id)
        if target is None:
            raise PackError(f"政策包不存在：{pack_id}")
        current = self.active_pack()
        if current is None:
            raise PackError("当前没有生效中的政策包，无法回滚到历史包")
        if force_current and str(current.get("pack_id") or "") != pack_id:
            raise PackError(
                f"精确逆转目标不一致：当前 ACTIVE 为 "
                f"{current.get('pack_id')}，请求撤销 {pack_id}"
            )
        undone = []
        guard = 0
        while current and (force_current or current["pack_id"] != pack_id):
            guard += 1
            if guard > 50:
                raise PackError("政策包历史链过深，停止自动回滚")
            auditing = self.led.db.execute(
                "SELECT audit_id, detail_json FROM policy_audit "
                "WHERE pack_id=? AND action='APPLY' ORDER BY rowid DESC LIMIT 1",
                (current["pack_id"],),
            ).fetchone()
            try:
                detail = json.loads(
                    (auditing["detail_json"] if auditing else "{}") or "{}"
                )
            except (TypeError, json.JSONDecodeError):
                detail = {}
            if (
                not isinstance(detail.get("before_rules"), list)
                or not isinstance(detail.get("before_packs"), list)
                or not isinstance(detail.get("after_rules"), list)
                or not isinstance(detail.get("after_packs"), list)
            ):
                raise PackError(
                    "该历史政策包缺少完整应用前/后快照，无法安全回滚；"
                    "请从备份恢复或人工重建政策链"
                )
            if (
                force_current
                and expected_rules is not None
                and not str(expected_application_id or "").strip()
            ):
                raise PackError("缺少政策应用代次凭据，拒绝自动逆转")
            if force_current and expected_application_id:
                actual_application_id = str(
                    auditing["audit_id"] if auditing else ""
                )
                if actual_application_id != str(expected_application_id):
                    raise PackError(
                        "应用凭据已变化，拒绝撤销非本次确认的政策版本"
                    )
            if force_current and expected_rules is not None:
                def rule_identity(items):
                    return sorted(
                        (
                            str(item.get("rule_id") or ""),
                            int(item.get("version") or 0),
                        )
                        for item in items
                        if isinstance(item, dict)
                    )
                if rule_identity(detail.get("rules") or []) != rule_identity(
                    expected_rules
                ):
                    raise PackError(
                        "应用规则凭据与云端登记不一致，拒绝撤销"
                    )
            undone_pack = str(current["pack_id"])
            written_versions = {
                (
                    str(item.get("rule_id") or ""),
                    int(item.get("version") or 0),
                )
                for item in detail.get("rules") or []
                if isinstance(item, dict)
            }
            before_rule_map = {
                (
                    str(item.get("rule_id") or ""),
                    int(item.get("version") or 0),
                ): item
                for item in detail.get("before_rules") or []
                if isinstance(item, dict)
            }
            snapshot_versions = {
                (
                    str(item.get("rule_id") or ""),
                    int(item.get("version") or 0),
                )
                for item in detail.get("before_rules") or []
                if isinstance(item, dict)
            }
            after_rule_map = {}
            for item in detail["after_rules"]:
                if not isinstance(item, dict):
                    continue
                key = (
                    str(item.get("rule_id") or ""),
                    int(item.get("version") or 0),
                )
                after_rule_map[key] = {
                    field: item.get(field)
                    for field in (
                        "rule_id", "version", "kind", "effective_from",
                        "effective_to", "status", "body_json", "pack_id",
                    )
                }
            if force_current and expected_rules is not None:
                for expected in expected_rules:
                    if not isinstance(expected, dict):
                        continue
                    key = (
                        str(expected.get("rule_id") or ""),
                        int(expected.get("version") or 0),
                    )
                    actual = after_rule_map.get(key)
                    if actual is None:
                        raise PackError(
                            f"云端规则凭据在应用后快照中不存在："
                            f"{key[0]} v{key[1]}"
                        )
                    for field in (
                        "pack_id", "status", "effective_from", "effective_to",
                    ):
                        if field not in expected:
                            continue
                        expected_value = expected.get(field)
                        if expected_value == "":
                            expected_value = None
                        if actual.get(field) != expected_value:
                            raise PackError(
                                f"云端规则凭据字段不一致：{key[0]} "
                                f"v{key[1]}.{field}"
                            )
            for written in detail.get("rules") or []:
                if not isinstance(written, dict):
                    raise PackError("应用规则凭据格式非法")
                key = (
                    str(written.get("rule_id") or ""),
                    int(written.get("version") or 0),
                )
                actual = after_rule_map.get(key)
                if not actual or not all(
                    actual.get(field) not in (None, "")
                    for field in (
                        "rule_id", "version", "kind", "status",
                        "effective_from",
                    )
                ):
                    raise PackError(
                        f"缺少完整应用规则凭据：{key[0]} v{key[1]}"
                    )
            restored_versions = {
                key for key, before in before_rule_map.items()
                if after_rule_map.get(key) != {
                    field: before.get(field)
                    for field in (
                        "rule_id", "version", "kind", "effective_from",
                        "effective_to", "status", "body_json", "pack_id",
                    )
                }
            }
            current_rules = {}
            affected_ids = sorted({
                rid for rid, _ in (written_versions | restored_versions)
            })
            if affected_ids:
                for row in self.led.db.execute(
                    "SELECT rule_id, version, kind, effective_from, "
                    "effective_to, status, body_json, pack_id FROM rules "
                    "WHERE rule_id IN (%s)"
                    % ",".join("?" for _ in affected_ids),
                    tuple(affected_ids),
                ).fetchall():
                    item = dict(row)
                    current_rules[(
                        str(item.get("rule_id") or ""),
                        int(item.get("version") or 0),
                    )] = item
            for key in sorted(written_versions | restored_versions):
                if key not in after_rule_map:
                    raise PackError(
                        f"应用后快照缺少规则凭据：{key[0]} v{key[1]}"
                    )
                if current_rules.get(key) != after_rule_map[key]:
                    raise PackError(
                        f"规则 {key[0]} v{key[1]} 在应用后已被独立修改，"
                        "禁止用旧快照覆盖"
                    )
            for rule_id in sorted({rid for rid, _ in written_versions}):
                current_versions = set()
                for row in self.led.db.execute(
                    "SELECT r.version, r.status, p.status AS pack_status "
                    "FROM rules r LEFT JOIN policy_packs p "
                    "ON p.pack_id=r.pack_id WHERE r.rule_id=?",
                    (rule_id,),
                ).fetchall():
                    if (
                        str(row["status"] or "") == "RETIRED"
                        and str(row["pack_status"] or "") == "ROLLED_BACK"
                    ):
                        continue
                    current_versions.add(int(row["version"]))
                allowed = {
                    version for rid, version in written_versions | snapshot_versions
                    if rid == rule_id
                }
                unexpected = sorted(current_versions - allowed)
                if unexpected:
                    raise PackError(
                        f"规则 {rule_id} 存在后续独立版本 {unexpected}，"
                        "禁止用旧快照覆盖"
                    )
            self.led.db.execute(
                "UPDATE policy_packs SET status='ROLLED_BACK' "
                "WHERE pack_id=?",
                (undone_pack,),
            )
            for written in detail.get("rules") or []:
                cursor = self.led.db.execute(
                    "UPDATE rules SET status='RETIRED' "
                    "WHERE rule_id=? AND version=? AND pack_id=? "
                    "AND status='ACTIVE'",
                    (
                        str(written.get("rule_id") or ""),
                        int(written.get("version") or 0),
                        undone_pack,
                    ),
                )
                if cursor.rowcount != 1:
                    raise PackError(
                        f"规则版本凭据不存在：{written.get('rule_id')}"
                        f" v{written.get('version')}"
                    )
            for rule in detail["before_rules"]:
                if not isinstance(rule, dict):
                    continue
                rule_key = (
                    str(rule.get("rule_id") or ""),
                    int(rule.get("version") or 0),
                )
                if rule_key not in restored_versions:
                    continue
                cursor = self.led.db.execute(
                    """UPDATE rules SET kind=?,effective_from=?,effective_to=?,
                              status=?,body_json=?,pack_id=?
                       WHERE rule_id=? AND version=?""",
                    (
                        rule.get("kind"), rule.get("effective_from"),
                        rule.get("effective_to"), rule.get("status"),
                        rule.get("body_json"), rule.get("pack_id"),
                        rule.get("rule_id"), rule.get("version"),
                    ),
                )
                if cursor.rowcount == 0:
                    self.led.db.execute(
                        """INSERT INTO rules(rule_id,version,kind,effective_from,
                                  effective_to,status,body_json,pack_id)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            rule.get("rule_id"), rule.get("version"),
                            rule.get("kind"), rule.get("effective_from"),
                            rule.get("effective_to"), rule.get("status"),
                            rule.get("body_json"), rule.get("pack_id"),
                        ),
                    )
            after_packs = {
                str(item.get("pack_id") or ""): (
                    str(item.get("status") or ""),
                    item.get("effective_to"),
                )
                for item in (detail.get("after_packs") or [])
                if isinstance(item, dict)
            }
            before_packs = {
                str(item.get("pack_id") or ""): item
                for item in detail["before_packs"]
                if isinstance(item, dict)
            }
            for pack_id_key, after_state in after_packs.items():
                before_item = before_packs.get(pack_id_key)
                before_state = (
                    str(before_item.get("status") or ""),
                    before_item.get("effective_to"),
                ) if before_item else None
                if pack_id_key != undone_pack and before_state == after_state:
                    continue
                current_pack = self.led.db.execute(
                    "SELECT status, effective_to FROM policy_packs "
                    "WHERE pack_id=?",
                    (pack_id_key,),
                ).fetchone()
                if (
                    current_pack
                    and str(current_pack["status"] or "") == "ROLLED_BACK"
                ):
                    continue
                current_state = (
                    str(current_pack["status"] or ""),
                    current_pack["effective_to"],
                ) if current_pack else None
                if current_state != after_state:
                    raise PackError(
                        f"政策包 {pack_id_key} 在应用后已被独立修改，"
                        "禁止用旧快照覆盖"
                    )
            for pack in detail["before_packs"]:
                if not isinstance(pack, dict):
                    continue
                current_pack = self.led.db.execute(
                    "SELECT status FROM policy_packs WHERE pack_id=?",
                    (pack.get("pack_id"),),
                ).fetchone()
                if current_pack and str(current_pack["status"] or "") == "ROLLED_BACK":
                    continue
                self.led.db.execute(
                    "UPDATE policy_packs SET status=?, effective_to=? "
                    "WHERE pack_id=?",
                    (
                        pack.get("status"), pack.get("effective_to"),
                        pack.get("pack_id"),
                    ),
                )
            self._sync_candidate_rollback(
                undone_pack,
                by,
                allow_rolling_back_candidate_id=(
                    allow_rolling_back_candidate_id
                ),
            )
            self.led.db.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) "
                "VALUES('policy_settings_sync_pending',"
                "lower(hex(randomblob(16))))"
            )
            undone.append(undone_pack)
            if force_current:
                break
            current = self.active_pack()
        if not force_current and (
            not current or current["pack_id"] != pack_id
        ):
            raise PackError("回滚快照未能恢复目标政策包")
        written = list(
            (detail.get("rules") or []) if undone else []
        )
        self._audit(pack_id, "ROLLBACK", by, pack_id=pack_id,
                    detail={"undone_packs": undone,
                            "written_rules": written})
        return {
            "pack_id": pack_id,
            "rolled_back_to": pack_id,
            "by": by,
            "previous": undone[0] if undone else pack_id,
            "undone_packs": undone,
            "rules": written,
        }

    def _sync_candidate_rollback(
        self,
        undone_pack: str,
        by: str,
        *,
        allow_rolling_back_candidate_id: str = "",
    ) -> None:
        """Keep cloud and standalone candidate lifecycles consistent."""
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        cloud_table = self.led.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='cloud_update_candidates'"
        ).fetchone()
        if cloud_table:
            from cloud_updates import append_cloud_audit
            cloud_rows = self.led.db.execute(
                "SELECT id, state, result_json FROM cloud_update_candidates "
                "WHERE kind='policy' AND state IN ('APPLIED','ROLLING_BACK')"
            ).fetchall()
            for row in cloud_rows:
                try:
                    result = json.loads(row["result_json"] or "{}")
                except (TypeError, json.JSONDecodeError) as exc:
                    raise PackError(
                        f"云端候选 {row['id']} 结果损坏，拒绝政策回滚"
                    ) from exc
                if str(result.get("pack_id") or "") != undone_pack:
                    continue
                if str(row["state"] or "") == "ROLLING_BACK":
                    if str(row["id"] or "") == str(
                        allow_rolling_back_candidate_id or ""
                    ):
                        continue
                    raise PackError(
                        f"云端候选 {row['id']} 正在执行回滚，"
                        "拒绝通过独立入口并发逆转"
                    )
                result.update({
                    "rolled_back_by": by,
                    "rolled_back_at": stamp,
                    "rolled_back_by_policy_store": True,
                })
                cursor = self.led.db.execute(
                    "UPDATE cloud_update_candidates SET state='ROLLED_BACK', "
                    "rolled_back_at=?, result_json=? "
                    "WHERE id=? AND state='APPLIED'",
                    (stamp, json.dumps(result, ensure_ascii=False),
                     row["id"]),
                )
                if cursor.rowcount != 1:
                    raise PackError(
                        f"云端候选 {row['id']} 状态已变化，政策回滚已取消"
                    )
                append_cloud_audit(
                    self.led,
                    str(row["id"]),
                    "ROLLBACK_EXTERNAL",
                    by,
                    {"pack_id": undone_pack},
                )
        self.led.db.execute(
            "UPDATE policy_candidates SET state='ROLLED_BACK', "
            "decided_at=?, decided_by=?, reason=? "
            "WHERE pack_id=? AND state='APPLIED'",
            (stamp, by, "政策包已通过独立入口回滚", undone_pack),
        )

    # ------------------------------------------------------------------ 回放
    def rule_for(self, event_date: str, rule_id: str) -> Optional[dict]:
        """按事件日期取当时生效的规则（历史报表用旧版本重算仍一致）。"""
        row = self.led.db.execute(
            "SELECT rule_id, version, kind, effective_from, effective_to, status,"
            " body_json, pack_id FROM rules WHERE rule_id=? AND status='ACTIVE' "
            "AND (effective_from IS NULL OR effective_from<=?) "
            "AND (effective_to IS NULL OR effective_to>?) "
            "ORDER BY version DESC LIMIT 1",
            (rule_id, event_date, event_date)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["body"] = json.loads(out.pop("body_json"))
        return out

    def rule_history(self, rule_id: str) -> list:
        rows = [dict(r) for r in self.led.db.execute(
            "SELECT rule_id, version, kind, effective_from, effective_to, status,"
            " body_json, pack_id FROM rules WHERE rule_id=? ORDER BY version",
            (rule_id,))]
        for r in rows:
            r["body"] = json.loads(r.pop("body_json"))
        return rows

    # ------------------------------------------------------------------ 审计链
    def _audit(self, ref_id: str, action: str, actor: str, *,
               pack_id: Optional[str] = None, detail: Optional[dict] = None) -> str:
        prev = self.led.db.execute(
            "SELECT hash FROM policy_audit ORDER BY rowid DESC LIMIT 1").fetchone()
        prev_hash = prev["hash"] if prev else ("0" * 64)
        audit_id = "PA-" + uuid.uuid4().hex[:12]
        at = dt.datetime.now().isoformat(timespec="seconds")
        payload = canonical_json({"audit_id": audit_id, "pack_id": pack_id,
                                  "action": action, "actor": actor, "at": at,
                                  "detail": detail or {}})
        digest = hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()
        self.led.db.execute(
            "INSERT INTO policy_audit(audit_id, pack_id, action, actor, at,"
            " detail_json, prev_hash, hash) VALUES(?,?,?,?,?,?,?,?)",
            (audit_id, pack_id, action, actor, at,
             canonical_json(detail or {}), prev_hash, digest))
        return audit_id

    def audit(self, limit: int = 100, pack_id: Optional[str] = None) -> list:
        sql = "SELECT * FROM policy_audit"
        args: tuple = ()
        if pack_id:
            sql += " WHERE pack_id=?"
            args = (pack_id,)
        rows = [dict(r) for r in self.led.db.execute(
            sql + " ORDER BY rowid DESC LIMIT ?", args + (int(limit),))]
        for r in rows:
            r["detail"] = json.loads(r.get("detail_json") or "{}")
        return list(reversed(rows))

    def verify_chain(self) -> list:
        """审计链校验：返回断链说明（空 = 完整）。"""
        rows = self.led.db.execute(
            "SELECT * FROM policy_audit ORDER BY rowid").fetchall()
        breaks = []
        prev = "0" * 64
        for r in rows:
            if r["prev_hash"] != prev:
                breaks.append(f"{r['audit_id']} prev_hash 不接")
            payload = canonical_json({"audit_id": r["audit_id"], "pack_id": r["pack_id"],
                                      "action": r["action"], "actor": r["actor"],
                                      "at": r["at"],
                                      "detail": json.loads(r["detail_json"] or "{}")})
            if hashlib.sha256((prev + payload).encode("utf-8")).hexdigest() != r["hash"]:
                breaks.append(f"{r['audit_id']} hash 不符")
            prev = r["hash"]
        return breaks

    # ------------------------------------------------------------------ 政策依据
    def basis_rows(self) -> list:
        """政策依据表数据：所有包（含 RETIRED）的文号条目，按生效日排序。"""
        out = []
        for pack in self.packs():
            for item in pack.get("basis") or []:
                out.append({"pack_id": pack["pack_id"], "version": pack["version"],
                            "status": pack["status"],
                            "effective_from": pack.get("effective_from") or "",
                            "doc_no": item.get("doc_no", ""),
                            "title": item.get("title", ""),
                            "date": item.get("date", ""),
                            "expires": item.get("expires", ""),
                            "url": item.get("url", "")})
        out.sort(key=lambda r: (r["effective_from"], r["doc_no"]))
        return out


def _normalized_body(body: dict) -> dict:
    """body 规范化：比率统一成分数字符串，便于比较与跨设备一致。"""
    out = {}
    for key, value in body.items():
        if key in ("rate", "levy_rate", "surcharge_rate", "cit_rate", "stamp_rate",
                   "ratio", "loan_rate"):
            frac = _fraction_text(value)
            out[key] = frac if frac is not None else value
        else:
            out[key] = value
    return out


def _bridge_body(body: dict) -> dict:
    """政策包 body → tax_rules body（比率转小数，供税率出口直接用）。"""
    out = {}
    for key, value in body.items():
        if key in ("rate", "levy_rate", "surcharge_rate", "cit_rate", "stamp_rate",
                   "ratio", "loan_rate"):
            num = _fraction_value(value)
            out[key] = num if num is not None else value
        else:
            out[key] = value
    return out


def _subject_refs(body: dict) -> list:
    refs = []
    for key in ("sub", "account", "subject", "to", "from"):
        value = body.get(key)
        if isinstance(value, str):
            refs.append(value)
        elif isinstance(value, dict):
            refs.extend(str(v) for v in value.values() if isinstance(v, str))
    return refs


def _validate_effective_body(
    rule_id: str, kind: str, body: dict, *, incoming: Optional[dict] = None,
) -> None:
    """Validate the merged rule body immediately before activation."""
    rate_keys = (
        "rate", "levy_rate", "surcharge_rate", "cit_rate",
        "stamp_rate", "ratio", "loan_rate",
    )
    declared_body = incoming if isinstance(incoming, dict) else {}
    if rule_id in ALLOWED_PACK_KINDS_BY_RULE:
        if kind not in ALLOWED_PACK_KINDS_BY_RULE[rule_id]:
            raise PackError(f"{rule_id}/{kind} 规则类型不兼容，禁止执行")
        unexpected = sorted(
            set(declared_body) - ALLOWED_INCOMING_KEYS_BY_KIND.get(kind, set())
        )
        if unexpected:
            raise PackError(
                f"{rule_id}/{kind} 不得携带未授权字段：{unexpected}"
            )
    if kind != "TAX_RATE" and any(key in declared_body for key in rate_keys):
        raise PackError(f"{rule_id}/{kind} 不得携带税率字段")
    if kind == "TAX_RATE":
        value = _fraction_value(body.get("rate"))
        if value is None or not math.isfinite(value) or not 0 <= value <= 0.5:
            raise PackError(f"{rule_id} 的 rate 不在允许范围 0–50%：{body.get('rate')!r}")
    declared_body = incoming if isinstance(incoming, dict) else {}
    if kind == "THRESHOLD":
        threshold_errors = validate_threshold_contract(
            rule_id,
            {**body, **declared_body},
        )
        if threshold_errors:
            raise PackError("；".join(threshold_errors))
    for key in (
        "monthly_exemption_threshold", "quarterly_exemption_threshold",
        "taxable_income_threshold", "threshold",
    ):
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PackError(f"{rule_id} 的 {key} 必须是数字")
        if not math.isfinite(float(value)) or value < 0:
            raise PackError(f"{rule_id} 的 {key} 必须是非负有限数")


def main(argv: Optional[list] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="政策包 CLI")
    ap.add_argument("ledger_db", type=Path)
    ap.add_argument("--list", action="store_true", help="列出政策包")
    ap.add_argument("--candidates", action="store_true", help="列出候选")
    ap.add_argument("--propose", type=Path, help="校验并登记候选（pack-*.json）")
    ap.add_argument("--confirm", metavar="CAND_ID", help="人工确认生效")
    ap.add_argument("--reject", metavar="CAND_ID", help="拒绝候选")
    ap.add_argument("--import", dest="import_pack", type=Path, help="离线导入包文件")
    ap.add_argument("--rollback", metavar="PACK_ID", help="回滚到该包")
    ap.add_argument("--audit", action="store_true", help="审计链")
    ap.add_argument("--verify", action="store_true", help="校验审计链")
    ap.add_argument("--basis", action="store_true", help="政策依据表")
    ap.add_argument("--rule-for", nargs=2, metavar=("DATE", "RULE_ID"), help="按日期回放")
    ap.add_argument("--by", default="当前用户")
    args = ap.parse_args(argv)

    led = Ledger(args.ledger_db, device="policy-cli")
    store = PolicyPackStore(led)
    try:
        if args.list:
            print(json.dumps(store.packs(), ensure_ascii=False, indent=1))
        elif args.candidates:
            print(json.dumps(store.candidates(), ensure_ascii=False, indent=1, default=str))
        elif args.propose:
            pack = json.loads(args.propose.read_text(encoding="utf-8"))
            print(json.dumps(store.propose(pack), ensure_ascii=False, indent=1))
        elif args.confirm:
            print(json.dumps(store.confirm(args.confirm, by=args.by),
                             ensure_ascii=False, indent=1, default=str))
        elif args.reject:
            print(json.dumps(store.reject(args.reject, by=args.by), ensure_ascii=False))
        elif args.import_pack:
            print(json.dumps({"pack_id": store.import_pack_file(args.import_pack)},
                             ensure_ascii=False))
        elif args.rollback:
            print(json.dumps(store.rollback(args.rollback, by=args.by),
                             ensure_ascii=False, indent=1))
        elif args.audit:
            print(json.dumps(store.audit(), ensure_ascii=False, indent=1))
        elif args.verify:
            breaks = store.verify_chain()
            print(json.dumps({"breaks": breaks, "ok": not breaks}, ensure_ascii=False))
        elif args.basis:
            print(json.dumps(store.basis_rows(), ensure_ascii=False, indent=1))
        elif args.rule_for:
            print(json.dumps(store.rule_for(args.rule_for[0], args.rule_for[1]),
                             ensure_ascii=False, indent=1))
        else:
            print(json.dumps({"packs": len(store.packs()),
                              "candidates": len(store.candidates("PENDING")),
                              "audit": len(store.audit(limit=10**6))}, ensure_ascii=False))
    finally:
        led.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
