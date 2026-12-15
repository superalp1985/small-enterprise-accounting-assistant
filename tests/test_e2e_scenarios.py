"""M2 端到端场景：30 条多事件业务流 + 100 凭证追溯抽检。

对应 `docs/v2/00-实施计划.md` M2 验收条款：
「≥ 25 个端到端场景（部分收付、跨期、红冲、手续费净额、分摊余数、双匹配、重复票）；
 一分钱级断言；随机抽 100 条凭证 100% 可追溯到原件」。
"""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from events import EventEngine, TemplateError
from ledger import Ledger
from money import allocate

REPO = Path(__file__).resolve().parents[1]


class ScenarioCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.led = Ledger(Path(self.tmp.name) / "e2e.db", device="t-e2e")
        self.addCleanup(self.led.close)
        self.eng = EventEngine(self.led)
        self.seq = 0

    # ---------------------------------------------------------------- 工具
    def post(self, code: str, params: dict, *, day: str, **kw) -> str:
        self.seq += 1
        return self.eng.post(code, params, occurred_at=day, **kw)

    def legs(self, event_id: str) -> list:
        return self.eng.trace_legs(event_id)

    def amounts(self, event_id: str) -> dict:
        """{(科目, 方向): 金额分} —— 同科目同方向多腿会累加。"""
        out: dict = {}
        for t in self.legs(event_id):
            key = (t["account_code"], t["side"])
            out[key] = out.get(key, 0) + t["amount_minor"]
        return out

    def balance(self, code: str, period: str) -> int:
        self.led.rebuild_balances()
        row = self.led.db.execute(
            "SELECT closing_minor FROM balances WHERE account_code=? AND period=?",
            (code, period)).fetchone()
        return row["closing_minor"] if row else 0

    def totals(self, event_id: str) -> tuple:
        r = self.eng.trace_legs(event_id)
        d = sum(t["amount_minor"] for t in r if t["side"] == "D")
        c = sum(t["amount_minor"] for t in r if t["side"] == "C")
        return d, c

    def assertBalanced(self, event_id: str) -> None:
        d, c = self.totals(event_id)
        self.assertEqual(d, c, event_id)
        self.assertGreater(d, 0)

    def assertClean(self) -> None:
        self.led.rebuild_balances()
        self.assertEqual(self.led.invariants(), [])


