"""tests/test_sync_pack.py — M5 迁移包与双向同步（规范 §6 六条验收）。

覆盖：整包导出/校验/导入、改一字节即拒、两设备事件并集、导入两次幂等、
增量包只带新事件、冲突落队列 + 人工二选一、同步协议 ack/不丢事件。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

import sync_pack
from finance_store import FinanceDataStore
from ledger import Ledger
from migrate_v1_v2 import migrate
from tax_rules import seed_builtin_rules


def build_v1(root: Path) -> Path:
    """与 test_migration_v1_v2 同构的 v1 数据目录。"""
    v1_dir = root / "v1"
    store = FinanceDataStore(v1_dir, "enterprise", "小企业会计", "小企业会计准则")
    store.upsert_opening_balance({"period": "2026-01", "subject": "1002 银行存款",
                                  "subject_code": "1002", "debit_balance": 2000.0,
                                  "credit_balance": 0.0})
    store.upsert_opening_balance({"period": "2026-01", "subject": "3001 实收资本",
                                  "subject_code": "3001", "debit_balance": 0.0,
                                  "credit_balance": 2000.0})
    for no, date, lines in (
        ("202601-0001", "2026-01-05",
         [{"subject": "1002 银行存款", "subject_code": "1002", "debit": 100.0,
           "credit": 0.0, "description": "收款", "source": "manual"},
          {"subject": "5001 主营业务收入", "subject_code": "5001", "debit": 0.0,
           "credit": 100.0, "description": "收款", "source": "manual"}]),
        ("202601-0002", "2026-01-25",
         [{"subject": "5602 管理费用", "subject_code": "5602", "debit": 50.0,
           "credit": 0.0, "description": "工资", "source": "payroll"},
          {"subject": "2211 应付职工薪酬", "subject_code": "2211", "debit": 0.0,
           "credit": 50.0, "description": "工资", "source": "payroll"}]),
    ):
        store.add_voucher_lines(lines, voucher_no=no, voucher_date=date)
    return v1_dir


class SyncPackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.v1 = build_v1(self.root)
        self.led_a = Ledger(self.root / "a.db", device="DEV-A")
        self.led_b = Ledger(self.root / "b.db", device="DEV-B")
        migrate(self.v1, self.root / "a.db", device="DEV-A")
        self.bundle = self.root / "bundle.zip"
        self.manifest = sync_pack.export_bundle(self.led_a, self.bundle, note="单测整包")

    def tearDown(self):
        for led in (self.led_a, self.led_b):
            try:
                led.close()
            except Exception:
                pass
        self.tmp.cleanup()

    # ---------- 1 导出与校验 ----------
    def test_export_manifest_fields(self):
        m = self.manifest
        self.assertEqual(m["kind"], "full")
        self.assertEqual(m["device_id"], "DEV-A")
        self.assertGreater(m["event_count"], 0)
        self.assertTrue(m["bundle_id"].startswith("bundle-"))
        self.assertTrue(m["schema_version"])
        names = {e["path"] for e in m["files"]}
        self.assertIn(sync_pack.EVENTS_FILE, names)
        self.assertIn(sync_pack.SNAPSHOT, names)

    def test_bundle_layout(self):
        with zipfile.ZipFile(self.bundle) as zf:
            names = set(zf.namelist())
        self.assertIn(sync_pack.MANIFEST, names)
        self.assertIn(sync_pack.SNAPSHOT, names)
        self.assertIn(sync_pack.EVENTS_FILE, names)
        self.assertIn(sync_pack.SIGNATURE, names)

    def test_verify_clean_bundle(self):
        self.assertEqual(sync_pack.verify_bundle(self.bundle), [])

    def test_verify_tamper_one_byte_rejected(self):
        with zipfile.ZipFile(self.bundle) as zf:
            names = zf.namelist()
        target = sync_pack.EVENTS_FILE
        with zipfile.ZipFile(self.bundle) as zf:
            body = zf.read(target)
        tampered = body[:-1] + bytes([body[-1] ^ 0x01])
        out = self.root / "tampered.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                if name == target:
                    zf.writestr(name, tampered)
                else:
                    zf.writestr(name, zipfile.ZipFile(self.bundle).read(name))
        errors = sync_pack.verify_bundle(out)
        self.assertTrue(any("sha256 不符" in e for e in errors), errors)

    def test_verify_missing_file_rejected(self):
        with zipfile.ZipFile(self.bundle) as zf:
            names = zf.namelist()
        out = self.root / "partial.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                if name != sync_pack.SNAPSHOT:
                    zf.writestr(name, zipfile.ZipFile(self.bundle).read(name))
        errors = sync_pack.verify_bundle(out)
        self.assertTrue(errors)

    def test_read_manifest_matches_file(self):
        self.assertEqual(sync_pack.read_manifest(self.bundle), self.manifest)

    def test_missing_bundle(self):
        self.assertTrue(sync_pack.verify_bundle(self.root / "nope.zip"))

    # ---------- 2 事件日志 ----------
    def test_event_rows_sorted_and_complete(self):
        rows = sync_pack.event_rows(self.led_a)
        self.assertEqual(len(rows), self.manifest["event_count"])
        keys = set(rows[0])
        for col in ("event_id", "device_id", "seq", "type", "occurred_at",
                    "payload_json", "payload_sha256", "prev_hash", "hash"):
            self.assertIn(col, keys)
        self.assertEqual(rows, sorted(rows, key=lambda r: (r["device_id"], r["seq"])))

    def test_event_rows_incremental(self):
        last = max(r["seq"] for r in sync_pack.event_rows(self.led_a, device="DEV-A"))
        inc = sync_pack.event_rows(self.led_a, since_seq=last)
        self.assertEqual(len(inc), 0)
        inc2 = sync_pack.event_rows(self.led_a, since_seq=last - 1)
        self.assertEqual(len(inc2), 1)

    def test_incremental_bundle_only_new_events(self):
        rows = sync_pack.event_rows(self.led_a)
        cut = rows[len(rows) // 2]["seq"]
        inc_path = self.root / "inc.zip"
        m = sync_pack.export_bundle(self.led_a, inc_path, since_seq=cut, note="增量")
        self.assertEqual(m["kind"], "incremental")
        self.assertEqual(m["event_count"], len(rows) - sum(1 for r in rows if r["seq"] <= cut))
        self.assertEqual(sync_pack.verify_bundle(inc_path), [])

    def test_export_events_jsonl_roundtrip(self):
        with zipfile.ZipFile(self.bundle) as zf:
            text = zf.read(sync_pack.EVENTS_FILE).decode("utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        self.assertEqual(len(rows), self.manifest["event_count"])
        self.assertEqual(rows[0]["device_id"], "DEV-A")

    # ---------- 3 导入 ----------
    def test_import_into_empty_ledger(self):
        out = sync_pack.import_bundle(self.led_b, self.bundle)
        self.assertEqual(out["violations"], [])
        self.assertEqual(out["merged"]["added"], self.manifest["event_count"])
        self.assertEqual(out["merged"]["skipped"], 0)
        count = self.led_b.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(count, self.manifest["event_count"])

    def test_import_twice_idempotent(self):
        first = sync_pack.import_bundle(self.led_b, self.bundle)
        second = sync_pack.import_bundle(self.led_b, self.bundle)
        self.assertEqual(second["merged"]["added"], 0)
        self.assertEqual(second["merged"]["skipped"], first["merged"]["added"])
        self.assertEqual(second["violations"], [])

    def test_import_preserves_device_and_hash_chain(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        for row in self.led_b.db.execute(
                "SELECT device_id, hash, prev_hash FROM events ORDER BY device_id, seq"):
            self.assertEqual(row["device_id"], "DEV-A")
            self.assertTrue(row["hash"])
        # 链首为空、后续接前一条
        hashes = [r["hash"] for r in self.led_b.db.execute(
            "SELECT hash FROM events WHERE device_id='DEV-A' ORDER BY seq")]
        prevs = [r["prev_hash"] for r in self.led_b.db.execute(
            "SELECT prev_hash FROM events WHERE device_id='DEV-A' ORDER BY seq")]
        self.assertIn(prevs[0], ("", "GENESIS"))
        self.assertEqual(prevs[1:], hashes[:-1])

    def test_import_writes_migration_log(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        log = sync_pack.migration_log(self.led_b)
        self.assertEqual(len(log), 1)
        result = json.loads(log[0]["result"])
        self.assertEqual(result["bundle_id"], self.manifest["bundle_id"])
        self.assertEqual(result["kind"], "full")

    def test_import_vouchers_and_balances_replay(self):
        before = self.led_b.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0]
        out = sync_pack.import_bundle(self.led_b, self.bundle)
        after = self.led_b.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0]
        self.assertGreater(after, before)
        self.assertGreater(out["balances"]["rows"], 0)
        d, c = self.led_b.db.execute(
            """SELECT SUM(CASE WHEN side='D' THEN amount_minor ELSE 0 END),
                      SUM(CASE WHEN side='C' THEN amount_minor ELSE 0 END)
               FROM postings""").fetchone()
        self.assertEqual(d, c)
        self.assertEqual(d, self.led_a.db.execute(
            """SELECT SUM(CASE WHEN side='D' THEN amount_minor ELSE 0 END)
               FROM postings""").fetchone()[0])

    def test_import_reports_invariants(self):
        out = sync_pack.import_bundle(self.led_b, self.bundle)
        self.assertEqual(out["violations"], [])

    def test_import_conflict_on_changed_payload(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps(
            {"template": target["type"], "params": {"amount": "999.99"},
             "legs": [], "occurred_at": target["occurred_at"]}, ensure_ascii=False)
        target["payload_sha256"] = "f" * 64
        res = sync_pack.merge_events(self.led_b, [target], replay=False)
        self.assertEqual(res["conflicts"], 1)
        self.assertEqual(res["added"], 0)
        open_c = sync_pack.conflicts(self.led_b)
        self.assertEqual(len(open_c), 1)
        self.assertEqual(open_c[0]["kind"], sync_pack.CONFLICT_PAYLOAD)

    def test_import_bad_bundle_raises(self):
        with zipfile.ZipFile(self.bundle) as zf:
            names = zf.namelist()
        out = self.root / "broken.zip"
        with zipfile.ZipFile(out, "w") as zf:
            for name in names:
                zf.writestr(name, zipfile.ZipFile(self.bundle).read(name))
        # 破坏 manifest 里的一个 sha
        m = sync_pack.read_manifest(out)
        m["files"][0]["sha256"] = "0" * 64
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(sync_pack.MANIFEST, json.dumps(m, ensure_ascii=False, indent=1,
                                                       sort_keys=True))
            for name in names:
                if name != sync_pack.MANIFEST:
                    zf.writestr(name, zipfile.ZipFile(self.bundle).read(name))
        with self.assertRaises(ValueError):
            sync_pack.import_bundle(self.led_b, out)

    # ---------- 4 两设备同步 ----------
    def test_two_devices_event_union(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        b_only = sync_pack.export_bundle(self.led_b, self.root / "b.zip")
        # B 上再录一笔（DEV-B 事件）
        from events import EventEngine
        eng = EventEngine(self.led_b)
        eng.post("BANK_RECEIPT", {"date": "2026-02-03", "amount": "1000.00",
                                  "counterparty": "丙方", "note": "单测"}, occurred_at="2026-02-03")
        res = sync_pack.apply_sync(self.led_a,
                                   sync_pack.sync_payload(self.led_b, device_id="DEV-B"))
        self.assertGreaterEqual(res["added"], 1)
        devices = {r["device_id"] for r in
                   sync_pack.event_rows(self.led_a)}
        self.assertEqual(devices, {"DEV-A", "DEV-B"})
        self.assertGreaterEqual(b_only["event_count"], self.manifest["event_count"])

    def test_sync_payload_shape(self):
        payload = sync_pack.sync_payload(self.led_a, device_id="DEV-A")
        self.assertEqual(payload["device_id"], "DEV-A")
        self.assertEqual(payload["since_seq"], 0)
        self.assertGreater(payload["ack_seq"], 0)
        self.assertEqual(len(payload["events"]), self.manifest["event_count"])
        self.assertIn("pack_applied", payload)

    def test_sync_roundtrip_idempotent(self):
        payload = sync_pack.sync_payload(self.led_a, device_id="DEV-A")
        first = sync_pack.apply_sync(self.led_b, payload)
        second = sync_pack.apply_sync(self.led_b, payload)
        self.assertGreater(first["added"], 0)
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["skipped"], first["added"])
        self.assertEqual(second["violations"], [])

    def test_sync_incremental_no_lost_events(self):
        payload = sync_pack.sync_payload(self.led_a, device_id="DEV-A")
        sync_pack.apply_sync(self.led_b, payload)
        # A 上再来一笔 → 增量
        from events import EventEngine
        EventEngine(self.led_a).post(
            "BANK_RECEIPT", {"date": "2026-02-09", "amount": "888.88",
                             "counterparty": "丁方", "note": "单测"}, occurred_at="2026-02-09")
        inc = sync_pack.sync_payload(self.led_a, device_id="DEV-A",
                                     since_seq=payload["ack_seq"])
        self.assertEqual(len(inc["events"]), 1)
        res = sync_pack.apply_sync(self.led_b, inc)
        self.assertEqual(res["added"], 1)
        total_a = self.led_a.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        total_b = self.led_b.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(total_a, total_b)

    def test_sync_ack_monotonic(self):
        p1 = sync_pack.sync_payload(self.led_a, device_id="DEV-A")
        p2 = sync_pack.sync_payload(self.led_a, device_id="DEV-A",
                                    since_seq=p1["ack_seq"])
        self.assertGreaterEqual(p2["ack_seq"], p1["ack_seq"])
        self.assertLess(len(p2["events"]), len(p1["events"]))

    # ---------- 5 冲突人工二选一 ----------
    def test_resolve_conflict_local(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps({"template": target["type"],
                                             "params": {"amount": "1.00"}},
                                            ensure_ascii=False)
        target["payload_sha256"] = "e" * 64
        sync_pack.merge_events(self.led_b, [target], replay=False)
        cid = sync_pack.conflicts(self.led_b)[0]["conflict_id"]
        out = sync_pack.resolve_conflict(self.led_b, cid, "LOCAL", by="王秉钦")
        self.assertEqual(out["choice"], "LOCAL")
        self.assertIsNone(out["replayed"])
        self.assertEqual(sync_pack.conflicts(self.led_b), [])

    def test_resolve_conflict_remote_replays(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        remote_ledger = Ledger(
            self.root / "remote-conflict.db", device="DEV-A"
        )
        try:
            remote_ledger.append_event_idempotent(
                target["event_id"],
                target["type"],
                target["occurred_at"],
                {
                    "template": "BANK_RECEIPT",
                    "params": {
                        "date": "2026-03-01",
                        "amount": "77.77",
                        "note": "远端",
                        "counterparty": "戊方",
                    },
                    "legs": [],
                    "occurred_at": "2026-03-01",
                },
                status="POSTED",
                device="DEV-A",
            )
            target = dict(sync_pack.event_rows(remote_ledger)[0])
        finally:
            remote_ledger.close()
        res = sync_pack.merge_events(self.led_b, [target], replay=False)
        self.assertEqual(res["conflicts"], 1)
        cid = sync_pack.conflicts(self.led_b)[0]["conflict_id"]
        out = sync_pack.resolve_conflict(self.led_b, cid, "REMOTE", by="王秉钦")
        self.assertIsNotNone(out["replayed"])
        self.assertTrue(out["replayed"]["voucher_no"].startswith("V-"))
        self.assertEqual(sync_pack.conflicts(self.led_b), [])
        self.assertEqual(self.led_b.invariants(), [])

    def test_resolve_conflict_ignore(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        target["payload_sha256"] = "c" * 64
        sync_pack.merge_events(self.led_b, [target], replay=False)
        cid = sync_pack.conflicts(self.led_b)[0]["conflict_id"]
        out = sync_pack.resolve_conflict(self.led_b, cid, "IGNORE", by="王秉钦")
        self.assertEqual(out["choice"], "IGNORE")
        self.assertEqual(sync_pack.conflicts(self.led_b, state="OPEN"), [])
        self.assertEqual(len(sync_pack.conflicts(self.led_b, state=None)), 1)

    def test_resolve_conflict_bad_choice(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        target["payload_sha256"] = "b" * 64
        sync_pack.merge_events(self.led_b, [target], replay=False)
        cid = sync_pack.conflicts(self.led_b)[0]["conflict_id"]
        with self.assertRaises(ValueError):
            sync_pack.resolve_conflict(self.led_b, cid, "MAYBE")
        with self.assertRaises(KeyError):
            sync_pack.resolve_conflict(self.led_b, "SC-nope", "LOCAL")

    def test_resolve_twice_rejected(self):
        sync_pack.import_bundle(self.led_b, self.bundle)
        rows = sync_pack.event_rows(self.led_a)
        target = dict(rows[-1])
        target["payload_sha256"] = "a" * 64
        sync_pack.merge_events(self.led_b, [target], replay=False)
        cid = sync_pack.conflicts(self.led_b)[0]["conflict_id"]
        sync_pack.resolve_conflict(self.led_b, cid, "LOCAL")
        with self.assertRaises(ValueError):
            sync_pack.resolve_conflict(self.led_b, cid, "LOCAL")

    def test_seq_conflict_remote_rekeys_and_imports_event(self):
        left = Ledger(self.root / "same-device-left.db", device="event-center")
        right = Ledger(self.root / "same-device-right.db", device="event-center")
        try:
            left.append_event(
                "ADJUSTMENT", "2026-03-01",
                {"alloc_total_minor": 100,
                 "lines": [
                     {"line_no": 1, "account_code": "1002", "side": "D",
                      "amount_minor": 100},
                     {"line_no": 2, "account_code": "5001", "side": "C",
                      "amount_minor": 100},
                 ]},
                status="DRAFT",
            )
            remote_id = right.append_event(
                "ADJUSTMENT", "2026-03-02",
                {"alloc_total_minor": 200,
                 "lines": [
                     {"line_no": 1, "account_code": "1002", "side": "D",
                      "amount_minor": 200},
                     {"line_no": 2, "account_code": "5001", "side": "C",
                      "amount_minor": 200},
                 ]},
                status="DRAFT",
            )
            rows = sync_pack.event_rows(right)
            merged = sync_pack.merge_events(left, rows, replay=False)
            self.assertEqual(merged["conflicts"], 1)
            cid = sync_pack.conflicts(left)[0]["conflict_id"]

            out = sync_pack.resolve_conflict(left, cid, "REMOTE", by="reviewer")

            self.assertIsNotNone(out["replayed"])
            self.assertEqual(
                left.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                2,
            )
            rehomed = left.event(remote_id)
            self.assertTrue(rehomed)
            self.assertNotEqual(rehomed["device_id"], "event-center")
            self.assertEqual(left.invariants(), [])
        finally:
            left.close()
            right.close()

    # ---------- 6 迁移包携带政策包 ----------
    def test_pack_carried_and_imported(self):
        from policy_pack import PolicyPackStore
        store = PolicyPackStore(self.led_a)
        pack_id = "pack-sync-test"
        cand = store.propose(
            {"pack_id": pack_id, "version": "sync.1", "issued_at": "2026-12-15",
             "effective_from": "2027-01-01",
             "basis": [{"doc_no": "税总公告2026年第9号", "title": "同步测试",
                        "date": "2026-12-01"}],
             "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                        "body": {"rate": "1/100", "note": "同步包税率"}}]},
            source="unit-test")
        store.confirm(cand["id"] if isinstance(cand, dict) else cand, by="王秉钦")
        m = sync_pack.export_bundle(self.led_a, self.root / "withpack.zip")
        self.assertTrue(any(e["path"].startswith("packs/") for e in m["files"]))
        out = sync_pack.import_bundle(self.led_b, self.root / "withpack.zip")
        self.assertEqual(out["packs_imported"], 1)
        row = self.led_b.db.execute(
            "SELECT status, source FROM policy_packs WHERE pack_id=?",
            (pack_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "IMPORTED")
        # 同包重复导入幂等
        again = sync_pack.import_bundle(self.led_b, self.root / "withpack.zip")
        self.assertEqual(again["packs_imported"], 0)

    def test_pack_conflict_different_sha(self):
        from policy_pack import PolicyPackStore
        for led, rate in ((self.led_a, "1/100"), (self.led_b, "3/100")):
            seed_builtin_rules(led, {"tax": {
                "vat_rate": 0.03, "surcharge_rate": 0.06, "cit_rate": 0.05,
                "vat_monthly_exemption_threshold": 100000,
                "vat_quarterly_exemption_threshold": 300000,
                "vat_filing_frequency": "按季",
            }})
            store = PolicyPackStore(led)
            cand = store.propose(
                {"pack_id": "pack-same-id", "version": "v1", "issued_at": "2026-12-15",
                 "effective_from": "2027-01-01",
                 "basis": [{"doc_no": "文号A", "title": "同 id 不同内容",
                            "date": "2026-12-01"}],
                 "rules": [{"rule_id": "vat-levy", "kind": "TAX_RATE",
                            "body": {"rate": rate}}]}, source="unit-test")
            store.confirm(cand["id"] if isinstance(cand, dict) else cand, by="王秉钦")
        sync_pack.export_bundle(self.led_a, self.root / "pa.zip")
        sync_pack.import_bundle(self.led_b, self.bundle)
        out = sync_pack.import_bundle(self.led_b, self.root / "pa.zip")
        self.assertEqual(out["packs_imported"], 0)
        kinds = [c["kind"] for c in sync_pack.conflicts(self.led_b)]
        self.assertIn(sync_pack.CONFLICT_PACK, kinds)

    # ---------- 7 无 GUI 依赖 ----------
    def test_cli_status_and_export(self):
        rc = sync_pack.main([str(self.root / "a.db"), "--device", "DEV-A"])
        self.assertEqual(rc, 0)
        out = self.root / "cli.zip"
        rc = sync_pack.main([str(self.root / "a.db"), "--device", "DEV-A",
                             "--export", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(sync_pack.verify_bundle(out), [])

    def test_import_no_replay(self):
        out = sync_pack.import_bundle(self.led_b, self.bundle, replay=False)
        self.assertEqual(out["merged"]["replayed"], 0)
        self.assertGreater(out["merged"]["added"], 0)
        self.assertEqual(self.led_b.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0], 0)

    def test_new_remote_event_with_tampered_hash_is_quarantined(self):
        row = dict(sync_pack.event_rows(self.led_a)[0])
        payload = json.loads(row["payload_json"])
        payload["tampered"] = True
        row["payload_json"] = json.dumps(
            payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        )
        result = sync_pack.merge_events(self.led_b, [row], replay=False)
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(
            self.led_b.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            0,
        )
        conflict = sync_pack.conflicts(self.led_b)[0]
        self.assertEqual(conflict["kind"], sync_pack.CONFLICT_EVENT_HASH)


    # ---------- 8 单据跨设备合并（M6.4） ----------
    def _doc_count(self, led):
        return led.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    def test_merge_documents_imports(self):
        out = sync_pack.import_bundle(self.led_b, self.bundle, merge_documents=True)
        self.assertGreaterEqual(out["documents"]["documents"], 1)
        self.assertGreater(self._doc_count(self.led_b), 0)
        self.assertEqual(out["violations"], [])

    def test_merge_documents_idempotent(self):
        first = sync_pack.import_bundle(self.led_b, self.bundle, merge_documents=True)
        count = self._doc_count(self.led_b)
        second = sync_pack.import_bundle(self.led_b, self.bundle, merge_documents=True)
        self.assertGreaterEqual(first["documents"]["documents"], 1)
        self.assertEqual(second["documents"]["documents"], 0)
        self.assertGreater(second["documents"]["skipped"], 0)
        self.assertEqual(self._doc_count(self.led_b), count)

    def test_merge_documents_off_by_default(self):
        out = sync_pack.import_bundle(self.led_b, self.bundle)
        self.assertEqual(out["documents"], {"artifacts": 0, "documents": 0,
                                            "skipped": 0})
        self.assertEqual(self._doc_count(self.led_b), 0)

    def test_merge_documents_same_key_no_duplicate(self):
        # A 自己再导一次自己的包 → 同 doc_id / 同 (doc_type, doc_key) 不重复
        out = sync_pack.import_bundle(self.led_a, self.bundle, merge_documents=True)
        self.assertEqual(out["documents"]["documents"], 0)
        self.assertGreater(out["documents"]["skipped"], 0)

    def test_merge_documents_cli_flag(self):
        rc = sync_pack.main([str(self.root / "b.db"), "--device", "DEV-B",
                             "--import", str(self.bundle), "--merge-documents"])
        self.assertEqual(rc, 0)
        self.assertGreater(self._doc_count(self.led_b), 0)


if __name__ == "__main__":
    unittest.main()
