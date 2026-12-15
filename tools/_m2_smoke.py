#!/usr/bin/env python3
"""M2 冒烟：94 类内置事件全部渲染 + 过账，断言不变量 0 违例。

`tools/verify_m2.py` 调用；也可单独跑：
    ../.venv/bin/python tools/_m2_smoke.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from events import EventEngine, TemplateError          # noqa: E402
from ledger import Ledger                              # noqa: E402

DEFAULTS = {
    "amount": "1000.00", "gross": "10000.00", "commission": "500.00", "fee": "60.00",
    "deposit": "200.00", "refund": "100.00", "tax": "800.00", "tax_rate": "0.03",
    "levy_rate": "0.03", "surcharge_rate": "0.12", "stamp_rate": "0.0003",
    "cit_rate": "0.05", "ratio": "1/2", "profit": "100000.00",
    "declared": "12000.00", "prepaid": "9000.00", "depreciation": "2000.00",
    "salvage": "300.00", "proceeds": "3000.00", "employer_social": "300.00",
    "employee_social": "100.00", "employer_part": "300.00", "employee_part": "100.00",
    "withheld_iit": "50.00", "withheld_social": "100.00", "premium": "200.00",
    "discount_interest": "20.00", "process_fee": "80.00", "unit_price": "10.00",
    "interest": "50.00", "qty": "100", "heads": "3", "years": "5", "months": "12",
    "progress": "100",
    "lines": [{"sub": "5602", "side": "D", "amount": "100.00"},
              {"sub": "1002", "side": "C", "amount": "100.00"}],
}
FALLBACK = {"money": "100.00", "rate": "0.03", "qty": "1", "text": "T",
            "date": "2026-01-05", "account": "1002", "bool": True,
            "lines": DEFAULTS["lines"], "json": {}}


def sample(spec: dict) -> dict:
    return {name: DEFAULTS.get(name, FALLBACK[kind])
            for name, kind in (spec.get("params") or {}).items()}


def main() -> int:
    registry = json.loads((REPO / "event_types_builtin.json").read_text(encoding="utf-8"))
    tmp = tempfile.mkdtemp()
    led = Ledger(Path(tmp) / "smoke.db", device="m2-smoke")
    eng = EventEngine(led)

    posted, failed, legs_total = 0, [], 0
    # 期初先建账，保证结转类事件有数可结
    eng.post("OPENING_BALANCE", {"lines": [
        {"sub": "1002", "side": "D", "amount": "200000.00"},
        {"sub": "3001", "side": "C", "amount": "200000.00"}]}, occurred_at="2026-01-01")
    posted += 1

    for i, item in enumerate(registry):
        code = item["code"]
        spec = item["template"]
        params = sample(spec)
        day = f"2026-{(i % 12) + 1:02d}-{(i % 27) + 1:02d}"
        try:
            if code == "PERIOD_CLOSE":
                params = {"period": "2026-01"}
            elif code == "YEAR_CLOSE":
                params = {"period": "2026-12"}
            elif code == "REVERSAL":
                params = {"original_voucher": eng.voucher_of(
                    _last_voucher(led)) or "V-2026-01-0001", "ratio": "1/2"}
            elif code == "CUSTOM":
                eng.register_custom({
                    "code": "CUSTOM_SMOKE", "name": "冒烟自定义", "version": 1,
                    "params": {"amount": "money"},
                    "legs": [{"sub": "5602", "side": "D", "expr": "amount"},
                             {"sub": "1002", "side": "C", "expr": "amount"}]})
                params = {"template_id": "CUSTOM_SMOKE", "values": {"amount": "88.00"}}
            rendered = eng.render(code, params, occurred_at=day)
            eid = eng.post(code, params, occurred_at=day)
            traced = eng.trace_legs(eid)
            if sum(t["amount_minor"] for t in traced if t["side"] == "D") != rendered.debit_total():
                failed.append((code, "追溯金额与渲染不一致"))
                continue
            legs_total += len(rendered.legs)
            posted += 1
        except TemplateError as exc:
            failed.append((code, str(exc)[:90]))
        except Exception as exc:                            # noqa: BLE001
            failed.append((code, f"{type(exc).__name__}: {exc}"[:90]))

    led.rebuild_balances()
    bad = led.invariants()
    counts = led.db.execute(
        "SELECT (SELECT COUNT(*) FROM events) e, (SELECT COUNT(*) FROM vouchers) v, "
        "(SELECT COUNT(*) FROM postings) p, (SELECT COUNT(*) FROM allocations) a, "
        "(SELECT COUNT(*) FROM balances) b, (SELECT COUNT(*) FROM differences) d").fetchone()
    led.close()

    print(json.dumps({"posted": posted, "failed": failed, "legs": legs_total,
                      "invariants": bad[:5], "invariant_count": len(bad),
                      "counts": dict(counts)}, ensure_ascii=False))
    expected = len(registry) + 1          # 94 类 + 期初建账
    ok = (posted == expected and not failed and not bad
          and counts["e"] == counts["v"] == expected
          and counts["p"] == counts["a"] == legs_total + 2)
    print("SMOKE", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def _last_voucher(led) -> str:
    row = led.db.execute("SELECT voucher_no FROM vouchers ORDER BY voucher_date DESC, "
                         "voucher_no DESC LIMIT 1").fetchone()
    return row["voucher_no"] if row else ""


if __name__ == "__main__":
    raise SystemExit(main())
