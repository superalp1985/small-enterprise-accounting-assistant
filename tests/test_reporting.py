"""test_reporting.py — 报表取数追溯层（M3.2）。

断言三件事：
1. **完整性**：每一条已过账分录都能从报表追溯行里找到，且金额合计等于科目余额；
2. **闭环**：追溯行 → 事件 → 凭证 → 分摊 → 单据 → 原件，链路不断；
3. **一分钱**：任取一条分录，都能说出它属于哪个事件、哪张凭证、方向与金额。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from events import EventEngine                      # noqa: E402
from ledger import Ledger                           # noqa: E402
from migrate_v1_v2 import migrate                   # noqa: E402
from reporting import (                             # noqa: E402
    EVENT_HEADERS, TRACE_HEADERS, ReportTracer,
    export_trace_workbook, main as reporting_main,
)

SAMPLES = {
    "OPENING_BALANCE": {"lines": [
        {"sub": "1002", "side": "D", "amount": "200000.00"},
        {"sub": "3001", "side": "C", "amount": "200000.00"}]},
    "SALE_INVOICED": {"date": "2026-03-05", "note": "销售", "buyer": "甲",
                      "invoice_no": "S-1", "amount": "10300.00", "tax_rate": "0.03"},
    "BANK_RECEIPT": {"date": "2026-03-06", "note": "收款", "counterparty": "甲",
                     "amount": "10300.00"},
    "PAYROLL_ACCRUAL": {"date": "2026-03-25", "note": "工资", "period": "2026-03",
                        "amount": "6000.00", "employer_social": "1000.00",
                        "employee_social": "500.00"},
    "FA_PURCHASE": {"date": "2026-03-10", "note": "买电脑", "amount": "12000.00",
                    "tax_rate": "0", "asset_name": "办公电脑", "years": "3"},
    "FA_DEPRECIATION": {"date": "2026-03-31", "note": "折旧",
                        "amount": "316.67", "asset_name": "办公电脑"},
    "PERIOD_CLOSE": {"period": "2026-03"},
}


class TracerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="trace-"))
        self.led = Ledger(self.root / "t.db", device="trace")
        self.eng = EventEngine(self.led)
        self.ids = {}
        for code, params in SAMPLES.items():
            when = params.get("date") or ("2026-03-31" if code == "PERIOD_CLOSE"
                                          else "2026-01-01")
            self.ids[code] = self.eng.post(code, params, occurred_at=when)
        self.tracer = ReportTracer(self.led)

    def tearDown(self):
        self.led.close()

    # ---------- 完整性 ----------
    def test_trace_rows_cover_every_posting(self):
        rows = self.tracer.trace_rows()
        posted = self.led.db.execute(
            """SELECT COUNT(*) c FROM postings p JOIN vouchers v
                 ON v.voucher_no=p.voucher_no WHERE v.status='POSTED'"""
        ).fetchone()["c"]
        self.assertEqual(len(rows), posted)
        self.assertEqual(len({r.posting_id for r in rows}), posted)

    def test_period_filter(self):
        march = [r for r in self.tracer.trace_rows("2026-03")]
        all_rows = self.tracer.trace_rows()
        self.assertTrue(march)
        self.assertLess(len(march), len(all_rows))
        self.assertTrue(all(r.period == "2026-03" for r in march))

    def test_trace_rows_sum_to_balances(self):
        for code in self.tracer.active_accounts("2026-03"):
            trace = self.tracer.account_trace(code, "2026-03")
            bal = self.led.balance(code, "2026-03")
            self.assertEqual(trace["debit_minor"],
                             sum(m["amount_minor"] for m in trace["movements"]
                                 if m["side"] == "D"))
            if bal:
                self.assertEqual(trace["opening_minor"], bal["opening_minor"])
                self.assertEqual(trace["closing_minor"], bal["closing_minor"])
                self.assertEqual(trace["debit_minor"], bal["debit_minor"])
                self.assertEqual(trace["credit_minor"], bal["credit_minor"])

    def test_active_accounts_includes_period_accounts(self):
        codes = self.tracer.active_accounts("2026-03")
        self.assertIn("1002", codes)
        self.assertIn("5001", codes)
        self.assertIn("2211", codes)
        self.assertEqual(codes, sorted(codes))
        self.assertIn("1601", self.tracer.active_accounts())

    def test_account_trace_event_ids(self):
        trace = self.tracer.account_trace("1002", "2026-03")
        self.assertTrue(trace["event_ids"])
        for eid in trace["event_ids"]:
            row = self.led.db.execute("SELECT type FROM events WHERE event_id=?",
                                      (eid,)).fetchone()
            self.assertIsNotNone(row)
            self.assertIn(row["type"], SAMPLES)

    # ---------- 闭环 ----------
    def test_trace_event_chain(self):
        info = self.tracer.trace_event(self.ids["SALE_INVOICED"])
        self.assertEqual(info["event"]["type"], "SALE_INVOICED")
        self.assertTrue(info["voucher_nos"])
        self.assertEqual(info["debit_minor"], info["credit_minor"])
        self.assertGreater(info["debit_minor"], 0)
        self.assertTrue(info["postings"])
        for p in info["postings"]:
            self.assertIn(p["voucher_no"], info["voucher_nos"])

    def test_trace_event_missing_raises(self):
        with self.assertRaises(KeyError):
            self.tracer.trace_event("nope")

    def test_one_cent_trace(self):
        row = self.tracer.trace_rows("2026-03")[0]
        info = self.tracer.one_cent_trace(row.voucher_no, row.line_no)
        self.assertEqual(info["posting"]["posting_id"], row.posting_id)
        self.assertEqual(len(info["chain"]), 4)
        self.assertIn(row.event_id, info["chain"][3])
        self.assertIn(row.event_type, info["chain"][3])

    def test_one_cent_trace_missing_raises(self):
        with self.assertRaises(KeyError):
            self.tracer.one_cent_trace("V-NOPE", 1)

    def test_every_trace_row_reaches_an_event(self):
        for r in self.tracer.trace_rows():
            info = self.tracer.trace_event(r.event_id)
            self.assertEqual(info["event"]["event_id"], r.event_id)
            self.assertIn(r.voucher_no, info["voucher_nos"])
            self.assertIn(r.posting_id, [p["posting_id"] for p in info["postings"]])

    def test_allocations_and_links_visible(self):
        # 平台结算类事件才有分摊；这里用带分摊的事件验证 API 不报错
        info = self.tracer.trace_event(self.ids["PAYROLL_ACCRUAL"])
        self.assertIsInstance(info["allocations"], list)
        self.assertIsInstance(info["links"], list)

    # ---------- 导出 ----------
    def test_export_trace_workbook(self):
        from openpyxl import load_workbook
        path = export_trace_workbook(self.led, self.root / "trace.xlsx", "2026-03")
        wb = load_workbook(path)
        self.assertEqual(wb.sheetnames, ["取数追溯", "事件索引"])
        ws = wb["取数追溯"]
        self.assertEqual([c.value for c in ws[2]][:len(TRACE_HEADERS)], TRACE_HEADERS)
        data_rows = ws.max_row - 2
        self.assertEqual(data_rows, len(self.tracer.trace_rows("2026-03")))
        ws2 = wb["事件索引"]
        self.assertEqual([c.value for c in ws2[2]][:len(EVENT_HEADERS)], EVENT_HEADERS)
        self.assertGreater(ws2.max_row - 2, 0)

    def test_export_empty_ledger(self):
        from openpyxl import load_workbook
        led = Ledger(self.root / "empty.db", device="empty")
        try:
            path = export_trace_workbook(led, self.root / "empty.xlsx")
            wb = load_workbook(path)
            self.assertEqual(wb.sheetnames, ["取数追溯", "事件索引"])
            self.assertEqual(wb["取数追溯"].max_row, 2)   # 标题 + 表头
        finally:
            led.close()

    def test_cli(self):
        out = self.root / "cli.xlsx"
        code = reporting_main([str(self.root / "t.db"), str(out), "2026-03"])
        self.assertEqual(code, 0)
        self.assertTrue(out.exists())

    def test_cli_all_periods(self):
        out = self.root / "cli-all.xlsx"
        self.assertEqual(reporting_main([str(self.root / "t.db"), str(out)]), 0)
        self.assertTrue(out.exists())


class FullCycleTraceTests(unittest.TestCase):
    """真实全周期账套：312 条分录全部可追溯，金额与余额自洽。"""

    @classmethod
    def setUpClass(cls):
        from lifecycle_acceptance import run_full_cycle_acceptance
        cls.root = Path(tempfile.mkdtemp(prefix="trace-fc-"))
        run_full_cycle_acceptance(cls.root, version="trace")
        v1_dir = next(p for p in sorted(cls.root.rglob("small_enterprise")) if p.is_dir())
        cls.stats = migrate(v1_dir, cls.root / "v2.db", device="trace-fc")
        cls.led = Ledger(cls.root / "v2.db", device="trace-fc")
        cls.tracer = ReportTracer(cls.led)

    @classmethod
    def tearDownClass(cls):
        cls.led.close()

    def test_all_postings_traced(self):
        rows = self.tracer.trace_rows()
        posted = self.led.db.execute(
            """SELECT COUNT(*) c FROM postings p JOIN vouchers v
                 ON v.voucher_no=p.voucher_no WHERE v.status='POSTED'"""
        ).fetchone()["c"]
        self.assertEqual(len(rows), posted)
        self.assertGreaterEqual(len(rows), 300)
        self.assertEqual(len({r.posting_id for r in rows}), len(rows))

    def test_amounts_match_balances(self):
        checked = 0
        for code in self.tracer.active_accounts("2026-12"):
            trace = self.tracer.account_trace(code, "2026-12")
            bal = self.led.balance(code, "2026-12")
            if not bal:
                continue
            self.assertEqual(trace["debit_minor"], bal["debit_minor"], code)
            self.assertEqual(trace["credit_minor"], bal["credit_minor"], code)
            self.assertEqual(trace["closing_minor"], bal["closing_minor"], code)
            checked += 1
        self.assertGreater(checked, 10)

    def test_event_index_covers_events(self):
        from openpyxl import load_workbook
        path = export_trace_workbook(self.led, self.root / "fc.xlsx", "2026-12")
        wb = load_workbook(path)
        ws = wb["事件索引"]
        listed = {row[0].value for row in ws.iter_rows(min_row=3) if row[0].value}
        events = {r["event_id"] for r in self.led.db.execute(
            "SELECT DISTINCT event_id FROM postings p JOIN vouchers v "
            "ON v.voucher_no=p.voucher_no WHERE v.period='2026-12'").fetchall()}
        self.assertTrue(events <= listed)

    def test_memo_and_labels_present(self):
        rows = self.tracer.trace_rows("2026-06")
        self.assertTrue(rows)
        self.assertTrue(all(r.event_type for r in rows))
        self.assertTrue(all(r.occurred_at for r in rows))
        labelled = [r for r in self.tracer.trace_rows() if r.subject_label]
        self.assertTrue(labelled)


if __name__ == "__main__":
    unittest.main()
