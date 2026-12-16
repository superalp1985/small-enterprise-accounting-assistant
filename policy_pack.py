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

PACK_KINDS = ("TAX_RATE", "THRESHOLD", "QUALIFICATION", "ALLOCATION_RULE",
              "REPORT_FORMULA", "SUBJECT_MAP", "POLICY_WINDOW")
PACK_STATUS = ("IMPORTED", "ACTIVE", "RETIRED", "ROLLED_BACK")
CAND_STATE = ("PENDING", "CONFIRMED", "REJECTED", "APPLIED")
# 政策依据表 / 增值税测算 / 所得税 等受政策影响的报表
AFFECTED_REPORTS = ("增值税测算", "所得税预缴", "所得税测算", "年度汇算准备",
                    "申报校验", "政策依据", "月度总览")
TAX_EVENT_PREFIXES = ("VAT_", "CIT_", "STAMP_", "SURTAX_", "TAX_")


class PackError(ValueError):
    """政策包校验/生效失败。"""


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def pack_sha256(pack: dict) -> str:
    """对 pack_id → rules 的规范化 JSON 计算 sha256（同包两台设备必一致）。

    规范化 = 键排序 + basis 按（文号, 日期）排序 + rules 按 rule_id 排序，
    所以同一份政策即使条目顺序不同，sha256 也一致。
    """
    core = {k: pack.get(k) for k in ("pack_id", "version", "issued_at",
                                     "effective_from", "basis", "rules")}
    basis = core.get("basis")
    if isinstance(basis, list):
        core["basis"] = sorted(basis, key=lambda b: canonical_json(b) if not isinstance(b, dict)
                               else (str(b.get("doc_no") or ""), str(b.get("date") or "")))
    rules = core.get("rules")
    if isinstance(rules, list):
        core["rules"] = sorted(rules, key=lambda r: canonical_json(r) if not isinstance(r, dict)
                               else (str(r.get("rule_id") or ""), str(r.get("kind") or "")))
    return hashlib.sha256(canonical_json(core).encode("utf-8")).hexdigest()


