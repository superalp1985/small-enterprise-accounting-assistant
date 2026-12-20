"""test_projection.py — v2 账本 → v1 数据目录投影（M3 报表取数桥）。

核心断言：**全周期账套 v1 → v2 → v1' → 30 表，与黄金快照 0 差异**。
这条等式成立，才说明报表层真的从 v2 账本出数，而不是各算各的。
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
if str(REPO / "tools") not in sys.path:
    sys.path.insert(0, str(REPO / "tools"))

import golden as G                                    # noqa: E402
from finance_store import FinanceDataStore            # noqa: E402
from finance_exporter import export_finance_workbook  # noqa: E402
from ledger import Ledger                             # noqa: E402
from migrate_v1_v2 import migrate                     # noqa: E402
from v2_projection import (                           # noqa: E402
    DEFAULT_SOURCE, SOURCE_BY_EVENT, V1_SOURCES,
    _opening_rows_from_events, _stable_id, build_store, load_catalog,
    main as projection_main, project_v1_docs,
)

GOLDEN = REPO / "docs/v2/golden/full-cycle-30表.json"


def _full_cycle_v1_dir() -> Path:
    from lifecycle_acceptance import run_full_cycle_acceptance
    root = Path(tempfile.mkdtemp(prefix="proj-test-"))
    run_full_cycle_acceptance(root, version="proj")
    return next(p for p in sorted(root.rglob("small_enterprise")) if p.is_dir())


class RoundTripTests(unittest.TestCase):
    """全周期账套跑一次往返，所有用例共享结果。"""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="proj-rt-"))
        cls.v1_dir = _full_cycle_v1_dir()
        cls.db = cls.root / "v2.db"
        cls.stats = migrate(cls.v1_dir, cls.db, device="rt-test")
        cls.led = Ledger(cls.db, device="rt-test")
        cls.proj_stats = project_v1_docs(cls.led, cls.root / "projected")
        cls.store = build_store(cls.led, cls.root / "projected")
        cls.wb = cls.root / "projected.xlsx"
        export_finance_workbook(cls.store, cls.wb, "2026-12")
        cls.snap_new = G.snapshot_workbook(cls.wb)
        cls.snap_gold = json.loads(GOLDEN.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.led.close()

    def test_zero_diff_against_golden(self):
        diffs, truncated = G.diff_snap(self.snap_gold, self.snap_new, limit=100000)
        self.assertFalse(truncated)
        self.assertEqual(diffs[:6], [], f"{len(diffs)} 处差异：" + "；".join(diffs[:6]))

    def test_sheet_set_identical(self):
        self.assertEqual(set(self.snap_gold), set(self.snap_new))
        self.assertGreaterEqual(len(self.snap_gold), 29)

    def test_migration_kept_everything(self):
        self.assertEqual(self.stats["violations"], [])
        self.assertEqual(self.stats["voucher_lines"], 310)
        self.assertEqual(self.stats["postings"], 312)      # 310 行情 + 期初 2 行
        self.assertGreaterEqual(self.stats["side_documents"], 60)

    def test_projection_counts(self):
        s = self.proj_stats
        self.assertEqual(s["voucher_lines"], 310)           # 期初 2 行不进序时账
        self.assertEqual(s["opening_lines_excluded"], 2)
        self.assertEqual(s["invoices"], 15)
        self.assertEqual(s["payroll"], 12)
        self.assertEqual(s["bank_txns"], 24)
        self.assertEqual(s["opening_balances"], 2)
        self.assertEqual(s["tax_periods"], 12)
        self.assertGreaterEqual(s["settings"], 5)

    def test_round_trip_is_deterministic(self):
        again = self.root / "projected-2"
        s2 = project_v1_docs(self.led, again)
        self.assertEqual(s2, self.proj_stats)
        for name in ("ledger.json", "invoices.json", "payroll.json",
                     "bank_transactions.json", "opening_balances.json",
                     "tax_periods.json", "settings.json"):
            a = (self.root / "projected" / name).read_text(encoding="utf-8")
            b = (again / name).read_text(encoding="utf-8")
            self.assertEqual(a, b, f"{name} 两次投影不一致")

    def test_workbook_opens_with_projected_store(self):
        self.assertIsInstance(self.store, FinanceDataStore)
        self.assertTrue(self.store.is_enterprise)
        self.assertTrue(self.store.is_small_enterprise_standard)
        self.assertEqual(len(self.store.list_vouchers()), 310)   # v1 口径：逐行
        self.assertEqual(len(self.store.list_invoices()), 15)


class ProjectionUnitTests(unittest.TestCase):
    """用 EventEngine 造小账套，逐项验证投影的保真规则。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="proj-unit-"))
        self.db = self.root / "u.db"
        self.led = Ledger(self.db, device="unit")
        from events import EventEngine
        self.eng = EventEngine(self.led)

    def tearDown(self):
        self.led.close()

    def _out(self, name="out"):
        d = self.root / name
        return d, project_v1_docs(self.led, d)

    def _lines(self):
        d, _ = self._out()
        return json.loads((d / "ledger.json").read_text(encoding="utf-8"))

    def test_opening_event_excluded_from_journal(self):
        self.eng.post("OPENING_BALANCE", {"lines": [
            {"sub": "1002", "side": "D", "amount": "20000.00"},
            {"sub": "3001", "side": "C", "amount": "20000.00"}]},
            occurred_at="2026-01-01")
        self.eng.post("BANK_RECEIPT", {"date": "2026-01-05", "note": "收款",
                                       "counterparty": "甲", "amount": "500.00"},
                      occurred_at="2026-01-05")
        lines = self._lines()
        # 期初凭证（1002 借 / 3001 贷 各 20000）不得出现在序时账里
        self.assertFalse([l for l in lines if l["amount"] == 20000.0])
        self.assertEqual({l["subject_code"] for l in lines}, {"1002", "1122"})
        self.assertTrue(all(l["amount"] == 500.0 for l in lines))
        _, stats = self._out()
        self.assertEqual(stats["opening_lines_excluded"], 2)
        opening = json.loads((self.root / "out" / "opening_balances.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(len(opening), 2)
        self.assertEqual({r["subject_code"] for r in opening}, {"1002", "3001"})

    def test_opening_derived_from_events_when_no_docs(self):
        self.eng.post("OPENING_BALANCE", {"lines": [
            {"sub": "1001", "side": "D", "amount": "1234.56"},
            {"sub": "4001", "side": "C", "amount": "1234.56"}]},
            occurred_at="2026-03-01")
        d, stats = self._out()
        opening = json.loads((d / "opening_balances.json").read_text(encoding="utf-8"))
        self.assertEqual(stats["opening_balances"], 2)
        by_code = {r["subject_code"]: r for r in opening}
        self.assertEqual(by_code["1001"]["debit_balance"], 1234.56)
        self.assertEqual(by_code["4001"]["credit_balance"], 1234.56)
        self.assertEqual(by_code["1001"]["period"], "2026-03")
        self.assertEqual(by_code["1001"]["subject"], "1001 库存现金")

    def test_origin_rows_from_events_are_deterministic(self):
        self.eng.post("OPENING_BALANCE", {"lines": [
            {"sub": "1002", "side": "D", "amount": "10.00"},
            {"sub": "3001", "side": "C", "amount": "10.00"}]},
            occurred_at="2026-01-01")
        catalog = load_catalog()
        first = _opening_rows_from_events(self.led.db, catalog)
        second = _opening_rows_from_events(self.led.db, catalog)
        self.assertEqual(first, second)
        self.assertTrue(all(len(r["id"]) == 32 for r in first))
        self.assertEqual(len({r["id"] for r in first}), len(first))
        self.assertEqual({r["subject_code"] for r in first}, {"1002", "3001"})

    def test_subject_label_preserved_and_falls_back(self):
        self.eng.post("VAT_ACCRUAL", {"date": "2026-02-01", "note": "增值税",
                                      "period": "2026-02", "amount": "80.00",
                                      "levy_rate": "0.01", "exempt": False},
                      occurred_at="2026-02-01")
        # 手工给 2221 那条分录打上子科目标签（模拟 v1 的 "2221 应交税费-企业所得税"）
        self.led.db.execute(
            "UPDATE postings SET subject_label=? WHERE account_code='2221'",
            ("2221 应交税费-企业所得税",))
        self.led.db.commit()
        lines = self._lines()
        labelled = [l for l in lines if l["subject"].endswith("-企业所得税")]
        self.assertEqual(len(labelled), 1)
        self.assertEqual(labelled[0]["subject_code"], "2221")
        self.assertEqual(labelled[0]["side"] if "side" in labelled[0] else labelled[0]["direction"],
                         "贷方")
        plain = [l for l in lines if l["subject_code"] == "1122"]
        self.assertTrue(plain and plain[0]["subject"] == "1122 应收账款")

    def test_origin_id_preserved_else_stable_hash(self):
        self.eng.post("BANK_RECEIPT", {"date": "2026-02-02", "note": "收款",
                                       "counterparty": "丙", "amount": "30.00"},
                      occurred_at="2026-02-02")   # 1002 借 / 1122 贷
        self.led.db.execute("UPDATE postings SET origin_id='v1line-abc' "
                            "WHERE line_no=1")
        self.led.db.commit()
        lines = self._lines()
        self.assertIn("v1line-abc", [l["id"] for l in lines])
        others = [l["id"] for l in lines if l["id"] != "v1line-abc"]
        self.assertTrue(all(len(i) == 32 for i in others))
        self.assertEqual(len(set(others)), len(others))

    def test_source_mapping(self):
        self.eng.post("PAYROLL_ACCRUAL", {"date": "2026-04-01", "note": "工资",
                                          "period": "2026-04", "amount": "6000.00",
                                          "employer_social": "1000.00",
                                          "employee_social": "500.00"},
                      occurred_at="2026-04-01")
        self.eng.post("VAT_ACCRUAL", {"date": "2026-04-15", "note": "增值税",
                                      "period": "2026-04", "amount": "300.00",
                                      "levy_rate": "0.01", "exempt": False},
                      occurred_at="2026-04-15")
        self.eng.post("BANK_RECEIPT", {"date": "2026-04-20", "note": "收款",
                                       "counterparty": "丁", "amount": "10.00"},
                      occurred_at="2026-04-20")
        lines = self._lines()
        by_event = {}
        for row in self.led.db.execute(
                "SELECT v.voucher_no, e.type FROM vouchers v "
                "JOIN postings p ON p.voucher_no=v.voucher_no "
                "JOIN events e ON e.event_id=p.event_id").fetchall():
            by_event[row["voucher_no"]] = row["type"]
        for line in lines:
            event_type = by_event.get(line["voucher_no"], "")
            expected = SOURCE_BY_EVENT.get(event_type)
            if expected:
                self.assertEqual(line["source"], expected, line["voucher_no"])
            else:
                self.assertEqual(line["source"], DEFAULT_SOURCE)
        self.assertEqual(SOURCE_BY_EVENT["FA_DEPRECIATION"], "depreciation")
        self.assertEqual(SOURCE_BY_EVENT["PERIOD_CLOSE"], "period_close")
        self.assertIn("manual", V1_SOURCES)

    def test_tax_period_key_and_cf_category_carried(self):
        self.eng.post("BANK_RECEIPT", {"date": "2026-05-01", "note": "收款",
                                       "counterparty": "戊", "amount": "99.00"},
                      occurred_at="2026-05-01")
        self.led.db.execute(
            "UPDATE postings SET tax_period_key='增值税2026-Q2', "
            "cf_category='销售商品、提供劳务收到的现金'")
        self.led.db.commit()
        lines = self._lines()
        self.assertEqual({l["tax_period_key"] for l in lines}, {"增值税2026-Q2"})
        self.assertEqual({l["cash_flow_category"] for l in lines},
                         {"销售商品、提供劳务收到的现金"})

    def test_empty_ledger_projects_clean(self):
        d, stats = self._out()
        self.assertEqual(stats["voucher_lines"], 0)
        self.assertEqual(json.loads((d / "ledger.json").read_text(encoding="utf-8")), [])
        self.assertEqual(json.loads((d / "operation_log.json").read_text(encoding="utf-8")), [])
        self.assertTrue((d / "settings.json").exists())

    def test_stable_id_is_deterministic_and_distinct(self):
        self.assertEqual(_stable_id("a", 1), _stable_id("a", 1))
        self.assertNotEqual(_stable_id("a", 1), _stable_id("a", 2))
        self.assertEqual(len(_stable_id("x")), 32)

    def test_cli_writes_docs(self):
        self.eng.post("CASH_RECEIPT", {"date": "2026-06-01", "note": "现金收款",
                                       "amount": "12.00"}, occurred_at="2026-06-01")
        self.led.close()
        out = self.root / "cli-out"
        code = projection_main([str(self.db), str(out)])
        self.assertEqual(code, 0)
        rows = json.loads((out / "ledger.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(rows), 2)
        self.led = Ledger(self.db, device="unit2")

    def test_build_store_uses_enterprise_profile(self):
        self.eng.post("CASH_PAYMENT", {"date": "2026-07-01", "note": "现金付款",
                                       "amount": "5.00"}, occurred_at="2026-07-01")
        store = build_store(self.led, self.root / "store-out")
        self.assertEqual(store.profile_key, "enterprise")
        self.assertTrue(store.is_small_enterprise_standard)
        self.assertTrue((self.root / "store-out" / "ledger.json").exists())

    def test_missing_v1_side_files_tolerated(self):
        """没有侧表文档时，投影只写空列表，不报错。"""
        d, stats = self._out()
        for name in ("payroll.json", "fixed_assets.json", "bank_transactions.json",
                     "stamp_duty.json", "tax_adjustments.json", "drafts.json"):
            self.assertEqual(json.loads((d / name).read_text(encoding="utf-8")), [], name)
        self.assertEqual(stats["payroll"], 0)


class ExportBridgeTests(unittest.TestCase):
    """投影 + 导出器 = 可复核的 30 表（含公式与底稿引用）。"""

    def test_export_from_projected_store(self):
        root = Path(tempfile.mkdtemp(prefix="proj-export-"))
        v1_dir = _full_cycle_v1_dir()
        db = root / "v2.db"
        migrate(v1_dir, db, device="export")
        led = Ledger(db, device="export")
        try:
            store = build_store(led, root / "p")
            wb = root / "out.xlsx"
            export_finance_workbook(store, wb, "2026-12")
            snap = G.snapshot_workbook(wb)
        finally:
            led.close()
        gold = json.loads(GOLDEN.read_text(encoding="utf-8"))
        diffs, _ = G.diff_snap(gold, snap, limit=100000)
        self.assertEqual(diffs[:4], [], "；".join(diffs[:4]))
        # 底稿引用必须指向存在的表
        self.assertIn("报表取数底稿", snap)
        self.assertIn("科目余额表", snap)


class PolicyBasisProjectionTests(unittest.TestCase):
    """政策包依据并进 settings.policy_sources（M4.3 → 「政策依据」表）。"""

    PACK_DOC = "财政部 税务总局公告2023年第19号"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.led = Ledger(self.root / "policy-proj.db", device="proj-policy")
        # settings.json 在 v2 里是"每个键一条 SETTINGS 文档"（与 migrate 同构）
        for doc_id, doc_key, facts in (
                ("doc-company", "company",
                 {"name": "投影测试公司", "origin_index": 0}),
                ("doc-policy", "policy_sources",
                 {"_scalar": [{"doc_no": "内置默认依据", "date": "2024-01-01"}],
                  "origin_index": 1})):
            self.led.db.execute(
                """INSERT INTO documents(doc_id, artifact_sha256, doc_type, doc_key,
                       issuer, receiver, business_date, parser_version, facts_json)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (doc_id, None, "SETTINGS", doc_key, "", "", None, "v1-import",
                 json.dumps(facts, ensure_ascii=False, sort_keys=True)))
        self.led.db.commit()
        self.out = self.root / "out"
        self.out.mkdir()

    def tearDown(self):
        self.led.close()
        self.tmp.cleanup()

    def _settings(self) -> dict:
        project_v1_docs(self.led, self.out)
        return json.loads((self.out / "settings.json").read_text(encoding="utf-8"))

    def _confirm_pack(self, pack_id="pack-2027-q1", doc_no=PACK_DOC):
        from policy_pack import PolicyPackStore
        from tax_rules import seed_builtin_rules
        if not self.led.db.execute("SELECT 1 FROM rules LIMIT 1").fetchone():
            seed_builtin_rules(self.led, {"tax": {"vat_rate": 0.03, "surcharge_rate": 0.06,
                                                  "cit_rate": 0.05},
                                          "accounting": {"opening_date": "2026-01-01"}})
        store = PolicyPackStore(self.led)
        cand = store.propose({
            "pack_id": pack_id, "version": "2027.1", "issued_at": "2026-12-01",
            "effective_from": "2027-01-01",
            "basis": [{"doc_no": doc_no, "title": "小规模纳税人减免增值税",
                       "date": "2023-08-02", "expires": "2027-12-31"}],
            "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                       "body": {"rate": "1/100"}}]})
        store.confirm(cand["id"], by="王秉钦")
        return store

    def test_without_packs_unchanged(self):
        blob = self._settings()
        self.assertEqual([s["doc_no"] for s in blob["policy_sources"]], ["内置默认依据"])
        self.assertEqual(blob["company"]["name"], "投影测试公司")

    def test_pack_basis_merged(self):
        self._confirm_pack()
        blob = self._settings()
        doc_nos = [s["doc_no"] for s in blob["policy_sources"]]
        self.assertIn("内置默认依据", doc_nos)
        self.assertIn(self.PACK_DOC, doc_nos)
        item = [s for s in blob["policy_sources"] if s.get("pack_id")][0]
        self.assertEqual(item["pack_id"], "pack-2027-q1")
        self.assertEqual(item["status"], "ACTIVE")
        self.assertEqual(item["effective_from"], "2027-01-01")
        self.assertEqual(item["title"], "小规模纳税人减免增值税")

    def test_same_doc_no_deduped(self):
        self._confirm_pack("pack-a")
        self._confirm_pack("pack-b")
        blob = self._settings()
        nos = [s["doc_no"] for s in blob["policy_sources"]]
        self.assertEqual(nos.count(self.PACK_DOC), 1)
        self.assertEqual(len(nos), 2)          # 内置 + 该文号

    def test_retired_pack_still_listed(self):
        self._confirm_pack("pack-a")
        store = self._confirm_pack("pack-b", doc_no="另一个文号")
        store.rollback("pack-a", by="王秉钦")
        blob = self._settings()
        statuses = {s["doc_no"]: s.get("status") for s in blob["policy_sources"]
                    if s.get("pack_id")}
        # 回滚后：被回滚到的包 ACTIVE，被撤销的包保留为 ROLLED_BACK。
        self.assertEqual(statuses["财政部 税务总局公告2023年第19号"], "ACTIVE")
        self.assertEqual(statuses["另一个文号"], "ROLLED_BACK")


if __name__ == "__main__":
    unittest.main()
