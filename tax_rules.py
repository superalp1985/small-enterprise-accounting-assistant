"""tax_rules.py — 三税规则化（M3.3）。

增值税 / 附加税费 / 企业所得税 / 印花税的税率、免征阈值、申报频率与优惠口径
全部落 `rules` 表：可版本化、可挂政策包、可按生效日期取值。
代码里不再有散落的税率常量。

云端政策包更新 → `propose()` 写新 version（status=PENDING）→ 人点击确认 →
`activate()` 置 ACTIVE、旧版 SUPERSEDED → 报表与申报底稿立刻用新规则。

    python tax_rules.py <ledger.db> [--seed] [--period 2026-12]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parent

RULE_KINDS = ("vat", "surtax", "cit", "stamp_duty")
BUILTIN_PACK = "builtin-v1"
STATUS_ACTIVE = "ACTIVE"
STATUS_PENDING = "PENDING"
STATUS_SUPERSEDED = "SUPERSEDED"

# 规则 id 命名：<kind>-<scope>
RULE_ID_BY_KIND = {
    "vat": "vat-levy",
    "surtax": "surtax-levy",
    "cit": "cit-small-micro",
    "stamp_duty": "stamp-duty-rates",
}


def _today() -> str:
    return date.today().strftime("%Y-%m-%d")


def _rule_body_from_settings(kind: str, tax: Dict[str, Any]) -> Dict[str, Any]:
    """从 v1 设置提取内置规则体（单一事实来源仍是 settings，rules 是它的规则化外壳）。"""
    if kind == "vat":
        return {
            "rate": float(tax.get("vat_rate", 0.01)),
            "monthly_exemption_threshold": float(tax.get("vat_monthly_exemption_threshold", 0)),
            "quarterly_exemption_threshold": float(tax.get("vat_quarterly_exemption_threshold", 0)),
            "filing_frequency": str(tax.get("vat_filing_frequency", "按季")),
            "exempt_when_sales_below": "quarterly",
        }
    if kind == "surtax":
        return {
            "rate": float(tax.get("surcharge_rate", 0.06)),
            "bases": ["vat"],
            "filing_frequency": str(tax.get("vat_filing_frequency", "按季")),
            "local_surcharge_rate": 0.0,
        }
    if kind == "cit":
        return {
            "rate": float(tax.get("cit_rate", 0.05)),
            "filing_frequency": str(tax.get("cit_filing_frequency", "按季")),
            "small_micro_enterprise": True,
            "taxable_income_threshold": float(tax.get("cit_taxable_threshold", 3000000) or 3000000),
        }
    return {
        "filing_frequency": str(tax.get("stamp_duty_filing_frequency", "按季")),
        "rates": {"买卖合同": 0.0003, "借款合同": 0.00005, "租赁合同": 0.001},
    }


def seed_builtin_rules(ledger, settings: Dict[str, Any],
                       effective_from: Optional[str] = None,
                       pack_id: str = BUILTIN_PACK) -> Dict[str, Any]:
    """写入四条内置规则（幂等：同 rule_id+version 已存在且内容相同则跳过）。"""
    tax = settings.get("tax", {}) if isinstance(settings, dict) else {}
    accounting = settings.get("accounting", {}) if isinstance(settings, dict) else {}
    when = effective_from or str(accounting.get("opening_date") or "")[:10] or _today()
    written: Dict[str, Any] = {}
    for kind in RULE_KINDS:
        rule_id = RULE_ID_BY_KIND[kind]
        body = _rule_body_from_settings(kind, tax)
        existing = ledger.db.execute(
            "SELECT version, body_json FROM rules WHERE rule_id=? ORDER BY version DESC",
            (rule_id,)).fetchone()
        if existing and json.loads(existing["body_json"]) == body:
            written[kind] = {"rule_id": rule_id, "version": existing["version"],
                             "skipped": True}
            continue
        version = (existing["version"] + 1) if existing else 1
        ledger.db.execute(
            """INSERT OR REPLACE INTO rules(rule_id, version, kind, effective_from,
                    effective_to, status, body_json, pack_id)
               VALUES(?,?,?,?,?,?,?,?)""",
            (rule_id, version, kind, when, None, STATUS_ACTIVE,
             json.dumps(body, ensure_ascii=False, sort_keys=True), pack_id))
        written[kind] = {"rule_id": rule_id, "version": version, "skipped": False}
    ledger.db.commit()
    return written


def propose_rule(ledger, kind: str, body: Dict[str, Any], effective_from: str,
                 pack_id: Optional[str] = None, created_by: str = "cloud-policy") -> int:
    """政策候选：写一个新 version，status=PENDING，等人确认。"""
    rule_id = RULE_ID_BY_KIND.get(kind, f"{kind}-rule")
    last = ledger.db.execute(
        "SELECT COALESCE(MAX(version),0) v FROM rules WHERE rule_id=?",
        (rule_id,)).fetchone()["v"]
    version = last + 1
    ledger.db.execute(
        """INSERT INTO rules(rule_id, version, kind, effective_from, effective_to,
                status, body_json, pack_id) VALUES(?,?,?,?,?,?,?,?)""",
        (rule_id, version, kind, effective_from, None, STATUS_PENDING,
         json.dumps(body, ensure_ascii=False, sort_keys=True), pack_id))
    ledger.db.commit()
    return version


def activate_rule(ledger, rule_id: str, version: int, on: Optional[str] = None) -> Dict[str, Any]:
    """人点击确认：目标 version 置 ACTIVE，同 rule_id 的旧 ACTIVE 置 SUPERSEDED。"""
    when = on or _today()
    row = ledger.db.execute(
        "SELECT * FROM rules WHERE rule_id=? AND version=?", (rule_id, version)).fetchone()
    if row is None:
        raise KeyError(f"规则不存在：{rule_id} v{version}")
    # 旧版本不删状态，只关窗口：按生效日取值时自然让位给新版
    for old in ledger.db.execute(
            "SELECT version FROM rules WHERE rule_id=? AND status=? AND version<>? "
            "AND (effective_to IS NULL OR effective_to>?)",
            (rule_id, STATUS_ACTIVE, version, when)).fetchall():
        ledger.db.execute(
            "UPDATE rules SET effective_to=? WHERE rule_id=? AND version=?",
            (when, rule_id, old["version"]))
    ledger.db.execute(
        "UPDATE rules SET status=?, effective_from=COALESCE(?, effective_from) "
        "WHERE rule_id=? AND version=?",
        (STATUS_ACTIVE, when, rule_id, version))
    ledger.db.commit()
    return {"rule_id": rule_id, "version": version, "status": STATUS_ACTIVE,
            "effective_from": str(row["effective_from"])}


def reject_rule(ledger, rule_id: str, version: int) -> None:
    ledger.db.execute("UPDATE rules SET status='REJECTED' WHERE rule_id=? AND version=?",
                      (rule_id, version))
    ledger.db.commit()


def active_rules(ledger, kind: Optional[str] = None,
                 on: Optional[str] = None) -> List[Dict[str, Any]]:
    """生效中的规则（on 日期，默认今天）。"""
    when = on or _today()
    sql = ("SELECT * FROM rules WHERE status=? AND effective_from<=? "
           "AND (effective_to IS NULL OR effective_to>?)")
    args: List[Any] = [STATUS_ACTIVE, when, when]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY kind, version DESC"
    out = []
    for r in ledger.db.execute(sql, args).fetchall():
        d = dict(r)
        try:
            d["body"] = json.loads(d.pop("body_json"))
        except (json.JSONDecodeError, TypeError):
            d["body"] = {}
        out.append(d)
    return out


def resolve(ledger, kind: str, on: Optional[str] = None) -> Dict[str, Any]:
    """取某税种在 on 日期生效的规则体（最新版本优先）。"""
    rules = active_rules(ledger, kind, on)
    return rules[0]["body"] if rules else {}


def pending_rules(ledger) -> List[Dict[str, Any]]:
    out = []
    for r in ledger.db.execute(
            "SELECT * FROM rules WHERE status=? ORDER BY kind, version DESC",
            (STATUS_PENDING,)).fetchall():
        d = dict(r)
        d["body"] = json.loads(d["body_json"]) if d["body_json"] else {}
        out.append(d)
    return out


def tax_rates(ledger, on: Optional[str] = None,
              fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """三税税率与阈值（规则表为准，settings 兜底）。"""
    fb = fallback or {}
    vat = resolve(ledger, "vat", on)
    surtax = resolve(ledger, "surtax", on)
    cit = resolve(ledger, "cit", on)
    return {
        "vat_rate": vat.get("rate", fb.get("vat_rate", 0.0)),
        "vat_monthly_exemption": vat.get("monthly_exemption_threshold", 0.0),
        "vat_quarterly_exemption": vat.get("quarterly_exemption_threshold", 0.0),
        "vat_frequency": vat.get("filing_frequency", "按季"),
        "surtax_rate": surtax.get("rate", fb.get("surcharge_rate", 0.0)),
        "cit_rate": cit.get("rate", fb.get("cit_rate", 0.0)),
        "cit_frequency": cit.get("filing_frequency", "按季"),
        "cit_small_micro": cit.get("small_micro_enterprise", True),
        "sourced_from_rules": bool(vat or surtax or cit),
    }


def tax_preview(ledger, store, period: str) -> Dict[str, Any]:
    """用规则独立算三税，并与 v1 税务引擎对账（M4 起报表改用这里）。"""
    from finance_store import resolve_tax_period
    rates = tax_rates(ledger, period + "-28" if len(period) == 7 else None,
                      fallback=store.get_settings().get("tax", {}))
    summary = store.tax_summary(period)
    vat_period = summary["period"]
    invoices = [r for r in store.list_invoices()
                if str(r.get("invoice_date", ""))[:7] in set(vat_period["months"])]
    output_vat = sum(float(r.get("tax_amount") or 0) for r in invoices
                     if r.get("invoice_type") == "销项")
    input_vat = sum(float(r.get("tax_amount") or 0) for r in invoices
                    if r.get("invoice_type") == "进项" and r.get("deductible"))
    sales = sum(float(r.get("amount") or 0) for r in invoices
                if r.get("invoice_type") == "销项"
                and r.get("tax_treatment", "自动判断") != "不征税")
    threshold = (rates["vat_quarterly_exemption"]
                 if rates["vat_frequency"] == "按季" else rates["vat_monthly_exemption"])
    exempt = bool(threshold) and sales <= threshold
    # 小规模简易计税：应纳增值税 = 不含税销售额 × 征收率 − 可抵扣进项
    vat_payable = 0.0 if exempt else max(0.0, round(sales * rates["vat_rate"] - input_vat, 2))
    surtax = 0.0 if exempt else round(vat_payable * rates["surtax_rate"], 2)
    profit = float(summary.get("profit") or 0)
    cit_payable = round(max(0.0, profit) * rates["cit_rate"], 2)
    engine = {
        "vat_payable": float(summary.get("vat_payable") or 0),
        "surcharge": float(summary.get("surcharge") or 0),
        "cit_payable": float(summary.get("cit_payable") or 0),
        "input_vat": float(summary.get("input_vat") or 0),
        "output_vat": float(summary.get("output_vat") or 0),
        "profit": profit,
    }
    return {
        "period": period,
        "rates": rates,
        "exempt": exempt,
        "sales": round(sales, 2),
        "computed": {"vat_payable": vat_payable, "surtax": surtax,
                     "cit_payable": cit_payable},
        "engine": engine,
        "agreement": {
            "vat_payable": abs(vat_payable - engine["vat_payable"]) < 0.01,
            "surtax": abs(surtax - engine["surcharge"]) < 0.01,
            "cit_payable": abs(cit_payable - engine["cit_payable"]) < 0.01,
        },
    }


def _settings_for_seed(ledger_db: Path, settings_path: Optional[str]) -> Dict[str, Any]:
    """--seed 的设置来源：显式路径 → 账本同目录 settings.json → 新建空账套默认值。"""
    candidates: List[Path] = []
    if settings_path:
        candidates.append(Path(settings_path))
    candidates.append(ledger_db.parent / "settings.json")
    for cand in candidates:
        if cand.exists():
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "tax" in data:
                return data
    from finance_store import FinanceDataStore
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="tax-rules-"))
    return FinanceDataStore(tmp, "enterprise", "小企业会计",
                            "小企业会计准则").get_settings()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger_db")
    ap.add_argument("--seed", action="store_true", help="从 settings 写内置规则")
    ap.add_argument("--period", default=None)
    ap.add_argument("--settings", default=None, help="settings.json 路径（--seed 用）")
    args = ap.parse_args(argv)
    from ledger import Ledger
    led = Ledger(Path(args.ledger_db), device="tax-rules")
    try:
        if args.seed:
            settings = _settings_for_seed(Path(args.ledger_db), args.settings)
            print(json.dumps(seed_builtin_rules(led, settings), ensure_ascii=False, indent=1))
        on = (args.period + "-28") if args.period and len(args.period) == 7 else args.period
        print(json.dumps({"rates": tax_rates(led, on),
                          "active": [{k: r[k] for k in ("rule_id", "version", "kind",
                                                        "status", "pack_id")}
                                     for r in active_rules(led, on=on)],
                          "pending": len(pending_rules(led))},
                         ensure_ascii=False, indent=1))
    finally:
        led.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
