"""事件模板机器规格（94 类内置事件的参数与借贷腿）。

与 `event_types_builtin.json` 的人工散文（scene/legs/fields）同源：
本文件给出**可执行**的部分 —— 参数表 + 借贷腿表达式 + 可涉及科目，
由 `gen_event_catalog.py` 合并写进 `event_types_builtin.json` 的 `template` 键。

约定
----
- 科目代码取自 `account_catalog_small_enterprise.json`（66 个，扁平无子目）。
- `params`：name → kind，kind ∈ money|rate|qty|text|date|account|bool。
- `legs`：[(sub, side, expr, bal)]，side ∈ D|C；expr 是参数上的算术表达式
  （ money 以「元」为单位、rate 以小数表示，如 0.03）；`bal=True` 的那条腿
  作为**平衡腿**，由其余腿倒挤，保证凭证 Σ借 = Σ贷 且净额腿精确。
- `sub` 也可以是 account 参数名（如 OPENING_BALANCE 的 `subject`）。
- `accounts`：该事件还可能涉及的科目（参数驱动型事件），用于 66 科目覆盖断言。
- `dynamic`：由 `events.py` 的处理器生成腿（结转损益、冲销、调账、自定义）。
"""

from __future__ import annotations

# 66 个科目全集（覆盖断言用）
ALL_ACCOUNTS = [
    "1001", "1002", "1012", "1101", "1121", "1122", "1123", "1131", "1132",
    "1221", "1401", "1402", "1403", "1404", "1405", "1407", "1408", "1411",
    "1421", "1501", "1511", "1601", "1602", "1604", "1605", "1606", "1621",
    "1622", "1701", "1702", "1801", "1901", "2001", "2201", "2202", "2203",
    "2211", "2221", "2231", "2232", "2241", "2401", "2501", "2701", "3001",
    "3002", "3101", "3103", "3104", "4001", "4101", "4301", "4401", "4403",
    "5001", "5051", "5111", "5301", "5401", "5402", "5403", "5601", "5602",
    "5603", "5711", "5801",
]

# 损益类科目（期末结转用）
PL_CREDIT = ["5001", "5051", "5111", "5301"]          # 贷方正常 → 结转时借记
PL_DEBIT = ["5401", "5402", "5403", "5601", "5602", "5603", "5711", "5801"]

# 常用速记
MONEY = "money"
RATE = "rate"
QTY = "qty"
TEXT = "text"
DATE = "date"
ACC = "account"
BOOL = "bool"
JSON = "json"


def _base(amount: bool = True, date: bool = True, note: bool = True, **extra) -> dict:
    """常用参数组合。"""
    p: dict[str, str] = {}
    if amount:
        p["amount"] = MONEY
    if date:
        p["date"] = DATE
    if note:
        p["note"] = TEXT
    p.update(extra)
    return p


