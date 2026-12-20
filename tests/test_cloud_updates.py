#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cloud_updates import (
    CloudUpdateError,
    CloudUpdateStore,
    _cloud_user_prompt,
    check_cloud_api,
    create_candidate,
    extract_update_source,
    refresh_scheduled_policy_settings,
    request_cloud_suggestion,
)
from finance_store import FinanceDataStore
from ledger import Ledger
from ledger_bridge import LedgerBridge
from model_runner import SemanticMatcher
from policy_pack import PolicyPackStore


POLICY_TEXT = (
    "财政部 税务总局公告2026年第8号 《关于调整附加税费测算口径的通知》"
    "2025年12月20日发布，自2026年1月1日起执行。"
)


class CloudUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sea-cloud-update-")
        self.root = Path(self.temp.name)
        self.vocab_path = self.root / "vocab.json"
        self.vocab_path.write_text(json.dumps([
            {
                "id": 1, "input": "办公费", "subject_code": "5602",
                "subject_detail": "办公费", "layer2": ["办公用品"],
                "layer3": ["买笔"], "negative": [], "version": 2,
            },
            {
                "id": 2, "input": "培训费", "subject_code": "5602",
                "subject_detail": "培训费", "layer2": ["员工培训"],
                "layer3": ["学技能"], "negative": [], "version": 2,
            },
        ], ensure_ascii=False), encoding="utf-8")
        self.store = FinanceDataStore(
            self.root / "small_enterprise",
            "enterprise",
            "小企业会计",
            "小企业会计准则",
        )
        self.bridge = LedgerBridge(self.store)
        self.updates = CloudUpdateStore(
            self.bridge.ledger,
            vocab_path=self.vocab_path,
            finance_store=self.store,
        )

    def tearDown(self):
        self.bridge.close()
        self.store.close()
        self.temp.cleanup()

    @staticmethod
    def _policy_output(rate="5/100"):
        return {"pack": {
            "pack_id": "pack-cloud-2026-08",
            "version": "2026.01",
            "issued_at": "2025-12-20",
            "effective_from": "2026-01-01",
            "basis": [{
                "doc_no": "财政部 税务总局公告2026年第8号",
                "title": "关于调整附加税费测算口径的通知",
                "date": "2025-12-20",
                "url": "https://www.chinatax.gov.cn/example.html",
            }],
            "rules": [{
                "rule_id": "surtax-levy",
                "kind": "TAX_RATE",
                "body": {"rate": rate, "note": "云端政策候选"},
                "effective_from": "2026-01-01",
            }],
        }}

    @staticmethod
    def _law_output():
        return {
            "title": "增值税征管规则更新",
            "summary": "补充新版增值税征管规则",
            "changes": [{
                "operation": "upsert",
                "reference_id": "law-vat-admin",
                "doc_no": "国务院令第999号",
                "title": "增值税征管示例条例",
                "authority": "国务院",
                "category": "law",
                "issued_at": "2026-01-05",
                "effective_from": "2026-02-01",
                "expires": "",
                "url": "https://www.gov.cn/example",
                "summary": "增值税征管规则示例",
            }],
            "evidence": [{
                "doc_no": "国务院令第999号",
                "title": "增值税征管示例条例",
                "date": "2026-01-05",
                "source_url": "https://www.gov.cn/example",
            }],
        }

    @staticmethod
    def _vocab_output(term="文具采购", colloquial="买笔买本"):
        return {
            "title": "办公费词条扩充",
            "summary": "补充办公用品采购表达",
            "changes": [{
                "record_id": 1,
                "operation": "append",
                "layer2_add": [term],
                "layer3_add": [colloquial],
                "layer2_remove": [],
                "layer3_remove": [],
                "reason": "与办公费用途一致",
            }],
            "evidence": [{
                "doc_no": "财会〔2026〕1号",
                "title": "办公费用核算示例",
                "date": "2026-01-03",
                "source_url": "https://www.mof.gov.cn/example",
            }],
        }

    def test_policy_requires_confirmation_then_updates_rates_and_rolls_back(self):
        before = self.updates.ledger.db.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        candidate = create_candidate(
            self.updates,
            "policy",
            source_text=POLICY_TEXT,
            cloud_output=self._policy_output(),
            model="test-cloud",
        )
        cid = candidate["id"]
        self.assertEqual(self.updates.get(cid)["state"], "PENDING")
        self.assertEqual(
            candidate["validation"]["confidence"], "machine-validated"
        )
        self.assertEqual(
            candidate["validation"]["review_state"], "pending-user-confirmation"
        )
        self.assertEqual(
            self.updates.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0],
            before,
        )

        applied = self.updates.confirm(cid, actor="测试用户")
        self.assertEqual(applied["state"], "APPLIED")
        self.assertEqual(
            applied["validation"]["review_state"], "user-confirmed"
        )
        self.assertEqual(applied["validation"]["confirmed_by"], "测试用户")
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.05,
        )
        self.assertEqual(
            self.updates.ledger.db.execute(
                "SELECT COUNT(*) FROM events"
            ).fetchone()[0],
            before,
        )

        rolled = self.updates.rollback(cid, actor="测试用户")
        self.assertEqual(rolled["state"], "ROLLED_BACK")
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.06,
        )
        self.assertEqual(self.updates.verify_chain(), [])

    def test_policy_confirmation_rolls_back_database_and_settings_together(self):
        candidate = create_candidate(
            self.updates,
            "policy",
            source_text=POLICY_TEXT,
            cloud_output=self._policy_output(),
            model="test-cloud",
        )
        cid = candidate["id"]
        settings_before = self.store.settings_path.read_bytes()

        with patch.object(
            self.updates,
            "_sync_tax_settings",
            side_effect=RuntimeError("模拟设置文件短暂写入失败"),
        ):
            committed = self.updates.confirm(cid, actor="测试用户")

        self.assertEqual(committed["state"], "APPLIED")
        self.assertTrue(committed["result"]["settings_sync_pending"])
        self.assertEqual(
            self.store.settings_path.read_bytes(),
            settings_before,
        )
        self.assertEqual(
            self.updates.ledger.db.execute(
                "SELECT COUNT(*) FROM policy_packs WHERE pack_id=?",
                ("pack-cloud-2026-08",),
            ).fetchone()[0],
            1,
        )
        # 重新打开 Store：SQLite 保持权威，设置文件由持久化待办补同步。
        restarted = CloudUpdateStore(
            self.updates.ledger,
            vocab_path=self.vocab_path,
            finance_store=self.store,
        )
        self.assertEqual(restarted.recovery_errors, [])
        self.assertFalse(
            restarted.get(cid)["result"].get("settings_sync_pending")
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.05,
        )
        self.assertEqual(restarted.verify_chain(), [])

    def test_future_policy_refreshes_on_effective_and_expiry_dates(self):
        from tax_rules import seed_builtin_rules

        baseline_settings = self.store.get_settings()
        baseline_settings["tax"].update({
            "vat_rate": 0.03,
            "surcharge_rate": 0.07,
            "cit_rate": 0.05,
            "cit_taxable_income_limit": 1234567,
            "vat_filing_frequency": "按月",
            "vat_monthly_exemption_threshold": 80000,
            "vat_quarterly_exemption_threshold": 250000,
        })
        self.store.save_settings(baseline_settings)
        seed_builtin_rules(
            self.bridge.ledger,
            {"tax": {
                "vat_rate": 0.03, "surcharge_rate": 0.07,
                "cit_rate": 0.05, "small_low_profit": False,
                "cit_taxable_income_limit": 1234567,
                "vat_filing_frequency": "按月",
                "vat_monthly_exemption_threshold": 80000,
                "vat_quarterly_exemption_threshold": 250000,
            }},
            effective_from="2026-01-01",
        )
        candidate = create_candidate(
            self.updates,
            "policy",
            source_text=POLICY_TEXT,
            cloud_output={"pack": {
                "pack_id": "pack-future-surtax",
                "version": "2027.1",
                "issued_at": "2026-12-01",
                "effective_from": "2027-01-01",
                "effective_to": "2027-12-31",
                "basis": [{
                    "doc_no": "财政部 税务总局公告2026年第8号",
                    "title": "未来期限政策刷新测试",
                    "date": "2026-12-01",
                    "url": "https://www.chinatax.gov.cn/example.html",
                }],
                "rules": [
                    {
                        "rule_id": "surtax-levy",
                        "kind": "TAX_RATE",
                        "body": {"rate": "5/100", "note": "未来生效"},
                        "effective_from": "2027-01-01",
                        "effective_to": "2027-12-31",
                    },
                    {
                        "rule_id": "vat-levy",
                        "kind": "TAX_RATE",
                        "body": {"rate": "1/100", "note": "未来增值税"},
                        "effective_from": "2027-01-01",
                        "effective_to": "2027-12-31",
                    },
                ],
            }},
            model="test-cloud",
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.07,
        )
        scheduled = self.bridge.ledger.db.execute(
            "SELECT value FROM schema_meta "
            "WHERE key='policy_settings_refresh_on'"
        ).fetchone()
        self.assertEqual(scheduled["value"], "2027-01-01")

        refresh_scheduled_policy_settings(
            self.bridge.ledger, self.store, on="2027-01-02"
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.05,
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["vat_rate"]),
            0.01,
        )
        self.assertEqual(
            self.store.get_settings()["tax"]["vat_filing_frequency"],
            "按月",
        )
        self.assertEqual(
            self.store.get_settings()["tax"]["vat_monthly_exemption_threshold"],
            80000.0,
        )
        refresh_scheduled_policy_settings(
            self.bridge.ledger, self.store, on="2027-12-31"
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.07,
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["vat_rate"]),
            0.03,
        )
        self.assertEqual(
            self.store.get_settings()["tax"]["vat_monthly_exemption_threshold"],
            80000.0,
        )

    def test_law_candidate_rejects_missing_official_evidence(self):
        bad = self._law_output()
        bad["evidence"][0]["source_url"] = "https://example.com/fake"
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "law", source_text="", cloud_output=bad
            )

    def test_law_candidate_applies_and_rolls_back_atomically(self):
        candidate = create_candidate(
            self.updates, "law", source_text="", cloud_output=self._law_output()
        )
        cid = candidate["id"]
        self.updates.confirm(cid, actor="测试用户")
        row = self.updates.ledger.db.execute(
            "SELECT * FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertEqual(row["status"], "ACTIVE")
        self.updates.rollback(cid, actor="测试用户")
        row = self.updates.ledger.db.execute(
            "SELECT * FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertIsNone(row)

    def test_vocabulary_candidate_updates_file_and_rolls_back(self):
        candidate = create_candidate(
            self.updates,
            "vocabulary",
            source_text="办公用品采购费用",
            cloud_output=self._vocab_output(),
        )
        cid = candidate["id"]
        self.updates.confirm(cid, actor="测试用户")
        rows = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        target = next(row for row in rows if row["id"] == 1)
        self.assertIn("文具采购", target["layer2"])
        self.assertIn("买笔买本", target["layer3"])
        categories = self.root / "categories.json"
        categories.write_text(json.dumps({
            "categories": {
                "测试分类": {"tags": ["办公用品"], "subjects": ["5602 管理费用"]}
            },
            "tag_index": {},
        }, ensure_ascii=False), encoding="utf-8")
        matcher = SemanticMatcher(
            object(),
            self.vocab_path,
            categories,
            Path(__file__).resolve().parents[1] / "account_catalog_small_enterprise.json",
        )
        matcher.reload()
        live = next(row for row in matcher.vocab_library if row["id"] == 1)
        self.assertIn("文具采购", live["layer2"])

        self.updates.rollback(cid, actor="测试用户")
        rows = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        target = next(row for row in rows if row["id"] == 1)
        self.assertNotIn("文具采购", target["layer2"])
        self.assertNotIn("买笔买本", target["layer3"])

    def test_pending_vocab_candidate_rejects_stale_base(self):
        first = create_candidate(
            self.updates, "vocabulary",
            cloud_output=self._vocab_output(term="文具采购", colloquial="买笔买本"),
        )
        second = create_candidate(
            self.updates, "vocabulary",
            cloud_output=self._vocab_output(term="办公耗材", colloquial="添置办公用品"),
        )
        self.updates.confirm(first["id"], actor="测试用户")
        with self.assertRaisesRegex(CloudUpdateError, "已发生变化"):
            self.updates.confirm(second["id"], actor="测试用户")
        rows = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        target = next(row for row in rows if row["id"] == 1)
        self.assertIn("文具采购", target["layer2"])
        self.assertNotIn("办公耗材", target["layer2"])

    def test_law_rollback_rejects_later_version_change(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        self.updates.ledger.db.execute(
            "UPDATE legal_references SET version=version+1, summary='后续更新' "
            "WHERE reference_id='law-vat-admin'"
        )
        self.updates.ledger.db.commit()
        with self.assertRaisesRegex(CloudUpdateError, "后续更新"):
            self.updates.rollback(candidate["id"], actor="测试用户")

    def test_law_confirm_audit_failure_rolls_back_business_and_state(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        with patch.object(self.updates, "_audit", side_effect=RuntimeError("disk full")):
            with self.assertRaises(CloudUpdateError):
                self.updates.confirm(candidate["id"], actor="测试用户")
        self.assertEqual(self.updates.get(candidate["id"])["state"], "PENDING")
        row = self.updates.ledger.db.execute(
            "SELECT reference_id FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertIsNone(row)

    def test_vocabulary_candidate_rejects_ambiguous_cross_account_term(self):
        bad = self._vocab_output(term="员工培训")
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates,
                "vocabulary",
                source_text="",
                cloud_output=bad,
            )

    def test_vocabulary_candidate_preserves_approved_ambiguity_but_blocks_new_conflict(self):
        vocab_path = self.root / "ambiguous_vocab.json"
        vocab_path.write_text(json.dumps([
            {
                "id": 1, "input": "办公费", "subject_code": "5602",
                "subject_detail": "办公费", "layer2": ["办公用品"],
                "layer3": [], "reviewed": True, "version": 2,
            },
            {
                "id": 2, "input": "培训费", "subject_code": "5602",
                "subject_detail": "培训费", "layer2": ["办公用品", "员工培训"],
                "layer3": [], "reviewed": True, "version": 2,
            },
        ], ensure_ascii=False), encoding="utf-8")
        store = CloudUpdateStore(
            self.bridge.ledger, vocab_path=vocab_path, finance_store=self.store
        )
        safe = create_candidate(
            store, "vocabulary", source_text="补充办公耗材口语词",
            cloud_output=self._vocab_output("办公耗材", "买办公耗材"),
            model="test-cloud",
        )
        self.assertEqual(safe["state"], "PENDING")
        unsafe_output = self._vocab_output("员工培训", "买培训用品")
        with self.assertRaisesRegex(CloudUpdateError, "已属于其他记录|共同拥有"):
            create_candidate(
                store, "vocabulary", source_text="故意引入跨记录冲突",
                cloud_output=unsafe_output, model="test-cloud",
            )

    def test_candidate_cannot_be_applied_twice(self):
        candidate = create_candidate(
            self.updates, "law", source_text="", cloud_output=self._law_output()
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        with self.assertRaises(CloudUpdateError):
            self.updates.confirm(candidate["id"], actor="测试用户")

    def test_cloud_api_health_and_json_request(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen["GET"] = self.headers.get("Authorization")
                body = json.dumps({"data": [{"id": "cloud-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                seen["auth"] = self.headers.get("Authorization")
                seen["path"] = self.path
                data = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length") or 0)
                ))
                seen["payload"] = data
                content = "```json\n" + json.dumps({"changes": [], "evidence": []}) + "\n```"
                body = json.dumps({
                    "model": "cloud-model",
                    "choices": [{"message": {"content": content}}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}/v1"
        try:
            health = check_cloud_api(base, api_key="secret")
            result = request_cloud_suggestion(
                "law",
                source_text="测试法规原文",
                model="cloud-model",
                base_url=base,
                api_key="secret",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertTrue(health["ok"])
        self.assertEqual(seen["auth"], "Bearer secret")
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["payload"]["model"], "cloud-model")
        self.assertFalse(seen["payload"].get("enable_thinking", False))
        self.assertIn("json", result)

    def test_uploaded_text_docx_and_xlsx_are_extracted_locally(self):
        text_file = self.root / "policy.txt"
        text_file.write_text(
            "财政部公告2026年第1号\n本通知用于测试本地政策文件上传。",
            encoding="utf-8",
        )
        self.assertIn(
            "本地政策文件上传",
            extract_update_source(text_file)["text"],
        )

        from docx import Document

        docx_file = self.root / "policy.docx"
        document = Document()
        document.add_paragraph("财政部公告2026年第2号")
        document.add_paragraph("支持 DOCX 政策性文件上传和文本提取。")
        document.save(docx_file)
        extracted = extract_update_source(docx_file)
        self.assertIn("DOCX", extracted["text"])
        self.assertEqual(len(extracted["sha256"]), 64)

        from openpyxl import Workbook

        xlsx_file = self.root / "policy.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["文号", "财政部公告2026年第3号"])
        sheet.append(["正文", "支持 XLSX 上传并保留表格文本。"])
        workbook.save(xlsx_file)
        self.assertIn("XLSX", extract_update_source(xlsx_file)["text"])

    def test_update_source_rejects_bad_upload_shapes_and_reads_pdf(self):
        short = self.root / "short.txt"
        short.write_text("太短", encoding="utf-8")
        with self.assertRaises(CloudUpdateError):
            extract_update_source(short)
        unsupported = self.root / "file.bin"
        unsupported.write_bytes(b"test")
        with self.assertRaises(CloudUpdateError):
            extract_update_source(unsupported)
        with self.assertRaises(CloudUpdateError):
            extract_update_source(text_file := self.root / "large.txt", max_bytes=2)
        text_file.write_text("超过限制的内容", encoding="utf-8")
        with self.assertRaises(CloudUpdateError):
            extract_update_source(text_file, max_bytes=2)

        try:
            import fitz
        except ImportError:
            return
        pdf_file = self.root / "policy.pdf"
        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text(
            (50, 72),
            "Official policy document text for local PDF extraction.",
        )
        pdf.save(pdf_file)
        pdf.close()
        self.assertIn("PDF extraction", extract_update_source(pdf_file)["text"])

    def test_policy_candidate_rejects_non_official_url_and_invalid_rules(self):
        bad = self._policy_output(rate="99/100")
        bad["pack"]["basis"][0]["url"] = "https://example.com/policy"
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "policy",
                source_text=POLICY_TEXT, cloud_output=bad,
            )

    def test_law_candidate_accumulates_schema_errors(self):
        bad = {
            "title": "坏候选",
            "summary": "",
            "unknown": True,
            "evidence": [{
                "doc_no": "文号",
                "title": "标题",
                "date": "bad-date",
                "source_url": "http://example.com",
                "extra": "x",
            }],
            "changes": [{
                "operation": "bad",
                "reference_id": "dup",
                "doc_no": "不存在",
                "unknown": "x",
            }, {
                "operation": "upsert",
                "reference_id": "dup",
                "doc_no": "文号",
                "title": "",
                "url": "http://example.com",
                "issued_at": "bad",
                "effective_from": "",
                "expires": "bad",
            }],
        }
        with self.assertRaises(CloudUpdateError) as ctx:
            create_candidate(self.updates, "law", cloud_output=bad)
        message = str(ctx.exception)
        self.assertIn("官方", message)
        self.assertIn("重复", message)
        self.assertIn("operation", message)

    def test_vocabulary_candidate_accumulates_schema_and_conflict_errors(self):
        bad = {
            "title": "坏词条",
            "summary": "",
            "unknown": True,
            "evidence": [{
                "doc_no": "文号", "title": "标题",
                "date": "bad", "source_url": "http://example.com",
            }],
            "changes": [{
                "record_id": "999", "unknown": "x",
            }, {
                "record_id": 1,
                "operation": "bad",
                "layer2_add": ["员工培训", "短"],
                "layer3_add": [],
                "layer2_remove": [],
                "layer3_remove": [],
            }, {
                "record_id": 1,
                "operation": "replace",
                "layer2_add": [],
                "layer3_add": [],
            }],
        }
        with self.assertRaises(CloudUpdateError) as ctx:
            create_candidate(self.updates, "vocabulary", cloud_output=bad)
        message = str(ctx.exception)
        self.assertIn("record_id", message)
        self.assertIn("operation", message)
        self.assertIn("其他记录", message)

    def test_reject_get_and_state_transition_errors(self):
        with self.assertRaises(CloudUpdateError):
            self.updates.get("missing")
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        cid = candidate["id"]
        rejected = self.updates.reject(cid, actor="测试用户", reason="证据不足")
        self.assertEqual(rejected["state"], "REJECTED")
        with self.assertRaises(CloudUpdateError):
            self.updates.confirm(cid, actor="测试用户")
        with self.assertRaises(CloudUpdateError):
            self.updates.rollback(cid, actor="测试用户")

    def test_audit_chain_detects_modified_detail(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        self.assertEqual(self.updates.verify_chain(), [])
        row = self.updates.ledger.db.execute(
            "SELECT audit_id FROM cloud_update_audit ORDER BY rowid LIMIT 1"
        ).fetchone()
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_audit SET detail_json='{}' WHERE audit_id=?",
            (row["audit_id"],),
        )
        self.updates.ledger.db.commit()
        self.assertTrue(self.updates.verify_chain())

    def test_cloud_api_http_and_content_failures_raise_cloud_errors(self):
        class BrokenHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path.startswith("/error"):
                    self.send_response(401)
                    body = b'{"error":"unauthorized"}'
                else:
                    self.send_response(200)
                    if self.path.startswith("/bad"):
                        payload = {
                            "choices": [{"message": {"content": "not-json"}}]
                        }
                    elif self.path.startswith("/missing"):
                        payload = {"unexpected": True}
                    else:
                        payload = {
                            "choices": [{
                                "message": {"content": json.dumps({"ok": True})}
                            }]
                        }
                    body = json.dumps(payload).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                body = b'{"data":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), BrokenHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self.assertTrue(check_cloud_api(root + "/ok")["ok"])
            for suffix in ("/error", "/bad", "/missing"):
                with self.assertRaises(CloudUpdateError):
                    request_cloud_suggestion(
                        "law", source_text="policy text",
                        base_url=root + suffix, model="test",
                    )
            with self.assertRaises(CloudUpdateError):
                request_cloud_suggestion(
                    "law", source_text="text",
                    base_url="http://127.0.0.1:1/v1", timeout=0.2,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(check_cloud_api("http://127.0.0.1:1/v1", timeout=0.2)["ok"])

    def test_vocabulary_cloud_prompt_and_policy_api_error_path(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length") or 0)
                ))
                if self.path.startswith("/policy"):
                    body = json.dumps({
                        "choices": [{
                            "message": {"content": "not-json"}
                        }]
                    }).encode()
                else:
                    if "record_id" not in data["messages"][1]["content"]:
                        raise ValueError("vocabulary prompt missing record_id")
                    body = json.dumps({
                        "choices": [{
                            "message": {
                                "content": json.dumps({
                                    "title": "词条", "summary": "",
                                    "changes": [], "evidence": [],
                                })
                            }
                        }]
                    }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            result = request_cloud_suggestion(
                "vocabulary",
                source_text="办公费用政策原文",
                vocab_path=self.vocab_path,
                base_url=base + "/vocab",
                model="test",
            )
            self.assertEqual(result["json"]["title"], "词条")
            with self.assertRaises(CloudUpdateError):
                request_cloud_suggestion(
                    "policy",
                    source_text=POLICY_TEXT,
                    base_url=base + "/policy",
                    model="test",
                )
            with self.assertRaises(CloudUpdateError):
                request_cloud_suggestion("unknown", base_url=base, model="test")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_empty_and_nonobject_law_vocabulary_candidates_are_rejected(self):
        with self.assertRaises(CloudUpdateError):
            create_candidate(self.updates, "law", cloud_output=[])
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "law",
                cloud_output={"title": "空", "summary": "", "changes": [], "evidence": []},
            )
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "law",
                cloud_output={
                    "title": "坏", "summary": "",
                    "changes": [None, {"operation": "retire", "doc_no": ""}],
                    "evidence": [None],
                },
            )
        with self.assertRaises(CloudUpdateError):
            create_candidate(self.updates, "vocabulary", cloud_output=[])
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "vocabulary",
                cloud_output={"title": "空", "summary": "", "changes": [], "evidence": []},
            )
        with self.assertRaises(CloudUpdateError):
            create_candidate(
                self.updates, "vocabulary",
                cloud_output={
                    "title": "坏", "summary": "",
                    "changes": [
                        None,
                        {"record_id": 1, "operation": "replace",
                         "layer2_add": [], "layer3_add": []},
                    ],
                    "evidence": self._vocab_output()["evidence"],
                },
            )

    def test_list_all_retire_existing_law_and_rollback_order(self):
        first = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        self.updates.confirm(first["id"], actor="测试用户")
        self.assertEqual(len(self.updates.list(state=None)), 1)
        self.assertEqual(len(self.updates.list(state="APPLIED", kind="law")), 1)
        retire = {
            "title": "停止执行示例条例",
            "summary": "法规废止",
            "changes": [{
                "operation": "retire",
                "reference_id": "law-vat-admin",
                "doc_no": "国务院令第999号",
                "title": "增值税征管示例条例",
            }],
            "evidence": self._law_output()["evidence"],
        }
        second = create_candidate(self.updates, "law", cloud_output=retire)
        self.updates.confirm(second["id"], actor="测试用户")
        row = self.updates.ledger.db.execute(
            "SELECT status FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertEqual(row["status"], "RETIRED")
        self.updates.rollback(second["id"], actor="测试用户")
        row = self.updates.ledger.db.execute(
            "SELECT status FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertEqual(row["status"], "ACTIVE")

    def test_stale_policy_applying_without_credential_returns_pending_and_preserves_fresh_work(self):
        stale = create_candidate(
            self.updates, "policy", source_text=POLICY_TEXT,
            cloud_output=self._policy_output(), model="test-cloud",
        )
        pack_store = PolicyPackStore(self.bridge.ledger)
        pack_candidate = pack_store.propose(stale["candidate"]["pack"])
        pack_store.confirm(pack_candidate["id"])
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', "
            "apply_owner='dead-worker', apply_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", stale["id"]),
        )
        self.updates.ledger.db.commit()

        fresh = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', "
            "apply_owner='live-worker', apply_started_at=? WHERE id=?",
            ("2099-01-01T00:00:00", fresh["id"]),
        )
        self.updates.ledger.db.commit()

        recovered = self.updates.recover_interrupted()
        self.assertIn(stale["id"], recovered)
        self.assertEqual(self.updates.get(stale["id"])["state"], "PENDING")
        self.assertEqual(self.updates.get(fresh["id"])["state"], "APPLYING")
        # 该旧式 APPLYING 没有本次写入凭据，恢复只能终止候选，
        # 不得按 pack_id 推断并撤销另一个已确认政策包。
        self.assertGreater(
            self.updates.ledger.db.execute(
                "SELECT COUNT(*) FROM rules WHERE pack_id="
                "'pack-cloud-2026-08' AND status!='RETIRED'"
            ).fetchone()[0],
            0,
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.05,
        )

    def test_stale_rolling_back_recovers_policy_and_is_idempotent(self):
        candidate = create_candidate(
            self.updates, "policy", source_text=POLICY_TEXT,
            cloud_output=self._policy_output(), model="test-cloud",
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='ROLLING_BACK', "
            "rollback_owner='dead-worker', rollback_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", candidate["id"]),
        )
        self.updates.ledger.db.commit()
        recovered = self.updates.recover_interrupted()
        self.assertEqual(recovered, [candidate["id"]])
        self.assertEqual(
            self.updates.get(candidate["id"])["state"], "ROLLED_BACK"
        )
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]), 0.06
        )
        from tax_rules import tax_rates
        self.assertAlmostEqual(
            tax_rates(self.bridge.ledger, "2026-12-20")["surtax_rate"], 0.06
        )
        self.assertEqual(self.updates.recover_interrupted(), [])
        self.assertEqual(self.updates.verify_chain(), [])

    def test_policy_recovery_without_finance_store_retains_sync_task(self):
        without_store = CloudUpdateStore(
            self.bridge.ledger,
            vocab_path=self.vocab_path,
            finance_store=None,
        )
        candidate = create_candidate(
            self.updates, "policy", source_text=POLICY_TEXT,
            cloud_output=self._policy_output(), model="test-cloud",
        )
        assembled = without_store.confirm(candidate["id"], actor="测试用户")
        self.assertTrue(assembled["result"]["settings_sync_pending"])
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='ROLLING_BACK', "
            "rollback_owner='dead-worker', rollback_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", candidate["id"]),
        )
        self.updates.ledger.db.commit()
        recovered = without_store.recover_interrupted()
        self.assertIn(candidate["id"], recovered)
        row = without_store.get(candidate["id"])
        self.assertEqual(row["state"], "ROLLED_BACK")
        self.assertTrue(row["result"]["settings_sync_pending"])
        # A later bridge open with finance_store can consume the persisted
        # projection task without guessing from policy text.
        self.updates.recover_interrupted()
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]), 0.06
        )

    def test_reopening_bridge_alone_consumes_pending_policy_projection(self):
        without_store = CloudUpdateStore(
            self.bridge.ledger,
            vocab_path=self.vocab_path,
            finance_store=None,
        )
        candidate = create_candidate(
            without_store,
            "policy",
            source_text=POLICY_TEXT,
            cloud_output=self._policy_output(rate="5/100"),
            model="test-cloud",
        )
        assembled = without_store.confirm(candidate["id"], actor="测试用户")
        self.assertTrue(assembled["result"]["settings_sync_pending"])
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.06,
        )

        self.bridge.close()
        self.bridge = LedgerBridge(self.store)
        self.assertAlmostEqual(
            float(self.store.get_settings()["tax"]["surcharge_rate"]),
            0.05,
        )
        self.updates = CloudUpdateStore(
            self.bridge.ledger,
            vocab_path=self.vocab_path,
            finance_store=self.store,
        )
        self.assertFalse(
            self.updates.get(candidate["id"])["result"].get(
                "settings_sync_pending"
            )
        )
        self.assertEqual(self.updates.verify_chain(), [])

    def test_policy_rollback_restores_all_prior_windows_and_single_active_pack(self):
        db = self.bridge.ledger.db
        rule_id = "multi-window-test"
        for version, pack_id, eff, eff_to, status in (
            (1, "pack-a", "2026-01-01", "2027-07-01", "ACTIVE"),
            (2, "pack-b", "2027-07-01", None, "ACTIVE"),
            (3, "pack-c", "2027-01-01", "2027-04-01", "ACTIVE"),
        ):
            db.execute(
                "INSERT INTO rules(rule_id,version,kind,effective_from,"
                "effective_to,status,body_json,pack_id) VALUES(?,?,?,?,?,?,?,?)",
                (rule_id, version, "vat", eff, eff_to, status, "{}", pack_id),
            )
        for pack_id, status in (
            ("pack-a", "RETIRED"), ("pack-b", "RETIRED"),
            ("pack-c", "ACTIVE"),
        ):
            db.execute(
                "INSERT INTO policy_packs(pack_id,version,sha256,issued_at,"
                "effective_from,status,basis_json,rules_json) "
                "VALUES(?,?,?,?,?,?,'[]','[]')",
                (pack_id, "1", pack_id, "2026-01-01", "2026-01-01", status),
            )
        before_rules = [
            {"rule_id": rule_id, "version": 1, "pack_id": "pack-a",
             "kind": "vat", "effective_from": "2026-01-01",
             "effective_to": "2027-07-01", "status": "ACTIVE",
             "body_json": "{}"},
            {"rule_id": rule_id, "version": 2, "pack_id": "pack-b",
             "kind": "vat", "effective_from": "2027-07-01",
             "effective_to": None, "status": "ACTIVE",
             "body_json": "{}"},
        ]
        before_packs = [
            {"pack_id": "pack-a", "status": "RETIRED", "effective_to": None},
            {"pack_id": "pack-b", "status": "ACTIVE", "effective_to": None},
            {"pack_id": "pack-c", "status": "IMPORTED", "effective_to": None},
        ]
        after_rules = [
            {"rule_id": rule_id, "version": 1, "pack_id": "pack-a",
             "kind": "vat", "effective_from": "2026-01-01",
             "effective_to": "2027-07-01", "status": "ACTIVE",
             "body_json": "{}"},
            {"rule_id": rule_id, "version": 2, "pack_id": "pack-b",
             "kind": "vat", "effective_from": "2027-07-01",
             "effective_to": None, "status": "ACTIVE",
             "body_json": "{}"},
            {"rule_id": rule_id, "version": 3, "pack_id": "pack-c",
             "kind": "vat", "effective_from": "2027-01-01",
             "effective_to": "2027-04-01", "status": "ACTIVE",
             "body_json": "{}"},
        ]
        after_packs = [
            {"pack_id": "pack-a", "status": "RETIRED", "effective_to": None},
            {"pack_id": "pack-b", "status": "RETIRED", "effective_to": None},
            {"pack_id": "pack-c", "status": "ACTIVE", "effective_to": None},
        ]
        application_id = PolicyPackStore(self.bridge.ledger)._audit(
            "pack-c", "APPLY", "test", pack_id="pack-c",
            detail={
                "rules": [{
                    "rule_id": rule_id, "version": 3, "kind": "vat",
                }],
                "before_rules": before_rules,
                "before_packs": before_packs,
                "after_rules": after_rules,
                "after_packs": after_packs,
            },
        )
        db.commit()
        row = {
            "result": {
                "pack_id": "pack-c",
                "applied_rules": [{
                    "rule_id": rule_id, "version": 3, "pack_id": "pack-c",
                }],
                "application_id": application_id,
            },
            "before": {"rules": [
                {"rule_id": rule_id, "version": 1, "pack_id": "pack-a",
                 "effective_from": "2026-01-01", "effective_to": "2027-07-01",
                 "status": "ACTIVE"},
                {"rule_id": rule_id, "version": 2, "pack_id": "pack-b",
                 "effective_from": "2027-07-01", "effective_to": None,
                 "status": "ACTIVE"},
            ]},
        }
        result = self.updates._rollback_policy(row)
        restored = {
            item["version"]: item
            for item in db.execute(
                "SELECT version,status,effective_to FROM rules WHERE rule_id=?",
                (rule_id,),
            )
        }
        self.assertEqual(restored[1]["status"], "ACTIVE")
        self.assertEqual(restored[1]["effective_to"], "2027-07-01")
        self.assertEqual(restored[2]["status"], "ACTIVE")
        self.assertIsNone(restored[2]["effective_to"])
        self.assertEqual(restored[3]["status"], "RETIRED")
        active_packs = [
            row[0] for row in db.execute(
                "SELECT pack_id FROM policy_packs "
                "WHERE pack_id LIKE 'pack-%' AND status='ACTIVE'"
            )
        ]
        self.assertEqual(active_packs, ["pack-b"])
        self.assertEqual(result["restored_active_pack"], "pack-b")

    def test_stale_vocabulary_applying_restores_file_once(self):
        candidate = create_candidate(
            self.updates, "vocabulary", source_text="办公用品采购费用",
            cloud_output=self._vocab_output(),
        )
        row = self.updates.get(candidate["id"])
        self.updates._apply_vocabulary(row)
        changed = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        self.assertIn("文具采购", changed[0]["layer2"])
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', "
            "apply_owner='dead-worker', apply_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", candidate["id"]),
        )
        self.updates.ledger.db.commit()

        self.assertEqual(
            self.updates.recover_interrupted(), [candidate["id"]]
        )
        restored = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        self.assertNotIn("文具采购", restored[0]["layer2"])
        self.assertNotIn("买笔买本", restored[0]["layer3"])
        self.assertEqual(self.updates.get(candidate["id"])["state"], "ROLLED_BACK")
        self.assertEqual(self.updates.recover_interrupted(), [])

    def test_stale_law_recovery_does_not_overwrite_later_update(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        row = self.updates.get(candidate["id"])
        self.updates._apply_law(row)
        self.updates.ledger.db.execute(
            "UPDATE legal_references SET summary='后续人工更新', "
            "version=version+1 WHERE reference_id='law-vat-admin'"
        )
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', "
            "apply_owner='dead-worker', apply_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", candidate["id"]),
        )
        self.updates.ledger.db.commit()
        self.assertEqual(
            self.updates.recover_interrupted(), [candidate["id"]]
        )
        saved = self.updates.ledger.db.execute(
            "SELECT summary FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertEqual(saved["summary"], "后续人工更新")
        self.assertEqual(
            self.updates.get(candidate["id"])["state"], "PENDING"
        )

    def test_law_rolling_back_recovery_restores_applied_state(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        self.updates.confirm(candidate["id"], actor="测试用户")
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='ROLLING_BACK', "
            "rollback_owner='dead-worker', rollback_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", candidate["id"]),
        )
        self.updates.ledger.db.commit()
        self.assertEqual(
            self.updates.recover_interrupted(), [candidate["id"]]
        )
        self.assertEqual(
            self.updates.get(candidate["id"])["state"], "APPLIED"
        )
        saved = self.updates.ledger.db.execute(
            "SELECT status FROM legal_references WHERE reference_id='law-vat-admin'"
        ).fetchone()
        self.assertEqual(saved["status"], "ACTIVE")

    def test_vocabulary_recovery_refuses_to_overwrite_later_confirmed_update(self):
        stale = create_candidate(
            self.updates, "vocabulary", source_text="办公用品采购费用",
            cloud_output=self._vocab_output("文具采购", "买笔买本"),
        )
        later = create_candidate(
            self.updates, "vocabulary", source_text="办公耗材采购",
            cloud_output=self._vocab_output("办公耗材", "买打印纸"),
        )
        self.updates.confirm(later["id"], actor="测试用户")
        self.updates.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', "
            "apply_owner='dead-worker', apply_started_at=? WHERE id=?",
            ("2000-01-01T00:00:00", stale["id"]),
        )
        self.updates.ledger.db.commit()
        recovered = self.updates.recover_interrupted()
        self.assertEqual(recovered, [])
        self.assertTrue(self.updates.recovery_errors)
        self.assertEqual(self.updates.get(stale["id"])["state"], "APPLYING")
        rows = json.loads(self.vocab_path.read_text(encoding="utf-8"))
        self.assertIn("办公耗材", rows[0]["layer2"])
        self.assertNotIn("文具采购", rows[0]["layer2"])

    def test_recovery_does_not_steal_lock_from_live_confirmation(self):
        candidate = create_candidate(
            self.updates, "law", cloud_output=self._law_output()
        )
        started = threading.Event()
        release = threading.Event()
        original_apply = self.updates._apply_law

        def slow_apply(row):
            started.set()
            release.wait(3)
            return original_apply(row)

        result = {}
        with patch.object(self.updates, "_apply_law", side_effect=slow_apply):
            worker = threading.Thread(
                target=lambda: result.setdefault(
                    "row", self.updates.confirm(candidate["id"], actor="测试用户")
                )
            )
            worker.start()
            self.assertTrue(started.wait(2))
            other = CloudUpdateStore(
                self.updates.ledger,
                vocab_path=self.vocab_path,
                finance_store=self.store,
            )
            self.assertEqual(other.recover_interrupted(), [])
            release.set()
            worker.join(timeout=5)
        self.assertEqual(result["row"]["state"], "APPLIED")

    def test_law_retire_missing_reference_is_rejected(self):
        bad = self._law_output()
        bad["changes"] = [{
            "operation": "retire",
            "reference_id": "missing-law",
            "doc_no": "国务院令第999号",
            "title": "不存在法规",
        }]
        candidate = create_candidate(
            self.updates, "law", cloud_output=bad
        )
        with self.assertRaisesRegex(CloudUpdateError, "不存在，不能执行退役"):
            self.updates.confirm(candidate["id"], actor="测试用户")
        self.assertEqual(
            self.updates.get(candidate["id"])["state"], "PENDING"
        )

    def test_policy_cloud_prompt_requires_official_basis_url(self):
        prompt = _cloud_user_prompt(
            "policy",
            "原文：https://www.chinatax.gov.cn/policy.html",
            {"rules": []},
        )
        self.assertIn("basis.url", prompt)
        self.assertIn("官方 .gov.cn", prompt)
        self.assertIn("https://www.chinatax.gov.cn/policy.html", prompt)


if __name__ == "__main__":
    unittest.main()
