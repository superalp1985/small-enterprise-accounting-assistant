"""tests/test_sync_server.py — M6 同步中枢：HTTP 路由、客户端、断网降级、云端候选。"""
from __future__ import annotations

import json
import io
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

import sync_pack as sp
import sync_server as ss
from events import EventEngine
from ledger import Ledger
from policy_cloud import build_candidate
from policy_pack import PolicyPackStore
from tax_rules import seed_builtin_rules

POLICY_TEXT = (
    "财政部 税务总局公告2023年第19号 《关于增值税小规模纳税人减免增值税政策的公告》\n"
    "2023年8月2日发布：增值税小规模纳税人适用3%征收率的应税销售收入，"
    "减按1%征收率征收增值税；执行至2027年12月31日。")

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


def post_receipt(led: Ledger, *, date: str, amount: str, who: str, note: str = "单测"):
    EventEngine(led).post("BANK_RECEIPT",
                          {"date": date, "amount": amount, "counterparty": who,
                           "note": note}, occurred_at=date)


class SyncServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = ss.HubStore(self.root / "hub.db")
        self.server = ss.serve(self.hub, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.led = Ledger(self.root / "dev.db", device="DEV-A")
        self.client = ss.SyncClient(self.led, self.base)
        self.other = Ledger(self.root / "dev-b.db", device="DEV-B")
        self.client_b = ss.SyncClient(self.other, self.base)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for led in (self.hub.ledger, self.led, self.other):
            try:
                led.close()
            except Exception:
                pass
        self.tmp.cleanup()

    # ---------- 健康与统计 ----------
    def test_health(self):
        health = self.client.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["device"], "HUB")
        self.assertTrue(health["schema_version"])
        self.assertEqual(health["invariants"], [])

    def test_bearer_token_rejects_missing_credentials_and_accepts_token(self):
        hub = ss.HubStore(self.root / "secure-hub.db")
        server = ss.serve(hub, port=0, auth_token="correct-horse")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            denied = ss.SyncClient(self.led, base, auth_token="wrong")
            with self.assertRaises(ss.SyncError):
                denied.health()
            allowed = ss.SyncClient(self.led, base, auth_token="correct-horse")
            self.assertTrue(allowed.health()["ok"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            hub.close()

    def test_non_loopback_hub_requires_explicit_token(self):
        hub = ss.HubStore(self.root / "unsafe-hub.db")
        try:
            with self.assertRaises(ValueError):
                ss.serve(hub, host="0.0.0.0", port=0, auth_token="")
        finally:
            hub.close()

    def test_health_route_alias(self):
        self.assertEqual(self.client.get("/health"), self.client.get("/"))

    def test_docs_route(self):
        docs = self.client.get("/docs")
        for route in ("/sync", "/events", "/packs", "/conflicts", "/bundle/export"):
            self.assertIn(route, docs["routes"])

    def test_unknown_route_404(self):
        with self.assertRaises(ss.SyncError):
            self.client.get("/nope")

    def test_bad_json_400(self):
        status, body, _ = self.client._request(
            "POST", "/sync", body=None, raw=b"{not json",
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertIn("JSON", body["error"])

    def test_missing_device_400(self):
        status, body, _ = self.client._request("POST", "/sync", body={"events": []})
        self.assertEqual(status, 400)
        self.assertIn("device_id", body["error"])

    # ---------- 推送 / 拉取 ----------
    def test_push_records_event_and_device(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        out = self.client.push()
        self.assertEqual(out["added"], 1)
        self.assertEqual(out["violations"], [])
        stats = self.client.health()
        self.assertEqual(stats["events"], 1)
        self.assertEqual([d["device_id"] for d in stats["devices"]], ["DEV-A"])

    def test_push_twice_idempotent(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        first = self.client.push()
        second = self.client.push()
        self.assertEqual(first["added"], 1)
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["skipped"], 1)

    def test_two_devices_union_on_hub(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        post_receipt(self.other, date="2026-02-04", amount="2000.00", who="丁方")
        self.client.push()
        self.client_b.push()
        stats = self.client.health()
        self.assertEqual(stats["events"], 2)
        self.assertEqual(sorted(d["device_id"] for d in stats["devices"]),
                         ["DEV-A", "DEV-B"])
        pulled = self.client.get("/events")
        self.assertEqual(pulled["count"], 2)
        self.assertEqual(sorted({e["device_id"] for e in pulled["events"]}),
                         ["DEV-A", "DEV-B"])

    def test_pull_incremental(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        self.client.push()
        full = self.client.get("/events")
        last = max(e["seq"] for e in full["events"] if e["device_id"] == "DEV-A")
        post_receipt(self.led, date="2026-02-09", amount="888.88", who="戊方")
        self.client.push()
        inc = self.client.get(f"/events?since={last}")
        self.assertEqual(inc["count"], 1)
        self.assertEqual(inc["events"][0]["device_id"], "DEV-A")

    def test_pull_and_merge_local(self):
        post_receipt(self.other, date="2026-02-04", amount="2000.00", who="丁方")
        self.client_b.push()
        out = self.client.pull_and_merge()
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["merged"]["added"], 1)
        self.assertEqual(out["merged"]["replayed"], 1)
        self.assertEqual(out["violations"], [])
        self.assertGreater(self.led.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0], 0)

    def test_ack_seq_monotonic(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        first = self.client.push()
        post_receipt(self.led, date="2026-02-05", amount="500.00", who="己方")
        second = self.client.push()
        self.assertGreater(second["ack_seq"], first["ack_seq"])

    # ---------- 迁移包 ----------
    def test_bundle_export_via_http(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        self.client.push()
        dest = self.root / "hub-bundle.zip"
        out = self.client.export_bundle(dest)
        self.assertTrue(dest.is_file())
        self.assertEqual(out["bytes"], dest.stat().st_size)
        self.assertTrue(out["bundle_id"].startswith("bundle-"))
        self.assertEqual(sp.verify_bundle(dest), [])

    def test_bundle_import_via_http(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        dest = self.root / "b.zip"
        sp.export_bundle(self.led, dest)
        out = self.client.import_bundle_remote(dest)
        self.assertEqual(out["merged"]["added"], 1)
        self.assertEqual(out["violations"], [])

    def test_bundle_import_empty_400(self):
        status, body, _ = self.client._request("POST", "/bundle/import", raw=b"")
        self.assertEqual(status, 400)
        self.assertIn("空迁移包", body["error"])

    def test_bundle_import_bad_zip_500(self):
        status, body, _ = self.client._request(
            "POST", "/bundle/import", raw=b"PK\x03\x04not a zip")
        self.assertEqual(status, 500)
        self.assertIn("error", body)

    # ---------- 冲突 ----------
    def _make_conflict_on_hub(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        self.client.push()
        rows = sp.event_rows(self.led)
        target = dict(rows[-1])
        remote = Ledger(self.root / "remote-http-conflict.db", device="DEV-A")
        try:
            remote.append_event_idempotent(
                target["event_id"], target["type"], target["occurred_at"],
                {
                    "template": "BANK_RECEIPT",
                    "params": {
                        "date": "2026-03-01", "amount": "66.66",
                        "note": "远端", "counterparty": "戊方",
                    },
                    "legs": [],
                    "occurred_at": "2026-03-01",
                },
                status="POSTED",
                device="DEV-A",
            )
            target = dict(sp.event_rows(remote)[0])
        finally:
            remote.close()
        sp.merge_events(self.hub.ledger, [target], replay=False)

    def test_conflicts_route(self):
        self._make_conflict_on_hub()
        items = self.client.conflicts()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], sp.CONFLICT_PAYLOAD)
        self.assertIn("payload", items[0]["remote"])
        self.assertIn("payload_sha256", items[0]["local"])

    def test_resolve_via_http(self):
        self._make_conflict_on_hub()
        cid = self.client.conflicts()[0]["conflict_id"]
        out = self.client.resolve(cid, "REMOTE", by="王秉钦")
        self.assertEqual(out["choice"], "REMOTE")
        self.assertIsNotNone(out["replayed"])
        self.assertEqual(self.client.conflicts(), [])
        self.assertEqual(self.hub.ledger.invariants(), [])

    def test_resolve_unknown_conflict_500(self):
        status, body, _ = self.client._request(
            "POST", "/conflicts/resolve",
            body={"conflict_id": "SC-nope", "choice": "LOCAL"})
        self.assertEqual(status, 500)
        self.assertIn("冲突不存在", body["error"])

    def test_resolve_missing_id_400(self):
        status, body, _ = self.client._request("POST", "/conflicts/resolve",
                                               body={"choice": "LOCAL"})
        self.assertEqual(status, 400)

    # ---------- 政策包 / 云端候选 ----------
    def test_policy_candidate_route_degraded(self):
        cloud = ss.cloud_candidate_factory(self.hub.ledger, use_llm=False)
        server = ss.serve(self.hub, port=0, cloud=cloud)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = ss.SyncClient(self.led,
                                   f"http://127.0.0.1:{server.server_address[1]}")
            out = client.policy_candidate(POLICY_TEXT, device="DEV-A")
            self.assertTrue(out["degraded"])
            self.assertEqual(out["errors"], [])
            self.assertEqual(out["pack"]["basis"][0]["doc_no"],
                             "财政部 税务总局公告2023年第19号")
            self.assertTrue(out["candidate_id"])
            row = self.hub.ledger.db.execute(
                "SELECT state FROM policy_candidates WHERE id=?",
                (out["candidate_id"],)).fetchone()
            self.assertEqual(row["state"], "PENDING")
            packs = client.packs()
            self.assertEqual(len(packs["candidates"]), 1)
            self.assertEqual(packs["packs"], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_policy_candidate_missing_text_400(self):
        cloud = ss.cloud_candidate_factory(self.hub.ledger, use_llm=False)
        server = ss.serve(self.hub, port=0, cloud=cloud)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = ss.SyncClient(self.led,
                                   f"http://127.0.0.1:{server.server_address[1]}")
            status, body, _ = client._request("POST", "/policy/candidate",
                                              body={"text": "  "})
            self.assertEqual(status, 400)
            self.assertIn("政策原文", body["error"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_policy_candidate_no_cloud_500(self):
        status, body, _ = self.client._request("POST", "/policy/candidate",
                                               body={"text": POLICY_TEXT})
        self.assertEqual(status, 500)
        self.assertIn("云端模型", body["error"])

    def test_candidate_confirm_apply_then_packs_route(self):
        seed_builtin_rules(self.hub.ledger, {"tax": {
            "vat_rate": 0.03, "surcharge_rate": 0.06, "cit_rate": 0.05,
            "vat_monthly_exemption_threshold": 100000,
            "vat_quarterly_exemption_threshold": 300000,
            "vat_filing_frequency": "按季",
        }})
        store = PolicyPackStore(self.hub.ledger)
        cand = build_candidate(POLICY_TEXT, llm=None, source="unit-test")
        cid = store.propose(cand["pack"], source="unit-test")
        cid = cid if isinstance(cid, str) else cid["id"]
        store.confirm(cid, by="王秉钦")
        packs = self.client.packs()
        self.assertEqual(len(packs["packs"]), 1)
        self.assertEqual(packs["packs"][0]["status"], "ACTIVE")
        self.assertEqual(len(packs["candidates"]), 1)

    # ---------- 断网降级 ----------
    def test_offline_push_falls_back_to_bundle(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        dead = ss.SyncClient(self.led, "http://127.0.0.1:1", timeout=1.0)
        out = dead.push_or_bundle(self.root / "off.zip")
        self.assertEqual(out["mode"], "offline-bundle")
        self.assertTrue((self.root / "off.zip").is_file())
        self.assertEqual(sp.verify_bundle(self.root / "off.zip"), [])

    def test_offline_pull_imports_bundle(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        bundle = self.root / "off.zip"
        sp.export_bundle(self.led, bundle)
        dead = ss.SyncClient(self.other, "http://127.0.0.1:1", timeout=1.0)
        out = dead.pull_or_bundle(bundle)
        self.assertEqual(out["mode"], "offline-bundle")
        self.assertEqual(out["merged"]["added"], 1)
        self.assertEqual(out["violations"], [])

    def test_online_then_offline_same_result(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        online = self.client.push()
        dead = ss.SyncClient(self.led, "http://127.0.0.1:1", timeout=1.0)
        offline = dead.push_or_bundle(self.root / "off2.zip")
        self.assertEqual(online["added"], 1)
        self.assertEqual(offline["events"], 1)
        self.assertEqual(offline["kind"], "full")

    # ---------- 中枢存储 ----------
    def test_hub_touch_monotonic(self):
        self.hub.touch("DEV-X", 5, 2, "10.0.0.1")
        self.hub.touch("DEV-X", 3, 1, "")
        row = self.hub.ledger.db.execute(
            "SELECT ack_seq, events, last_ip FROM hub_devices WHERE device_id='DEV-X'"
        ).fetchone()
        self.assertEqual(row["ack_seq"], 5)
        self.assertEqual(row["events"], 3)
        self.assertEqual(row["last_ip"], "10.0.0.1")

    def test_cli_main_covers_health_push_pull_bundle_and_stats(self):
        cli_db = self.root / "cli-device.db"
        led = Ledger(cli_db, device="DEV-CLI")
        post_receipt(led, date="2026-02-03", amount="1000.00", who="丙方")
        led.close()
        base_args = [
            str(cli_db), "--host", "127.0.0.1", "--port", str(self.port),
            "--device", "DEV-CLI",
        ]
        bundle = self.root / "cli-export.zip"
        import_target = self.root / "cli-bundle.zip"
        sp.export_bundle(self.led, import_target)
        calls = [
            base_args + ["--health"],
            base_args + ["--push", "--export", str(bundle)],
            base_args + ["--pull", "--bundle", str(bundle)],
            base_args + ["--export", str(bundle)],
            base_args + ["--import", str(import_target), "--merge-documents"],
            base_args + ["--conflicts"],
        ]
        for args in calls:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(ss.main(args), 0)
            self.assertTrue(output.getvalue().strip())
        # Local stats branch (no remote action flags).
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ss.main([str(cli_db)]), 0)
        self.assertIn("events", output.getvalue())

    def test_cli_resolve_branch_and_handler_content_type_error(self):
        self._make_conflict_on_hub()
        cid = self.client.conflicts()[0]["conflict_id"]
        output = io.StringIO()
        with redirect_stdout(output):
            code = ss.main([
                str(self.root / "cli-resolver.db"),
                "--host", "127.0.0.1", "--port", str(self.port),
                "--resolve", cid, "--choice", "LOCAL", "--by", "测试员",
            ])
        self.assertEqual(code, 0)
        self.assertIn("LOCAL", output.getvalue())
        status, body, _ = self.client._request(
            "POST", "/sync", raw=b"{}", headers={"Content-Type": "text/plain"}
        )
        self.assertEqual(status, 400)
        self.assertIn("Content-Type", body["error"])

    def test_hub_stats_invariants_clean(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        self.client.push()
        stats = self.hub.stats()
        self.assertEqual(stats["invariants"], [])
        self.assertEqual(stats["conflicts_open"], 0)

    def test_hub_store_creates_parent_dir(self):
        deep = self.root / "a" / "b" / "hub.db"
        store = ss.HubStore(deep)
        try:
            self.assertTrue(deep.is_file())
            self.assertEqual(store.stats()["events"], 0)
        finally:
            store.close()

    def test_hub_import_merges_documents(self):
        from migrate_v1_v2 import migrate
        from test_sync_pack import build_v1
        v1 = build_v1(self.root / "v1src")
        migrate(v1, self.root / "src.db", device="DEV-SRC")
        src = Ledger(self.root / "src.db", device="DEV-SRC")
        try:
            dest = self.root / "docs.zip"
            out_exp = sp.export_bundle(src, dest)
            self.assertGreaterEqual(int(out_exp["event_count"]), 1)
            self.assertEqual(sp.verify_bundle(dest), [])

            def doc_count():
                return self.hub.ledger.db.execute(
                    "SELECT COUNT(*) FROM documents").fetchone()[0]

            before = doc_count()
            out = self.client.import_bundle_remote(dest, merge_documents=True)
            self.assertGreaterEqual(int(out["documents"]["documents"]), 1)
            self.assertGreater(doc_count(), before)
            again = self.client.import_bundle_remote(dest, merge_documents=True)
            self.assertGreater(int(again["documents"]["skipped"]), 0)
            self.assertEqual(doc_count(), doc_count())
        finally:
            src.close()

    def test_hub_import_without_merge_keeps_documents_out(self):
        from migrate_v1_v2 import migrate
        from test_sync_pack import build_v1
        v1 = build_v1(self.root / "v1src2")
        migrate(v1, self.root / "src2.db", device="DEV-SRC2")
        src = Ledger(self.root / "src2.db", device="DEV-SRC2")
        try:
            dest = self.root / "docs2.zip"
            sp.export_bundle(src, dest)
            out = self.client.import_bundle_remote(dest)
            self.assertEqual(int(out["documents"]["documents"]), 0)
        finally:
            src.close()

    def test_zip_bundle_from_hub_is_readable(self):
        post_receipt(self.led, date="2026-02-03", amount="1000.00", who="丙方")
        self.client.push()
        dest = self.root / "z.zip"
        self.client.export_bundle(dest)
        with zipfile.ZipFile(dest) as zf:
            self.assertIn(sp.MANIFEST, zf.namelist())
            self.assertIn(sp.EVENTS_FILE, zf.namelist())


if __name__ == "__main__":
    unittest.main()