# code -> spec
SPEC: dict[str, dict] = {
    # ---------------- 建账 ----------------
    "OPENING_BALANCE": {
        "params": {"lines": "lines"},
        "dynamic": "lines",
        "accounts": ALL_ACCOUNTS,
    },

    # ---------------- 资金 ----------------
    "BANK_RECEIPT": {
        "params": _base(counterparty=TEXT),
        "legs": [("1002", "D", "amount"), ("1122", "C", "amount")],
        "accounts": ["1221", "2203", "2241", "5301"],
    },
    "BANK_PAYMENT": {
        "params": _base(),
        "legs": [("5602", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["2202", "2221", "2211", "5601", "5603", "1403", "1405"],
    },
    "BANK_TRANSFER": {
        "params": _base(amount_from=ACC, amount_to=ACC),
        "legs": [("amount_to", "D", "amount"), ("amount_from", "C", "amount")],
        "accounts": ["1001", "1002", "1012"],
    },
    "BANK_FEE": {
        "params": _base(),
        "legs": [("5603", "D", "amount"), ("1002", "C", "amount")],
    },
    "BANK_INTEREST": {
        "params": _base(amount=False, note=False, interest=MONEY),
        "legs": [("1002", "D", "interest"), ("5603", "C", "interest")],
    },
    "CASH_RECEIPT": {
        "params": _base(),
        "legs": [("1001", "D", "amount"), ("5001", "C", "amount")],
        "accounts": ["1122", "1221", "2203", "5051"],
    },
    "CASH_PAYMENT": {
        "params": _base(),
        "legs": [("5602", "D", "amount"), ("1001", "C", "amount")],
        "accounts": ["5601", "5603", "2202", "2211"],
    },
    "PETTY_CASH": {
        "params": _base(),
        "legs": [("1221", "D", "amount"), ("1001", "C", "amount")],
        "accounts": ["5601", "5602", "1002"],
    },
    "THIRD_PARTY_RECEIPT": {
        "params": _base(fee=MONEY, platform=TEXT),
        "legs": [("1012", "D", "amount-fee"), ("5601", "D", "fee", True), ("1122", "C", "amount")],
        "bal": 1,
    },
    "THIRD_PARTY_PAYMENT": {
        "params": _base(platform=TEXT),
        "legs": [("5601", "D", "amount"), ("1012", "C", "amount")],
        "accounts": ["2202", "5602"],
    },
    "PLATFORM_SETTLEMENT": {
        # 净额拆分恒等式：货款 - 佣金 - 手续费 - 保证金 - 退款 = 净额
        "params": _base(amount=False, gross=MONEY, commission=MONEY, fee=MONEY,
                        deposit=MONEY, refund=MONEY, tax=MONEY, platform=TEXT),
        "legs": [("1012", "D", "gross-commission-fee-deposit-refund"),
                 ("5601", "D", "commission"),
                 ("5601", "D", "fee"),
                 ("1221", "D", "deposit"),
                 ("2203", "D", "refund"),
                 ("5001", "C", "gross-tax"),
                 ("2221", "C", None, True)],
        "bal": 6,
    },
    "PLATFORM_FEE": {
        "params": _base(platform=TEXT),
        "legs": [("5601", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1012"],
    },
    "DEPOSIT_RECEIVED": {
        "params": _base(counterparty=TEXT),
        "legs": [("1002", "D", "amount"), ("2241", "C", "amount")],
    },
    "DEPOSIT_REFUND": {
        "params": _base(counterparty=TEXT, forfeit=MONEY),
        "legs": [("2241", "D", "amount"), ("1002", "C", "amount-forfeit"),
                 ("5051", "C", "forfeit", True)],
        "bal": 2,
    },

    # ---------------- 销售 ----------------
    "SALE_INVOICED": {
        "params": _base(tax_rate=RATE, buyer=TEXT, invoice_no=TEXT),
        "legs": [("1122", "D", "amount*(1+tax_rate)"), ("5001", "C", "amount"),
                 ("2221", "C", "amount*tax_rate", True)],
        "bal": 2,
        "accounts": ["1002", "1012", "1121"],
    },
    "SALE_UNINVOICED": {
        "params": _base(tax_rate=RATE),
        "legs": [("1122", "D", "amount*(1+tax_rate)"), ("5001", "C", "amount"),
                 ("2221", "C", "amount*tax_rate", True)],
        "bal": 2,
        "accounts": ["1002", "1012"],
    },
    "SALE_RETURN": {
        "params": _base(tax_rate=RATE, original_doc=TEXT),
        "legs": [("5001", "D", "amount"), ("2221", "D", "amount*tax_rate"),
                 ("1122", "C", "amount*(1+tax_rate)", True)],
        "bal": 2,
    },
    "SALE_DISCOUNT": {
        "params": _base(original_doc=TEXT),
        "legs": [("5001", "D", "amount"), ("1122", "C", "amount")],
    },
    "SALE_RECEIPT": {
        "params": _base(writeoff_no=TEXT),
        "legs": [("1002", "D", "amount"), ("1122", "C", "amount")],
        "accounts": ["1012", "1001"],
    },
    "ADVANCE_RECEIPT": {
        "params": _base(contract_no=TEXT),
        "legs": [("1002", "D", "amount"), ("2203", "C", "amount")],
        "accounts": ["1012"],
    },
    "ADVANCE_RECOGNIZE": {
        "params": _base(contract_no=TEXT, tax_rate=RATE),
        "legs": [("2203", "D", "amount"), ("5001", "C", "amount/(1+tax_rate)"),
                 ("2221", "C", None, True)],
        "bal": 2,
    },
    "SALE_SERVICE_CONFIRM": {
        "params": _base(contract_no=TEXT, tax_rate=RATE, progress=QTY),
        "legs": [("1122", "D", "amount*(1+tax_rate)"), ("5001", "C", "amount"),
                 ("2221", "C", "amount*tax_rate", True)],
        "bal": 2,
    },
    "OTHER_BUSINESS_INCOME": {
        "params": _base(),
        "legs": [("1002", "D", "amount"), ("5051", "C", "amount")],
        "accounts": ["1122", "5402"],
    },

    # ---------------- 采购 ----------------
    "PURCHASE_INVOICED": {
        "params": _base(tax_rate=RATE, vendor=TEXT, invoice_no=TEXT),
        "legs": [("1405", "D", "amount"), ("2221", "D", "amount*tax_rate"),
                 ("2202", "C", "amount*(1+tax_rate)", True)],
        "bal": 2,
        "accounts": ["1403", "1401", "1402", "1123"],
    },
    "PURCHASE_ESTIMATE": {
        "params": _base(vendor=TEXT),
        "legs": [("1403", "D", "amount"), ("2202", "C", "amount")],
        "accounts": ["1405", "1401"],
    },
    "PURCHASE_PAYMENT": {
        "params": _base(writeoff_no=TEXT),
        "legs": [("2202", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1123", "2201"],
    },
    "PURCHASE_RETURN": {
        "params": _base(original_doc=TEXT),
        "legs": [("2202", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["1405", "1221", "2201"],
    },
    "PREPAYMENT": {
        "params": _base(contract_no=TEXT),
        "legs": [("1123", "D", "amount"), ("1002", "C", "amount")],
    },
    "PREPAYMENT_OFFSET": {
        "params": _base(contract_no=TEXT),
        "legs": [("1405", "D", "amount"), ("1123", "C", "amount")],
        "accounts": ["1403", "2202"],
    },

    # ---------------- 存货 ----------------
    "INVENTORY_IN": {
        "params": _base(unit_price=MONEY, qty=QTY),
        "legs": [("1403", "D", "amount"), ("2202", "C", "amount")],
        "accounts": ["1405", "1401", "1402", "4001", "1411"],
    },
    "INVENTORY_OUT": {
        "params": _base(doc_no=TEXT, qty=QTY),
        "legs": [("5401", "D", "amount"), ("1405", "C", "amount")],
        "accounts": ["1403", "1411", "1405"],
    },
    "INVENTORY_COUNT": {
        "params": _base(doc_no=TEXT, qty=QTY),
        "legs": [("1901", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["1405", "1411", "1601"],
    },
    "INVENTORY_LOSS": {
        "params": _base(reason=TEXT),
        "legs": [("1901", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["1405", "1411", "1601"],
    },
    "CONSIGN_PROCESSING": {
        "params": _base(contract_no=TEXT, process_fee=MONEY),
        "legs": [("1408", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["5601", "5602", "1405"],
    },

    # ---------------- 成本 ----------------
    "PRODUCTION_ISSUE": {
        "params": _base(doc_no=TEXT),
        "legs": [("4001", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["2211", "4101", "1411"],
    },
    "PRODUCTION_COMPLETE": {
        "params": _base(doc_no=TEXT, qty=QTY),
        "legs": [("1405", "D", "amount"), ("4001", "C", "amount")],
    },
    "MANUFACTURING_OVERHEAD": {
        "params": _base(),
        "legs": [("4101", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1403", "1602", "4001", "5602"],
    },
    "RND_EXPENSE": {
        "params": _base(project=TEXT),
        "legs": [("4301", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["2211", "5602", "1701"],
    },
    "CONSTRUCTION_COST": {
        "params": _base(project=TEXT, contract_no=TEXT),
        "legs": [("4401", "D", "amount"), ("1403", "C", "amount")],
        "accounts": ["2211", "4403", "1002"],
    },

    # ---------------- 资产 ----------------
    "BIOLOGICAL_ASSET": {
        "params": _base(qty=QTY),
        "legs": [("1421", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1621", "1622", "5401"],
    },
    "FA_PURCHASE": {
        "params": _base(tax_rate=RATE, asset_name=TEXT, years=QTY),
        "legs": [("1601", "D", "amount"), ("2221", "D", "amount*tax_rate"),
                 ("1002", "C", "amount*(1+tax_rate)", True)],
        "bal": 2,
        "accounts": ["2202", "1604"],
    },
    "FA_DEPRECIATION": {
        "params": _base(asset_name=TEXT),
        "legs": [("5602", "D", "amount"), ("1602", "C", "amount")],
        "accounts": ["4101", "5601", "1622", "1702"],
    },
    "FA_DISPOSAL": {
        "params": _base(asset_name=TEXT, proceeds=MONEY, depreciation=MONEY),
        # 处置：累计折旧 + 收款 + 损益（倒挤） = 固定资产原值
        "legs": [("1602", "D", "depreciation"), ("1002", "D", "proceeds"),
                 ("5301", "C", None, True, "5711"), ("1601", "C", "amount")],
        "bal": 2,
    },
    "FA_SCRAP": {
        "params": _base(asset_name=TEXT, salvage=MONEY, depreciation=MONEY, reason=TEXT),
        # 报废：累计折旧 + 残料 + 净损失（倒挤） = 固定资产原值
        "legs": [("1602", "D", "depreciation"), ("1001", "D", "salvage"),
                 ("5711", "D", None, True, "5301"), ("1601", "C", "amount")],
        "bal": 2,
    },
    "CIP_START": {
        "params": _base(project=TEXT),
        "legs": [("1604", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1605", "2202"],
    },
    "CIP_COMPLETE": {
        "params": _base(project=TEXT),
        "legs": [("1601", "D", "amount"), ("1604", "C", "amount")],
    },
    "IA_PURCHASE": {
        "params": _base(asset_name=TEXT, years=QTY),
        "legs": [("1701", "D", "amount"), ("1002", "C", "amount")],
    },
    "IA_AMORTIZATION": {
        "params": _base(),
        "legs": [("5602", "D", "amount"), ("1702", "C", "amount")],
        "accounts": ["5601", "4101"],
    },
    "LOW_VALUE": {
        "params": _base(item=TEXT, qty=QTY),
        "legs": [("5602", "D", "amount"), ("1411", "C", "amount")],
        "accounts": ["4101"],
    },
    "FINANCIAL_ASSET": {
        "params": _base(target=TEXT, kind_text=TEXT),
        "legs": [("1511", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1101", "1501", "1131", "1132", "5111", "1002"],
    },

    # ---------------- 票据 ----------------
    "NOTE_RECEIVED": {
        "params": _base(note_no=TEXT, due_date=DATE),
        "legs": [("1121", "D", "amount"), ("1122", "C", "amount")],
    },
    "NOTE_ENDORSED": {
        "params": _base(note_no=TEXT, endorsee=TEXT),
        "legs": [("2202", "D", "amount"), ("1121", "C", "amount")],
        "accounts": ["1403", "1405"],
    },
    "NOTE_DISCOUNTED": {
        "params": _base(note_no=TEXT, discount_interest=MONEY),
        "legs": [("1002", "D", "amount-discount_interest"),
                 ("5603", "D", "discount_interest"),
                 ("1121", "C", "amount", True)],
        "bal": 2,
    },
    "NOTE_HONORED": {
        "params": _base(note_no=TEXT, result=TEXT),
        "legs": [("1002", "D", "amount"), ("1121", "C", "amount")],
        "accounts": ["1122"],
    },
    "NOTE_PAYABLE_ISSUED": {
        "params": _base(note_no=TEXT, due_date=DATE),
        "legs": [("1403", "D", "amount"), ("2201", "C", "amount")],
        "accounts": ["2202", "1405"],
    },
    "NOTE_PAYABLE_PAID": {
        "params": _base(note_no=TEXT),
        "legs": [("2201", "D", "amount"), ("1002", "C", "amount")],
    },

    # ---------------- 费用 ----------------
    "EXPENSE": {
        "params": _base(department=TEXT, invoice_no=TEXT),
        "legs": [("5602", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["5601", "5603", "4301", "1221", "1001"],
    },
    "EXPENSE_ACCRUAL": {
        "params": _base(period=TEXT),
        "legs": [("5602", "D", "amount"), ("2241", "C", "amount")],
        "accounts": ["5601", "1123"],
    },
    "PREPAID_EXPENSE": {
        "params": _base(period=TEXT),
        "legs": [("1801", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1123"],
    },
    "AMORTIZATION": {
        "params": _base(period=TEXT, months=QTY),
        "legs": [("5602", "D", "amount"), ("1801", "C", "amount")],
        "accounts": ["5601", "1123"],
    },
    "TRAVEL": {
        "params": _base(trip=TEXT),
        "legs": [("5602", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1001", "1221"],
    },
    "ENTERTAINMENT": {
        "params": _base(purpose=TEXT, heads=QTY),
        "legs": [("5602", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1001"],
    },

    # ---------------- 人工 ----------------
    "PAYROLL_ACCRUAL": {
        "params": _base(period=TEXT, employer_social=MONEY, employee_social=MONEY),
        "legs": [("5602", "D", "amount+employer_social"), ("2211", "C", "amount"),
                 ("2241", "C", "employer_social", True)],
        "bal": 2,
        "accounts": ["5601", "4001"],
    },
    "PAYROLL_PAYMENT": {
        "params": _base(period=TEXT, withheld_iit=MONEY, withheld_social=MONEY),
        "legs": [("2211", "D", "amount+withheld_iit+withheld_social"),
                 ("1002", "C", "amount"),
                 ("2221", "C", "withheld_iit"),
                 ("2241", "C", "withheld_social", True)],
        "bal": 3,
    },
    "SOCIAL_INSURANCE": {
        "params": _base(period=TEXT, employer_part=MONEY, employee_part=MONEY),
        "legs": [("2211", "D", "employee_part"), ("2241", "D", "employer_part"),
                 ("1002", "C", "employer_part+employee_part", True)],
        "bal": 2,
    },
    "IIT_WITHHOLD": {
        "params": _base(period=TEXT, heads=QTY),
        "legs": [("2211", "D", "amount"), ("2221", "C", "amount")],
    },
    "EMPLOYEE_ADVANCE": {
        "params": _base(handler=TEXT),
        "legs": [("1221", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["1001", "5602"],
    },
    "SEVERANCE": {
        "params": _base(handler=TEXT),
        "legs": [("5602", "D", "amount"), ("2211", "C", "amount")],
    },

    # ---------------- 税 ----------------
    "VAT_ACCRUAL": {
        "params": _base(period=TEXT, levy_rate=RATE, exempt=BOOL),
        "legs": [("1122", "D", "amount*levy_rate"), ("2221", "C", None, True)],
        "bal": 1,
        "accounts": ["5001"],
    },
    "VAT_PAYMENT": {
        "params": _base(period=TEXT),
        "legs": [("2221", "D", "amount"), ("1002", "C", "amount")],
    },
    "SURCHARGE": {
        "params": _base(period=TEXT, surcharge_rate=RATE),
        "legs": [("5403", "D", "amount*surcharge_rate"), ("2221", "C", None, True)],
        "bal": 1,
    },
    "STAMP_DUTY": {
        "params": _base(tax_item=TEXT, stamp_rate=RATE),
        "legs": [("5403", "D", "amount*stamp_rate"), ("2221", "C", None, True)],
        "bal": 1,
    },
    "CIT_PROVISION": {
        "params": _base(period=TEXT, profit=MONEY, cit_rate=RATE),
        "legs": [("5801", "D", "profit*cit_rate"), ("2221", "C", None, True)],
        "bal": 1,
    },
    "CIT_ANNUAL": {
        "params": _base(period=TEXT, declared=MONEY, prepaid=MONEY),
        "legs": [("5801", "D", "declared-prepaid"), ("2221", "C", None, True)],
        "bal": 1,
        "accounts": ["3103"],
    },
    "IIT_BUSINESS": {
        "params": _base(period=TEXT),
        "legs": [("5801", "D", "amount"), ("2221", "C", None, True)],
        "bal": 1,
    },
    "OTHER_TAX": {
        "params": _base(period=TEXT, tax_item=TEXT),
        "legs": [("5403", "D", "amount"), ("2221", "C", "amount")],
        "accounts": ["5602"],
    },

    # ---------------- 权益 / 筹资 ----------------
    "CAPITAL_CONTRIBUTION": {
        "params": _base(shareholder=TEXT, method=TEXT, premium=MONEY),
        "legs": [("1002", "D", "amount+premium"), ("3001", "C", "amount"),
                 ("3002", "C", "premium", True)],
        "bal": 2,
        "accounts": ["1601", "1403"],
    },
    "CAPITAL_REDUCTION": {
        "params": _base(shareholder=TEXT),
        "legs": [("3001", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["3002"],
    },
    "SHAREHOLDER_LOAN": {
        "params": _base(shareholder=TEXT),
        "legs": [("1002", "D", "amount"), ("2241", "C", "amount")],
        "accounts": ["2241"],
    },
    "LOAN_DRAWDOWN": {
        "params": _base(bank=TEXT, term=TEXT, loan_rate=RATE),
        "legs": [("1002", "D", "amount"), ("2501", "C", "amount")],
        "accounts": ["2001"],
    },
    "LOAN_REPAYMENT": {
        "params": _base(contract_no=TEXT),
        "legs": [("2501", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["2001", "2701"],
    },
    "LOAN_INTEREST": {
        "params": _base(period=TEXT),
        "legs": [("5603", "D", "amount"), ("2231", "C", "amount")],
        "accounts": ["1002", "2501"],
    },
    "OTHER_RECEIVABLE_PAYABLE": {
        "params": _base(counterparty=TEXT),
        "legs": [("1221", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["2241"],
    },
    "PROFIT_APPROPRIATION": {
        "params": _base(period=TEXT, ratio=RATE),
        "legs": [("3104", "D", "amount"), ("3101", "C", "amount")],
        "accounts": ["2232", "3103"],
    },

    # ---------------- 损益 ----------------
    "OTHER_INCOME": {
        "params": _base(),
        "legs": [("1002", "D", "amount"), ("5301", "C", "amount")],
        "accounts": ["1221"],
    },
    "OTHER_EXPENSE": {
        "params": _base(),
        "legs": [("5711", "D", "amount"), ("1002", "C", "amount")],
        "accounts": ["2241", "1221"],
    },
    "GOVERNMENT_GRANT": {
        "params": _base(project=TEXT, doc_no=TEXT, deferred=BOOL),
        "legs": [("1002", "D", "amount"), ("2401", "C", "amount")],
        "accounts": ["5301"],
    },
    "BAD_DEBT": {
        "params": _base(counterparty=TEXT, basis=TEXT),
        "legs": [("5711", "D", "amount"), ("1122", "C", "amount")],
        "accounts": ["1221"],
    },

    # ---------------- 期间 ----------------
    "PERIOD_CLOSE": {
        "params": {"period": TEXT},
        "dynamic": "period_close",
        "accounts": PL_CREDIT + PL_DEBIT + ["3103"],
    },
    "YEAR_CLOSE": {
        "params": {"period": TEXT},
        "dynamic": "year_close",
        "accounts": ["3103", "3104", "3101"],
    },

    # ---------------- 兜底 ----------------
    "ADJUSTMENT": {
        "params": {"lines": "lines"},
        "dynamic": "lines",
        "accounts": ALL_ACCOUNTS,
    },
    "REVERSAL": {
        "params": {"original_voucher": TEXT, "ratio": RATE},
        "dynamic": "reversal",
        "accounts": ALL_ACCOUNTS,
    },
    "CUSTOM": {
        "params": {"template_id": TEXT, "values": "json"},
        "dynamic": "custom",
        "accounts": ALL_ACCOUNTS,
    },
}
