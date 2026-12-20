import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cloud_updates as cu
import policy_cloud as pc
import policy_pack as pp
import sync_pack
from ledger import Ledger


class CoverageEdgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_cloud_update_text_extractors_and_limits(self):
        txt = self.root / "a.txt"
        txt.write_text("政策正文用于验收文件提取与长度校验，确保内容超过最小正文阈值。", encoding="gb18030")
        self.assertIn("用于验收", cu.extract_update_source(txt)["text"])
        empty = self.root / "empty.txt"
        empty.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(cu.CloudUpdateError, "编码|为空"):
            cu.extract_update_source(empty)
        bad = self.root / "a.exe"
        bad.write_bytes(b"x")
        with self.assertRaisesRegex(cu.CloudUpdateError, "不支持"):
            cu.extract_update_source(bad)
        big = self.root / "big.txt"
        big.write_bytes(b"x" * 32)
        with self.assertRaisesRegex(cu.CloudUpdateError, "超过"):
            cu.extract_update_source(big, max_bytes=16)
        self.assertEqual(cu._normalize_terms("a、b，a"), ["a", "b"])
        self.assertEqual(cu._normalize_terms(["", "x", "x"]), ["x"])
        records = [{"id": 1, "layer2": ["短"], "layer3": ["重复"]},
                   {"id": 2, "layer2": ["重复"], "layer3": []}]
        errors = cu._vocab_owner_conflicts(records)
        self.assertTrue(any("非法长度" in item for item in errors), errors)
        self.assertTrue(any("共同拥有" in item for item in errors))
        self.assertTrue(cu._vocab_new_owner_conflicts([], records))

    def test_cloud_json_atomic_and_snapshot_helpers(self):
        missing = self.root / "missing.json"
        self.assertEqual(cu._json_load(missing, {"x": 1}), {"x": 1})
        bad = self.root / "bad.json"
        bad.write_text("{", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            cu._json_load(bad, None)
        ledger = Ledger(self.root / "db.sqlite", device="C")
        self.addCleanup(ledger.close)
        self.assertEqual(cu._legal_snapshot(ledger), [])
        self.assertEqual(cu._policy_snapshot(ledger), [])
        self.assertTrue(cu._now())

    def test_policy_cloud_rejects_missing_parts_and_bad_rates(self):
        self.assertIn("政策原文为空", pc.parse_policy_text("")["errors"])
        parsed = pc.parse_policy_text("没有文号，也没有日期，增值税税率1%。")
        self.assertTrue(parsed["errors"])
        parsed = pc.parse_policy_text(
            "财政部 税务总局公告2026年第1号 2026年1月1日发布："
            "从业人数1000元。"
        )
        self.assertTrue(any("不匹配" in item for item in parsed["errors"]))
        pack = {"pack_id": "p", "version": "1", "issued_at": "2026-01-01",
                "effective_from": "2026-01-01", "basis": [], "rules": []}
        normalized = pc._normalize_pack(
            {**pack, "effective_from": "bad-date",
             "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                        "body": {"rate": "0.5%"}}]},
            pc.parse_policy_text("财政部 税务总局公告2026年第1号 2026年1月1日发布"),
            source="test",
        )
        self.assertEqual(normalized["rules"][0]["body"]["rate"], "1/200")
        self.assertEqual(pc._extract_json('```json\n{"a":1}\n```'), {"a": 1})
        self.assertIsNone(pc._extract_json("not-json"))
        fallback = pc.build_candidate(
            "财政部 税务总局公告2023年第19号 2023年8月2日发布："
            "增值税小规模纳税人减按1%。",
            llm={"error": "offline"}, source="test",
        )
        self.assertTrue(fallback["degraded"])
        self.assertIsInstance(fallback["blocking_errors"], list)

    def test_policy_cloud_http_error_is_returned_as_diagnostic(self):
        with patch.object(pc.urllib.request, "urlopen", side_effect=OSError("offline")):
            out = pc.llm_candidate("政策", base_url="http://127.0.0.1:1/v1")
        self.assertIn("error", out)

    def test_policy_pack_fraction_and_snapshot_edges(self):
        self.assertEqual(pp._fraction_value("0.3‰"), 0.0003)
        self.assertEqual(pp._fraction_value("1/0"), None)
        self.assertEqual(pp._fraction_value(True), None)
        self.assertEqual(pp._fraction_text("0.5%"), "1/200")
        self.assertEqual(pp._normalized_body({"rate": "0.5%"})["rate"], "1/200")
        self.assertEqual(pp._bridge_body({"rate": "0.5%"})["rate"], 0.005)
        ledger = Ledger(self.root / "policy.sqlite", device="P")
        self.addCleanup(ledger.close)
        store = pp.PolicyPackStore(ledger)
        bad = store.propose({"pack_id": "", "version": "", "rules": []})
        self.assertTrue(bad["errors"])
        self.assertEqual(store.candidates("PENDING")[0]["id"], bad["id"])
        self.assertEqual(store.get_pack("missing"), None)
        self.assertEqual(store.candidate("missing") if hasattr(store, "candidate") else None, None)

    def test_policy_pack_export_import_roundtrip_and_audit_limit(self):
        ledger = Ledger(self.root / "pack.sqlite", device="K")
        self.addCleanup(ledger.close)
        store = pp.PolicyPackStore(ledger)
        cand = store.propose({
            "pack_id": "pack-x", "version": "1", "issued_at": "2026-01-01",
            "effective_from": "2026-02-01",
            "basis": [{"doc_no": "财会〔2026〕1号", "title": "测试",
                       "date": "2026-01-01"}],
            "rules": [{"rule_id": "surtax-levy", "kind": "TAX_RATE",
                       "body": {"rate": "1/100"}, "effective_from": "2026-02-01"}],
        })
        confirmed = store.confirm(cand["id"])
        exported = store.export_pack(confirmed["pack_id"])
        pack_file = self.root / "pack.json"
        pack_file.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
        target = Ledger(self.root / "other.sqlite", device="O")
        self.addCleanup(target.close)
        other = pp.PolicyPackStore(target)
        imported_id = other.import_pack_file(pack_file)
        self.assertTrue(imported_id)
        self.assertEqual(other.get_pack("pack-x")["pack_id"], "pack-x")
        self.assertTrue(other.audit(limit=1))
        self.assertTrue(other.basis_rows())

    def test_sync_export_missing_artifact_and_disabled_sections(self):
        ledger = Ledger(self.root / "sync.sqlite", device="S")
        self.addCleanup(ledger.close)
        with ledger.db:
            ledger.db.execute(
                """INSERT INTO artifacts(sha256,path,size_bytes,media_type,
                       source_system,received_at) VALUES(?,?,?,?,?,?)""",
                ("cd" * 32, str(self.root / "missing.pdf"), 1,
                 "application/pdf", "test", "2026-01-01"),
            )
            ledger.db.execute(
                "INSERT INTO policy_candidates(id,pack_id,state) VALUES('pc','p','PENDING')"
            )
        bundle = self.root / "sync.zip"
        manifest = sync_pack.export_bundle(
            ledger, bundle, include_artifacts=True, include_packs=False,
        )
        self.assertFalse(any(e["path"].startswith("artifacts/") for e in manifest["files"]))
        self.assertEqual(sync_pack.bundle_files(bundle), sorted(
            sync_pack.bundle_files(bundle)))
        with self.assertRaises(FileNotFoundError):
            sync_pack.bundle_files(self.root / "nope.zip")

    def test_sync_valid_rows_and_reversal_no_rows_branches(self):
        ledger = Ledger(self.root / "valid.sqlite", device="V")
        self.addCleanup(ledger.close)
        base = {
            "event_id": "e", "device_id": "D", "seq": 1,
            "type": "ADJUSTMENT", "occurred_at": "2026-07-01",
            "recorded_at": "2026-07-01T00:00:00", "status": "POSTED",
            "payload_json": "[]", "payload_sha256": "x",
            "prev_hash": "GENESIS", "hash": "y",
        }
        self.assertTrue(sync_pack._valid_event_row(base))
        self.assertTrue(sync_pack._valid_event_row({**base, "payload_json": "not-json"}))
        draft = ledger.append_event("ADJUSTMENT", "2026-07-01", {"memo": "draft"},
                                    status="DRAFT")
        self.assertEqual(sync_pack._append_reversal_for_event(ledger, draft), "")
        self.assertEqual(sync_pack._append_reversal_for_event(ledger, "missing"), "")


if __name__ == "__main__":
    unittest.main()