# ---------------------------------------------------------------- 场景
class ScenarioTests(ScenarioCase):

    # 1 部分收付：应收 3,000 分两次收清
    def test_partial_receipts(self):
        self.post("SALE_INVOICED", {"date": "2026-01-05", "note": "x", "buyer": "甲",
                                    "invoice_no": "I-1", "amount": "3000.00",
                                    "tax_rate": "0"}, day="2026-01-05")
        self.post("SALE_RECEIPT", {"date": "2026-01-20", "note": "部分",
                                   "writeoff_no": "W-1", "amount": "1000.00"},
                  day="2026-01-20")
        self.post("SALE_RECEIPT", {"date": "2026-02-20", "note": "收尾",
                                   "writeoff_no": "W-2", "amount": "2000.00"},
                  day="2026-02-20")
        self.assertEqual(self.balance("1122", "2026-02"), 0)
        self.assertClean()

    # 2 跨期：1 月开票、2 月收款
    def test_cross_period(self):
        self.post("SALE_INVOICED", {"date": "2026-01-31", "note": "x", "buyer": "甲",
                                    "invoice_no": "I-2", "amount": "1000.00",
                                    "tax_rate": "0.03"}, day="2026-01-31")
        self.post("SALE_RECEIPT", {"date": "2026-02-10", "note": "x",
                                   "writeoff_no": "W-3", "amount": "1030.00"},
                  day="2026-02-10")
        self.assertEqual(self.balance("1122", "2026-01"), 103000)
        self.assertEqual(self.balance("1122", "2026-02"), 0)
        self.assertClean()

    # 3 红冲：销售退回
    def test_sales_return(self):
        a = self.post("SALE_INVOICED", {"date": "2026-03-01", "note": "x", "buyer": "甲",
                                        "invoice_no": "I-3", "amount": "1000.00",
                                        "tax_rate": "0.03"}, day="2026-03-01")
        b = self.post("SALE_RETURN", {"date": "2026-03-05", "note": "退",
                                      "original_doc": "I-3", "amount": "400.00",
                                      "tax_rate": "0.03"}, day="2026-03-05")
        self.assertBalanced(a)
        self.assertBalanced(b)
        rev = self.amounts(b)[("5001", "D")]
        self.assertEqual(rev, 40000)
        self.assertClean()

    # 4 手续费净额：平台结算
    def test_platform_net_settlement(self):
        eid = self.post("PLATFORM_SETTLEMENT", {
            "date": "2026-04-10", "note": "结算", "platform": "抖店",
            "gross": "10000.00", "commission": "500.00", "fee": "60.00",
            "deposit": "200.00", "refund": "100.00", "tax": "800.00"}, day="2026-04-10")
        amt = self.amounts(eid)
        self.assertEqual(amt[("1012", "D")], 914000)
        self.assertEqual(amt[("5601", "D")], 56000)
        self.assertEqual(amt[("5001", "C")], 920000)
        self.assertBalanced(eid)
        self.assertClean()

    # 5 分摊余数：100 分按 1/3 三份
    def test_allocation_remainder(self):
        values, events = allocate(100, ["1/3", "1/3", "1/3"])
        self.assertEqual(sum(values), 100)
        self.assertEqual(sorted(values), [33, 33, 34])
        self.assertEqual(len(events), 3)

    # 6 双匹配：采购发票 + 付款核销
    def test_invoice_payment_match(self):
        a = self.post("PURCHASE_INVOICED", {"date": "2026-05-02", "note": "x",
                                            "vendor": "乙", "invoice_no": "P-1",
                                            "amount": "2000.00", "tax_rate": "0.13"},
                      day="2026-05-02")
        b = self.post("PURCHASE_PAYMENT", {"date": "2026-05-20", "note": "x",
                                           "writeoff_no": "W-5", "amount": "2260.00"},
                      day="2026-05-20")
        self.assertEqual(self.amounts(a)[("2202", "C")], 226000)
        self.assertEqual(self.amounts(b)[("2202", "D")], 226000)
        self.assertEqual(self.balance("2202", "2026-05"), 0)
        self.assertClean()

    # 7 重复票：同 event_id 同载荷幂等
    def test_duplicate_invoice_idempotent(self):
        params = {"date": "2026-06-01", "note": "x", "buyer": "甲",
                  "invoice_no": "I-DUP", "amount": "100.00", "tax_rate": "0"}
        r1 = self.eng.render("SALE_INVOICED", params, occurred_at="2026-06-01")
        eid, created = self.led.append_event_idempotent(
            "01M000000000000000000DUP0", "SALE_INVOICED", "2026-06-01", r1.payload)
        self.assertTrue(created)
        _eid2, created2 = self.led.append_event_idempotent(
            "01M000000000000000000DUP0", "SALE_INVOICED", "2026-06-01", r1.payload)
        self.assertFalse(created2)
        with self.assertRaises(Exception):
            self.led.append_event_idempotent(
                "01M000000000000000000DUP0", "SALE_INVOICED", "2026-06-01",
                {**r1.payload, "alloc_total_minor": 1})

    # 8 预收 → 确认收入
    def test_advance_to_revenue(self):
        self.post("ADVANCE_RECEIPT", {"date": "2026-07-01", "note": "定金",
                                      "contract_no": "C-1", "amount": "1000.00"},
                  day="2026-07-01")
        eid = self.post("ADVANCE_RECOGNIZE", {"date": "2026-07-20", "note": "确认",
                                              "contract_no": "C-1", "amount": "1000.00",
                                              "tax_rate": "0.03"}, day="2026-07-20")
        amt = self.amounts(eid)
        self.assertEqual(amt[("5001", "C")] + amt[("2221", "C")], 100000)
        self.assertBalanced(eid)
        self.assertClean()

    # 9 预付 → 核销
    def test_prepay_then_offset(self):
        self.post("PREPAYMENT", {"date": "2026-08-01", "note": "x",
                                 "contract_no": "C-2", "amount": "500.00"},
                  day="2026-08-01")
        eid = self.post("PREPAYMENT_OFFSET", {"date": "2026-08-15", "note": "x",
                                              "contract_no": "C-2", "amount": "500.00"},
                        day="2026-08-15")
        self.assertEqual(self.amounts(eid)[("1123", "C")], 50000)
        self.assertClean()

    # 10 暂估入库 → 发票到达 → 冲暂估
    def test_estimate_then_invoice(self):
        self.post("PURCHASE_ESTIMATE", {"date": "2026-09-25", "note": "暂估",
                                        "vendor": "乙", "amount": "800.00"},
                  day="2026-09-25")
        inv = self.post("PURCHASE_INVOICED", {"date": "2026-09-28", "note": "发票",
                                              "vendor": "乙", "invoice_no": "P-9",
                                              "amount": "800.00", "tax_rate": "0"},
                        day="2026-09-28")
        rev = self.post("REVERSAL", {"original_voucher": self.eng.voucher_of(
            self._last_estimate()), "ratio": "1"}, day="2026-09-29")
        self.assertBalanced(inv)
        self.assertBalanced(rev)
        self.assertClean()

    def _last_estimate(self) -> str:
        row = self.led.db.execute(
            "SELECT event_id FROM events ORDER BY seq DESC LIMIT 2").fetchall()
        return row[-1]["event_id"]

    # 11 工资全流程
    def test_payroll_flow(self):
        self.post("PAYROLL_ACCRUAL", {"date": "2026-10-25", "note": "计提",
                                      "period": "2026-10", "amount": "8000.00",
                                      "employer_social": "900.00",
                                      "employee_social": "400.00"}, day="2026-10-25")
        pay = self.post("PAYROLL_PAYMENT", {"date": "2026-10-31", "note": "发放",
                                            "period": "2026-10", "amount": "7000.00",
                                            "withheld_iit": "200.00",
                                            "withheld_social": "400.00"},
                        day="2026-10-31")
        self.assertEqual(self.amounts(pay)[("1002", "C")], 700000)
        self.assertEqual(self.amounts(pay)[("2221", "C")], 20000)
        self.post("SOCIAL_INSURANCE", {"date": "2026-11-10", "note": "社保",
                                       "period": "2026-10", "amount": "0.00",
                                       "employer_part": "900.00",
                                       "employee_part": "400.00"}, day="2026-11-10")
        self.assertClean()

    # 12 折旧 → 处置（损失）
    def test_depreciation_then_disposal_loss(self):
        self.post("FA_PURCHASE", {"date": "2026-01-10", "note": "设备",
                                  "asset_name": "设备A", "amount": "12000.00",
                                  "tax_rate": "0", "years": "5"}, day="2026-01-10")
        for m in range(1, 13):
            self.post("FA_DEPRECIATION", {"date": f"2026-{m:02d}-28", "note": "折旧",
                                          "asset_name": "设备A", "amount": "200.00"},
                      day=f"2026-{m:02d}-28")
        eid = self.post("FA_DISPOSAL", {"date": "2026-12-31", "note": "处置",
                                        "asset_name": "设备A", "amount": "12000.00",
                                        "depreciation": "2400.00", "proceeds": "4000.00"},
                        day="2026-12-31")
        amt = self.amounts(eid)
        self.assertEqual(amt[("5711", "D")], 560000)      # 12000-2400-4000 = 5600 损失
        self.assertEqual(amt[("1601", "C")], 1200000)
        self.assertClean()

    # 13 折旧 → 报废（残料入库）
    def test_scrap_with_salvage(self):
        eid = self.post("FA_SCRAP", {"date": "2026-06-30", "note": "报废",
                                     "asset_name": "旧设备", "amount": "5000.00",
                                     "depreciation": "4000.00", "salvage": "200.00",
                                     "reason": "毁损"}, day="2026-06-30")
        amt = self.amounts(eid)
        self.assertEqual(amt[("1602", "D")], 400000)
        self.assertEqual(amt[("1001", "D")], 20000)
        self.assertEqual(amt[("5711", "D")], 80000)        # 5000-4000-200
        self.assertEqual(amt[("1601", "C")], 500000)
        self.assertClean()

    # 14 在建工程 → 转固
    def test_cip_to_fixed_asset(self):
        self.post("CIP_START", {"date": "2026-02-01", "note": "工程款",
                                "project": "厂房", "amount": "50000.00"}, day="2026-02-01")
        eid = self.post("CIP_COMPLETE", {"date": "2026-08-01", "note": "转固",
                                         "project": "厂房", "amount": "50000.00"},
                        day="2026-08-01")
        self.assertEqual(self.amounts(eid)[("1601", "D")], 5000000)
        self.assertClean()

    # 15 无形购置 → 摊销
    def test_intangible_flow(self):
        self.post("IA_PURCHASE", {"date": "2026-01-15", "note": "软件",
                                  "asset_name": "ERP", "amount": "12000.00",
                                  "years": "10"}, day="2026-01-15")
        self.post("IA_AMORTIZATION", {"date": "2026-01-31", "note": "摊销",
                                      "amount": "100.00"}, day="2026-01-31")
        self.assertEqual(self.balance("1702", "2026-01"), -10000)   # 贷方科目余额为负
        self.assertClean()

    # 16 借款 → 利息 → 还款
    def test_loan_flow(self):
        self.post("LOAN_DRAWDOWN", {"date": "2026-01-05", "note": "借款",
                                    "bank": "某行", "term": "3年", "loan_rate": "0.04",
                                    "amount": "100000.00"}, day="2026-01-05")
        self.post("LOAN_INTEREST", {"date": "2026-01-31", "note": "利息",
                                    "period": "2026-01", "amount": "300.00"},
                  day="2026-01-31")
        eid = self.post("LOAN_REPAYMENT", {"date": "2026-12-31", "note": "还本",
                                           "contract_no": "L-1", "amount": "100000.00"},
                        day="2026-12-31")
        self.assertEqual(self.amounts(eid)[("2501", "D")], 10000000)
        self.assertClean()

    # 17 股东投入（含溢价）→ 减资
    def test_capital_flow(self):
        self.post("CAPITAL_CONTRIBUTION", {"date": "2026-01-02", "note": "实缴",
                                           "shareholder": "王", "method": "货币",
                                           "amount": "100000.00", "premium": "20000.00"},
                  day="2026-01-02")
        eid = self.post("CAPITAL_REDUCTION", {"date": "2026-06-02", "note": "减资",
                                              "shareholder": "王", "amount": "20000.00"},
                        day="2026-06-02")
        self.assertEqual(self.amounts(eid)[("1002", "C")], 2000000)
        self.assertClean()

    # 18 利润分配 → 盈余公积
    def test_profit_appropriation(self):
        eid = self.post("PROFIT_APPROPRIATION", {"date": "2026-12-31", "note": "提取",
                                                 "period": "2026", "ratio": "0.1",
                                                 "amount": "10000.00"},
                        day="2026-12-31")
        self.assertEqual(self.amounts(eid)[("3101", "C")], 1000000)
        self.assertClean()

    # 19 增值税计提 → 缴纳 → 附加税
    def test_vat_flow(self):
        self.post("VAT_ACCRUAL", {"date": "2026-03-31", "note": "计提", "period": "2026-03",
                                  "levy_rate": "0.03", "exempt": False,
                                  "amount": "30000.00"}, day="2026-03-31")
        self.post("VAT_PAYMENT", {"date": "2026-04-15", "note": "缴纳",
                                  "period": "2026-03", "amount": "900.00"},
                  day="2026-04-15")
        sur = self.post("SURCHARGE", {"date": "2026-04-15", "note": "附加",
                                      "period": "2026-03", "surcharge_rate": "0.12",
                                      "amount": "900.00"}, day="2026-04-15")
        self.assertEqual(self.amounts(sur)[("5403", "D")], 10800)
        self.assertEqual(self.amounts(sur)[("2221", "C")], 10800)
        self.assertClean()

    # 20 所得税预缴 → 汇算补税
    def test_cit_flow(self):
        self.post("CIT_PROVISION", {"date": "2026-03-31", "note": "预缴",
                                    "period": "Q1", "amount": "0.00",
                                    "profit": "100000.00", "cit_rate": "0.05"},
                  day="2026-03-31")
        eid = self.post("CIT_ANNUAL", {"date": "2026-05-31", "note": "汇算",
                                       "period": "2026", "amount": "0.00",
                                       "declared": "15000.00",
                                       "prepaid": "5000.00"}, day="2026-05-31")
        self.assertEqual(self.amounts(eid)[("5801", "D")], 1000000)
        self.assertClean()

    # 21 印花税
    def test_stamp_duty(self):
        eid = self.post("STAMP_DUTY", {"date": "2026-02-10", "note": "合同",
                                       "tax_item": "购销合同", "stamp_rate": "0.0003",
                                       "amount": "2000000.00"}, day="2026-02-10")
        self.assertEqual(self.amounts(eid)[("5403", "D")], 60000)
        self.assertClean()

    # 22 期末结转 → 年度结转
    def test_period_and_year_close(self):
        self.post("SALE_INVOICED", {"date": "2026-06-05", "note": "x", "buyer": "甲",
                                    "invoice_no": "I-C", "amount": "9000.00",
                                    "tax_rate": "0.03"}, day="2026-06-05")
        self.post("BANK_FEE", {"date": "2026-06-06", "note": "手续费",
                               "amount": "50.00"}, day="2026-06-06")
        self.led.rebuild_balances()
        pc = self.post("PERIOD_CLOSE", {"period": "2026-06"}, day="2026-06-30")
        amt = self.amounts(pc)
        self.assertIn(("3103", "C"), amt)
        self.assertIn(("3103", "D"), amt)
        self.led.rebuild_balances()
        yc = self.post("YEAR_CLOSE", {"period": "2026-12"}, day="2026-12-31")
        yamt = self.amounts(yc)
        self.assertTrue(("3104", "C") in yamt or ("3104", "D") in yamt)
        self.assertClean()

    # 23 期间控制：结账后跨期事件仍入账（期间未锁）
    def test_post_close_period_event(self):
        self.post("BANK_FEE", {"date": "2026-04-03", "note": "x", "amount": "10.00"},
                  day="2026-04-03")
        self.post("PERIOD_CLOSE", {"period": "2026-04"}, day="2026-04-30")
        late = self.post("BANK_FEE", {"date": "2026-05-03", "note": "次期",
                                      "amount": "20.00"}, day="2026-05-03")
        self.assertTrue(self.eng.voucher_of(late).startswith("V-2026-05"),
                        self.eng.voucher_of(late))
        self.assertClean()

    # 24 整单冲销 → 重录
    def test_full_reversal_then_repost(self):
        eid = self.post("BANK_RECEIPT", {"date": "2026-07-05", "note": "收款",
                                         "counterparty": "甲", "amount": "500.00"},
                        day="2026-07-05")
        rev = self.post("REVERSAL", {"original_voucher": self.eng.voucher_of(eid),
                                     "ratio": "1"}, day="2026-07-06")
        again = self.post("BANK_RECEIPT", {"date": "2026-07-05", "note": "收款重录",
                                           "counterparty": "甲", "amount": "500.00"},
                          day="2026-07-05")
        self.assertEqual(self.amounts(again)[("1002", "D")], 50000)
        self.assertEqual(self.amounts(rev)[("1002", "C")], 50000)
        self.assertClean()

    # 25 部分冲销（半额）
    def test_partial_reversal(self):
        eid = self.post("PURCHASE_PAYMENT", {"date": "2026-08-05", "note": "付款",
                                             "writeoff_no": "W-8", "amount": "1000.00"},
                        day="2026-08-05")
        rev = self.post("REVERSAL", {"original_voucher": self.eng.voucher_of(eid),
                                     "ratio": "1/2"}, day="2026-08-06")
        self.assertEqual(self.amounts(rev)[("1002", "D")], 50000)   # 反向：付款冲回
        self.assertClean()

    # 26 自定义事件全流程
    def test_custom_event_flow(self):
        self.eng.register_custom({
            "code": "CUSTOM_TRADEIN", "name": "以旧换新差价", "version": 1,
            "params": {"date": "date", "amount": "money", "note": "text"},
            "legs": [{"sub": "1405", "side": "D", "expr": "amount"},
                     {"sub": "5601", "side": "C", "expr": "amount"}]})
        eid = self.post("CUSTOM_TRADEIN", {"date": "2026-09-09", "note": "换新",
                                           "amount": "300.00"}, day="2026-09-09")
        self.assertEqual(self.led.event(eid)["type"], "CUSTOM_TRADEIN")
        self.assertBalanced(eid)
        self.assertClean()

    # 27 调账（前期差错）
    def test_adjustment_prior_error(self):
        eid = self.post("ADJUSTMENT", {"lines": [
            {"sub": "5602", "side": "D", "amount": "1234.56"},
            {"sub": "2202", "side": "C", "amount": "1234.56"}]}, day="2026-10-09")
        self.assertEqual(self.amounts(eid)[("5602", "D")], 123456)
        self.assertClean()

    # 28 票据全流程：收票 → 背书 → 贴现
    def test_note_flow(self):
        self.post("NOTE_RECEIVED", {"date": "2026-02-01", "note": "收票",
                                    "note_no": "N-1", "due_date": "2026-08-01",
                                    "amount": "10000.00"}, day="2026-02-01")
        self.post("NOTE_ENDORSED", {"date": "2026-03-01", "note": "背书",
                                    "note_no": "N-1", "endorsee": "丙",
                                    "amount": "10000.00"}, day="2026-03-01")
        self.post("NOTE_RECEIVED", {"date": "2026-04-01", "note": "收票2",
                                    "note_no": "N-2", "due_date": "2026-10-01",
                                    "amount": "5000.00"}, day="2026-04-01")
        disc = self.post("NOTE_DISCOUNTED", {"date": "2026-05-01", "note": "贴现",
                                             "note_no": "N-2", "discount_interest": "50.00",
                                             "amount": "5000.00"}, day="2026-05-01")
        self.assertEqual(self.amounts(disc)[("5603", "D")], 5000)
        self.assertEqual(self.amounts(disc)[("1002", "D")], 495000)
        self.assertClean()

    # 29 存货盘点 → 损溢处理
    def test_inventory_count_flow(self):
        self.post("INVENTORY_IN", {"date": "2026-03-02", "note": "入库",
                                   "amount": "1000.00", "unit_price": "10.00",
                                   "qty": "100"}, day="2026-03-02")
        self.post("INVENTORY_COUNT", {"date": "2026-06-30", "note": "盘亏",
                                      "doc_no": "C-1", "qty": "5", "amount": "50.00"},
                  day="2026-06-30")
        self.post("ADJUSTMENT", {"lines": [
            {"sub": "1901", "side": "C", "amount": "50.00"},
            {"sub": "5711", "side": "D", "amount": "50.00"}]}, day="2026-06-30")
        self.assertEqual(self.balance("1901", "2026-06"), 0)   # 待处理损溢清零
        self.assertClean()

    # 30 生产 → 完工 → 销售结转成本
    def test_production_to_sale(self):
        self.post("PRODUCTION_ISSUE", {"date": "2026-04-05", "note": "领料",
                                       "doc_no": "M-1", "amount": "600.00"},
                  day="2026-04-05")
        self.post("PRODUCTION_COMPLETE", {"date": "2026-04-25", "note": "完工",
                                          "doc_no": "M-2", "qty": "100",
                                          "amount": "800.00"}, day="2026-04-25")
        out = self.post("INVENTORY_OUT", {"date": "2026-05-10", "note": "销售出库",
                                          "doc_no": "M-3", "qty": "100",
                                          "amount": "800.00"}, day="2026-05-10")
        self.assertEqual(self.amounts(out)[("5401", "D")], 80000)
        self.assertClean()


