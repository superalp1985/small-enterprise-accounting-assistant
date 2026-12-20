"""M8 expanded v2-scope coverage for cloud updates and runtime bridge."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cloud_updates as cu
import ledger_bridge as lb
from ledger import Ledger


class FakeResponse:
    def __init__(self, body: dict):
        self.body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


class CloudUpdateHelperDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = Ledger(self.root / "ledger.sqlite", device="C")
        self.addCleanup(self.ledger.close)

    def test_dates_urls_evidence_and_vocab_snapshot_edges(self):
        self.assertEqual(cu._date(""), "")
        self.assertFalse(cu._official_url("https://[::1"))
        self.assertEqual(cu._normalize_terms(None), [])
        errors = cu._validate_evidence([{}], require_change_file=True)
        for field in ("doc_no", "title", "date", "source_url"):
            self.assertTrue(any(field in item for item in errors))
        self.assertEqual(cu._vocab_records({"accounts": [{"id": "1"}, None]}),
                         [{"id": "1"}])
        self.assertEqual(cu._vocab_records({"科目": [{"id": "2"}]}),
                         [{"id": "2"}])
        self.assertEqual(cu._compact_vocab_snapshot(None), [])
        bad = self.root / "bad.json"
        bad.write_text("{bad", encoding="utf-8")
        self.assertEqual(cu._compact_vocab_snapshot(bad), [])

    def test_snapshot_errors_and_malformed_rule_payload(self):
        class BrokenDb:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("broken")

        broken = SimpleNamespace(db=BrokenDb())
        with self.assertRaisesRegex(cu.CloudUpdateError, "法规快照"):
            cu._legal_snapshot(broken)
        with self.assertRaisesRegex(cu.CloudUpdateError, "政策规则快照"):
            cu._policy_snapshot(broken)

        with self.ledger.db:
            self.ledger.db.execute(
                "INSERT INTO rules(rule_id,version,kind,effective_from,status,"
                "body_json,pack_id) VALUES(?,?,?,?,?,?,?)",
                ("bad-rule", 1, "vat", "2026-01-01", "ACTIVE", "{broken", None),
            )
        snapshot = cu._policy_snapshot(self.ledger)
        self.assertEqual(next(row for row in snapshot
                              if row["rule_id"] == "bad-rule")["body"], {})

    def test_chat_json_transport_and_decode_errors(self):
        payload = {"model": "m", "messages": []}
        with patch.object(cu.urllib.request, "urlopen",
                          side_effect=RuntimeError("socket lost")):
            with self.assertRaisesRegex(cu.CloudUpdateError, "请求失败"):
                cu._chat_json(payload, base_url="http://x", api_key="")
        with patch.object(cu.urllib.request, "urlopen", return_value=FakeResponse({
            "choices": [{"message": {"content": "{broken}"}}],
        })):
            with self.assertRaisesRegex(cu.CloudUpdateError, "JSON 解析失败"):
                cu._chat_json(payload, base_url="http://x", api_key="")
        with patch.object(cu.urllib.request, "urlopen", return_value=FakeResponse({
            "choices": [{"message": {"content": '{"ok":true}'}}],
            "model": "m",
        })):
            out = cu._chat_json(payload, base_url="http://x", api_key="key")
        self.assertEqual(out["json"], {"ok": True})
        self.assertEqual(out["model"], "m")

    def test_no_store_and_policy_error_paths(self):
        with self.assertRaisesRegex(cu.CloudUpdateError, "未知建议类型"):
            cu.request_cloud_suggestion("unknown")
        with patch.object(cu, "request_policy_candidate",
                          return_value={"error": "offline"}):
            with self.assertRaisesRegex(cu.CloudUpdateError, "offline"):
                cu.request_cloud_suggestion("policy", source_text="政策")
        self.assertEqual(cu.sync_tax_settings_projection(self.ledger, None), {})
        self.assertEqual(cu.refresh_scheduled_policy_settings(self.ledger, None), {})
        self.assertEqual(cu.reconcile_pending_policy_settings(self.ledger, None), {})
        cu.remember_policy_settings_baseline(self.ledger, None)
        with self.assertRaisesRegex(cu.CloudUpdateError, "未知建议类型"):
            cu.create_candidate(None, "unknown")

    def test_schedule_refresh_and_pending_settings_edges(self):
        cu._schedule_policy_settings_refresh(
            self.ledger, on="2026-01-01", commit=False,
        )
        self.ledger.db.rollback()
        with self.ledger.db:
            self.ledger.db.execute(
                "INSERT INTO rules(rule_id,version,kind,effective_from,"
                "effective_to,status,body_json,pack_id) VALUES(?,?,?,?,?,?,?,?)",
                ("future", 1, "vat", "2027-01-01", "2028-01-01",
                 "ACTIVE", "{}", None),
            )
        cu._schedule_policy_settings_refresh(self.ledger, on="2026-01-01")
        refresh = self.ledger.db.execute(
            "SELECT value FROM schema_meta "
            "WHERE key='policy_settings_refresh_on'"
        ).fetchone()["value"]
        self.assertEqual(refresh, "2027-01-01")

        self.ledger.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(cu.CloudUpdateError, "commit=False"):
                cu._schedule_policy_settings_refresh(self.ledger)
            with self.assertRaisesRegex(cu.CloudUpdateError, "未提交事务"):
                cu.refresh_scheduled_policy_settings(
                    self.ledger, SimpleNamespace()
                )
            with self.assertRaisesRegex(cu.CloudUpdateError, "未提交事务"):
                cu.reconcile_pending_policy_settings(
                    self.ledger, SimpleNamespace()
                )
        finally:
            self.ledger.db.rollback()

        raw = sqlite3.connect(":memory:")
        self.addCleanup(raw.close)
        raw.row_factory = sqlite3.Row
        raw.execute("CREATE TABLE cloud_update_candidates("
                    "id TEXT,state TEXT,result_json TEXT)")
        raw.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)")
        raw.execute(
            "INSERT INTO cloud_update_candidates VALUES(?,?,?)",
            ("c1", "APPLIED", "{broken"),
        )
        raw.commit()
        fake_ledger = SimpleNamespace(db=raw)
        self.assertFalse(cu.has_pending_candidate_settings(fake_ledger))
        self.assertEqual(
            cu.reconcile_pending_policy_settings(
                fake_ledger, SimpleNamespace()
            ),
            {},
        )

        class BrokenDb:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("missing table")

        self.assertFalse(cu.has_pending_candidate_settings(
            SimpleNamespace(db=BrokenDb())
        ))


class LedgerBridgeHelperDepthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = Ledger(self.root / "bridge.sqlite", device="B")
        self.addCleanup(self.ledger.close)

    def test_migration_marker_detection_and_line_helpers(self):
        self.assertFalse(lb._has_complete_v1_migration(self.ledger))
        with self.ledger.db:
            self.ledger.db.execute(
                "INSERT INTO migration_log(id,run_at,result) VALUES(?,?,?)",
                ("bad-json", "2026-01-01", "{broken"),
            )
            self.ledger.db.execute(
                "INSERT INTO migration_log(id,run_at,result) VALUES(?,?,?)",
                ("not-object", "2026-01-01", "[]"),
            )
        self.assertFalse(lb._has_complete_v1_migration(self.ledger))
        with self.ledger.db:
            self.ledger.db.execute(
                "INSERT INTO migration_log(id,run_at,result) VALUES(?,?,?)",
                ("complete", "2026-01-01",
                 json.dumps({"migration_kind": "v1_initial_complete"})),
            )
        self.assertTrue(lb._has_complete_v1_migration(self.ledger))

        legacy = Ledger(self.root / "legacy.sqlite", device="L")
        self.addCleanup(legacy.close)
        with legacy.db:
            legacy.db.execute(
                "INSERT INTO migration_log(id,run_at,result) VALUES(?,?,?)",
                ("legacy", "2026-01-01",
                 json.dumps({"events": 1, "vouchers": 1,
                             "source_types": {}})),
            )
        self.assertTrue(lb._has_complete_v1_migration(legacy))

        self.assertEqual(lb._account_code({"subject": "1002 银行存款"}),
                         "1002")
        self.assertEqual(lb._minor("1.23"), 123)
        self.assertTrue(lb._doc_id("SETTINGS", "settings").startswith("runtime-"))
        with self.assertRaisesRegex(Exception, "同时有值"):
            lb._voucher_line({"debit": 1, "credit": 1})

    def test_snapshot_and_net_map_static_helpers(self):
        row = lb.LedgerBridge._normalize_snapshot_line({
            "debit": "1.23", "credit": 0, "subject": "1002 银行存款",
        })
        self.assertEqual(row["side"], "D")
        self.assertEqual(row["amount_minor"], 123)
        self.assertEqual(row["account_code"], "1002")
        reverse = lb.LedgerBridge._reverse_lines([row], "冲回")
        self.assertEqual(reverse[0]["side"], "C")
        self.assertEqual(
            lb.LedgerBridge._net_map([
                {"debit": "2.00", "subject": "1002 银行存款"},
                {"credit": "0.50", "subject": "1002 银行存款"},
            ]),
            {"1002": 150},
        )
        bridge = object.__new__(lb.LedgerBridge)
        bridge.ledger = self.ledger
        bridge._busy = True
        bridge.store = None
        self.assertFalse(bridge.sync_from_store())
        self.assertEqual(
            bridge._current_voucher_snapshot([]),
            {"posted": False, "date": "", "lines": []},
        )
        bridge._busy = False
        self.ledger.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(lb.LedgerError, "不能从未提交"):
                bridge.refresh_store()
        finally:
            self.ledger.db.rollback()
        bridge.refresh_store = lambda notify=False: False
        with self.assertRaisesRegex(lb.LedgerError, "待同步修改"):
            bridge.publish_ledger_change()


if __name__ == "__main__":
    unittest.main()