def _fraction_text(value: Any) -> Optional[str]:
    """比率写成 "1/100" 字符串分数；也接受 0.01 / "1%"。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            text = text[:-1] + "/100"
        return text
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
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            d = float(den.strip())
            return float(num.strip()) / d if d else None
        except Exception:
            return None
    if text.endswith("%"):
        text = text[:-1]
    try:
        return float(Rate.from_text(text).fraction)
    except Exception:
        try:
            return float(text)
        except Exception:
            return None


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
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                res.ok = False
                res.errors.append(f"rules[{i}] 不是对象")
                continue
            if not str(rule.get("rule_id") or "").strip():
                res.ok = False
                res.errors.append(f"rules[{i}] 缺 rule_id")
            if rule.get("kind") not in PACK_KINDS:
                res.ok = False
                res.errors.append(f"rules[{i}].kind 非法：{rule.get('kind')}")
            if not isinstance(rule.get("body"), dict) or not rule["body"]:
                res.ok = False
                res.errors.append(f"rules[{i}] 缺 body")

        # 2 basis 完整性：文号 + 日期，日期不得晚于 effective_from
        basis = pack.get("basis")
        eff = str(pack.get("effective_from") or "")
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
            for key, value in body.items():
                if key in ("note", "title", "doc_no", "url", "method", "form"):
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
                    if not isinstance(value, int) or value < 0:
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
                refs: Optional[list] = None, actor: str = "cloud-model") -> dict:
        """校验并登记候选。**不自动生效**。"""
        res = self.validate(pack)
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
        self.led.db.commit()
        return {"id": cand_id, "pack_id": pack_id, "state": state,
                "valid": res.ok, "errors": res.errors, "warnings": res.warnings,
                "impact": res.impact, "sha256": pack_sha256(pack)}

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
                signature: Optional[str] = None, notes: str = "") -> dict:
        """人工确认 → 包入库 + 规则生效 + 审计。**无确认永不自生效。**"""
        cand = self._candidate(candidate_id)
        if cand["state"] != "PENDING":
            raise PackError(f"候选状态非法：{cand['state']}（只有 PENDING 可确认）")
        errors = json.loads(cand.get("errors_json") or "[]")
        if errors:
            raise PackError("校验未过，不能确认：" + "；".join(errors))
        pack = json.loads(cand.get("candidate_json") or "{}")
        pack_id = self.import_pack(pack, notes=notes)
        self.apply(pack_id, by=by, signature=signature, actor=cand["id"])
        self.led.db.execute(
            "UPDATE policy_candidates SET state='APPLIED', decided_at=?, decided_by=?,"
            " reason=? WHERE id=?",
            (dt.datetime.now().isoformat(timespec="seconds"), by,
             notes or "确认生效", candidate_id))
        self.led.db.commit()
        return {"candidate_id": candidate_id, "pack_id": pack_id, "applied": True,
                "by": by, "pack": self.get_pack(pack_id)}

    def reject(self, candidate_id: str, by: str = "当前用户", reason: str = "") -> dict:
        cand = self._candidate(candidate_id)
        if cand["state"] != "PENDING":
            raise PackError(f"候选状态非法：{cand['state']}")
        self.led.db.execute(
            "UPDATE policy_candidates SET state='REJECTED', decided_at=?, decided_by=?,"
            " reason=? WHERE id=?",
            (dt.datetime.now().isoformat(timespec="seconds"), by, reason, candidate_id))
        self._audit(candidate_id, "REJECT", by, pack_id=cand["pack_id"],
                    detail={"reason": reason})
        self.led.db.commit()
        return {"candidate_id": candidate_id, "state": "REJECTED", "by": by}

    def _candidate(self, candidate_id: str) -> dict:
        row = self.led.db.execute(
            "SELECT * FROM policy_candidates WHERE id=?", (candidate_id,)).fetchone()
        if row is None:
            raise PackError(f"候选不存在：{candidate_id}")
        return dict(row)

    # ------------------------------------------------------------------ 包
    def import_pack(self, pack: dict, notes: str = "") -> str:
        """入库为 IMPORTED（不生效）。同包同 version 同 sha → 幂等。"""
        sha = pack_sha256(pack)
        pack_id = str(pack["pack_id"])
        existing = self.get_pack(pack_id)
        if existing and existing["sha256"] == sha:
            return pack_id
        if existing and existing["version"] == str(pack.get("version")):
            raise PackError(f"{pack_id} 已存在同 version 不同内容")
        self.led.db.execute(
            """INSERT INTO policy_packs(pack_id, version, sha256, issued_at,
                    applied_at, applied_by, notes, signature,
                    basis_json, rules_json, effective_from, effective_to, status, source)
               VALUES(?,?,?,?,NULL,NULL,?,?,?,?,?,?, 'IMPORTED', ?)
               ON CONFLICT(pack_id) DO UPDATE SET version=excluded.version,
                 sha256=excluded.sha256, issued_at=excluded.issued_at,
                 notes=excluded.notes, signature=excluded.signature,
                 basis_json=excluded.basis_json, rules_json=excluded.rules_json,
                 effective_from=excluded.effective_from, source=excluded.source""",
            (pack_id, str(pack.get("version") or ""), sha, pack.get("issued_at"),
             notes, pack.get("signature"),
             canonical_json(pack.get("basis") or []),
             canonical_json(pack.get("rules") or []),
             pack.get("effective_from"), pack.get("effective_to"),
             str(pack.get("source") or "offline")))
        self._audit(pack_id, "IMPORT", pack.get("applied_by") or "import",
                    pack_id=pack_id, detail={"sha256": sha, "version": pack.get("version")})
        self.led.db.commit()
        return pack_id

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
              signature: Optional[str] = None, actor: Optional[str] = None) -> dict:
        """生效：旧包 RETIRED、新包 ACTIVE、规则写 rules 表、审计留痕。"""
        row = self.get_pack(pack_id)
        if row is None:
            raise PackError(f"政策包不存在：{pack_id}")
        eff = str(row.get("effective_from") or "")
        if not eff:
            raise PackError(f"{pack_id} 缺 effective_from，无法生效")
        # 旧 ACTIVE 包退休（保留记录）
        for old in self.packs(status="ACTIVE"):
            if old["pack_id"] == pack_id:
                continue
            self.led.db.execute(
                "UPDATE policy_packs SET status='RETIRED', effective_to=? WHERE pack_id=?",
                (eff, old["pack_id"]))
        # 规则落 rules 表（与 tax_rules 打通：按生效日版本化）
        written = []
        for rule in json.loads(row.get("rules_json") or "[]"):
            kind = RULE_ID_TO_KIND.get(str(rule.get("rule_id") or ""))
            if not kind:
                continue
            body = _bridge_body(rule.get("body") or {})
            if rule.get("note"):
                body.setdefault("note", str(rule["note"]))
            version = propose_rule(self.led, kind, body, eff, pack_id=pack_id)
            activate_rule(self.led, RULE_ID_BY_KIND[kind], version, on=eff)
            written.append({"rule_id": rule["rule_id"], "kind": kind, "version": version})
        self.led.db.execute(
            """UPDATE policy_packs SET status='ACTIVE', applied_at=?, applied_by=?,
                 signature=? WHERE pack_id=?""",
            (dt.datetime.now().isoformat(timespec="seconds"), by,
             signature or "", pack_id))
        self._audit(pack_id, "APPLY", by, pack_id=pack_id,
                    detail={"effective_from": eff, "rules": written,
                            "sha256": row["sha256"], "candidate": actor})
        self.led.db.commit()
        return {"pack_id": pack_id, "applied_at": row["applied_at"], "by": by,
                "rules": written, "effective_from": eff}

    def rollback(self, pack_id: str, by: str = "当前用户") -> dict:
        """回滚 = 让另一个包重新生效（不删记录）。"""
        row = self.get_pack(pack_id)
        if row is None:
            raise PackError(f"政策包不存在：{pack_id}")
        current = self.active_pack()
        self.led.db.execute(
            "UPDATE policy_packs SET status='ROLLED_BACK' WHERE pack_id=? AND status='ACTIVE'",
            (pack_id,))
        if current and current["pack_id"] != pack_id:
            self.led.db.execute(
                "UPDATE policy_packs SET status='RETIRED' WHERE pack_id=?",
                (current["pack_id"],))
        # 规则回到该包的取值
        written = []
        for rule in json.loads(row.get("rules_json") or "[]"):
            kind = RULE_ID_TO_KIND.get(str(rule.get("rule_id") or ""))
            if not kind:
                continue
            body = _bridge_body(rule.get("body") or {})
            body["note"] = "rollback"
            on = row.get("effective_from") or ""
            version = propose_rule(self.led, kind, body, on, pack_id=pack_id)
            activate_rule(self.led, RULE_ID_BY_KIND[kind], version, on=on or None)
            written.append({"rule_id": rule["rule_id"], "kind": kind, "version": version})
        self.led.db.execute(
            "UPDATE policy_packs SET status='ACTIVE' WHERE pack_id=?", (pack_id,))
        self._audit(pack_id, "ROLLBACK", by, pack_id=pack_id,
                    detail={"previous": current["pack_id"] if current else None,
                            "rules": written})
        self.led.db.commit()
        return {"pack_id": pack_id, "rolled_back_to": pack_id, "by": by,
                "previous": current["pack_id"] if current else None, "rules": written}

    # ------------------------------------------------------------------ 回放
    def rule_for(self, event_date: str, rule_id: str) -> Optional[dict]:
        """按事件日期取当时生效的规则（历史报表用旧版本重算仍一致）。"""
        row = self.led.db.execute(
            "SELECT rule_id, version, kind, effective_from, effective_to, status,"
            " body_json, pack_id FROM rules WHERE rule_id=? "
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
            sql + " ORDER BY rowid DESC LIMIT ?", (int(limit),) + args)]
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