class TraceabilityTests(ScenarioCase):
    """随机抽 100 条凭证，100% 可追溯到原件（事件 + 分摊 + 分录）。"""

    def test_100_vouchers_traceable(self):
        rng = random.Random(20261215)
        codes = sorted(c for c in self.eng.builtin_codes()
                       if "legs" in self.eng.template(c))
        picked = [rng.choice(codes) for _ in range(100)]
        event_ids = []
        for i, code in enumerate(picked):
            params = _sample(self.eng.template(code), i)
            event_ids.append(self.eng.post(code, params,
                                           occurred_at=f"2026-{(i % 12) + 1:02d}-1{i % 9}"))
        for eid in event_ids:
            legs = self.legs(eid)
            self.assertTrue(legs, eid)
            ev = self.led.event(eid)
            self.assertEqual(ev["status"], "POSTED", eid)
            payload_legs = {tuple(sorted(l.items())) for l in
                            __import__("json").loads(ev["payload_json"])["legs"]}
            self.assertEqual(len(payload_legs), len(legs), eid)
            for t in legs:
                self.assertTrue(t["voucher_no"], eid)
                self.assertTrue(t["target_id"], eid)
                self.assertGreater(t["amount_minor"], 0, eid)
            d, c = self.totals(eid)
            self.assertEqual(d, c, eid)
        self.assertClean()


def _sample(spec: dict, seed: int) -> dict:
    defaults = {
        "amount": "1000.00", "gross": "10000.00", "commission": "500.00",
        "fee": "60.00", "deposit": "200.00", "refund": "100.00", "tax": "800.00",
        "tax_rate": "0.03", "levy_rate": "0.03", "surcharge_rate": "0.12",
        "stamp_rate": "0.0003", "cit_rate": "0.05", "ratio": "1/2",
        "profit": "100000.00", "declared": "12000.00", "prepaid": "9000.00",
        "depreciation": "2000.00", "salvage": "300.00", "proceeds": "3000.00",
        "employer_social": "300.00", "employee_social": "100.00",
        "employer_part": "300.00", "employee_part": "100.00",
        "withheld_iit": "50.00", "withheld_social": "100.00", "premium": "200.00",
        "discount_interest": "20.00", "process_fee": "80.00", "unit_price": "10.00",
        "interest": "50.00", "qty": "100", "heads": "3", "years": "5",
        "months": "12", "progress": "100", "lines": DEFAULT_LINES,
    }
    fallback = {"money": "100.00", "rate": "0.03", "qty": "1", "text": "T",
                "date": "2026-01-05", "account": "1002", "bool": True,
                "lines": DEFAULT_LINES, "json": {}}
    return {name: defaults.get(name, fallback[kind])
            for name, kind in (spec.get("params") or {}).items()}


DEFAULT_LINES = [{"sub": "5602", "side": "D", "amount": "100.00"},
                 {"sub": "1002", "side": "C", "amount": "100.00"}]


if __name__ == "__main__":
    unittest.main()
