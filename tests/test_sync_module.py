"""tests/test_sync_module.py — M6 同步面板的无 GUI 逻辑（模块级函数）。"""
from __future__ import annotations

import json
import tempfile
import threading
import types
import unittest
from pathlib import Path

from modules import sync_module as sm
import sync_pack as sp
import sync_server as ss
from events import EventEngine
from ledger import Ledger
from test_sync_pack import build_v1

POLICY_TEXT = (
    "财政部 税务总局公告2023年第19号 《关于增值税小规模纳税人减免增值税政策的公告》\n"
    "2023年8月2日发布：增值税小规模纳税人适用3%征收率的应税销售收入，"
    "减按1%征收率征收增值税；执行至2027年12月31日。")


def fake_store(data_dir: Path):
    return types.SimpleNamespace(data_dir=str(data_dir))


class SyncModuleLogicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.v1 = build_v1(self.root)              # 有单据的 v1 数据目录
        self.store = fake_store(self.v1)
        self.led, self.path = sm.open_ledger(self.store, device="DEV-T")
        EventEngine(self.led).post(
            "BANK_RECEIPT", {"date": "2026-02-03", "amount": "1000.00",
                             "counterparty": "丙方", "note": "面板"},
            occurred_at="2026-02-03")
        self.led.rebuild_balances()

    def tearDown(self):
        try:
            self.led.close()
        except Exception:
            pass
        self.tmp.cleanup()

    # ---------- 账本与摘要 ----------
    def test_ledger_path_convention(self):
        self.assertEqual(sm.ledger_path(self.store),
                         Path(self.store.data_dir) / "v2_ledger.db")
        self.assertEqual(self.path, Path(self.store.data_dir) / "v2_ledger.db")

    def test_open_ledger_creates_file(self):
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.led.device, "DEV-T")

    def test_open_ledger_migrates_empty(self):
        v1b = build_v1(self.root / "second")        # → second/v1
        store_b = fake_store(v1b)
        led_b, _ = sm.open_ledger(store_b, device="DEV-M")
        try:
            self.assertGreater(led_b.db.execute(
                "SELECT COUNT(*) FROM events").fetchone()[0], 0)
        finally:
            led_b.close()

    def test_summary(self):
        info = sm.summary(self.led)
        self.assertGreaterEqual(info["events"], 1)
        self.assertIn("DEV-T", info["devices"])
        self.assertEqual(info["conflicts_open"], 0)
        self.assertEqual(info["invariants"], [])
        self.assertEqual(info["path"], str(self.path))

    # ---------- 迁出 / 迁回 ----------
    def test_export_and_import_back(self):
        out = sm.export(self.led, self.root / "b.zip", note="单测迁出")
        self.assertTrue((self.root / "b.zip").is_file())
        self.assertGreaterEqual(out["events"], 1)
        self.assertEqual(out["verify"], [])

        other = Ledger(self.root / "other.db", device="DEV-O")
        try:
            back = sm.import_back(other, self.root / "b.zip")
            self.assertEqual(back["added"], out["events"])
            self.assertEqual(back["violations"], [])
            self.assertGreaterEqual(back["documents"]["documents"], 1)
        finally:
            other.close()

    def test_export_incremental(self):
        last = max(r["seq"] for r in sp.event_rows(self.led, device="DEV-T"))
        out = sm.export(self.led, self.root / "inc.zip", since_seq=last)
        self.assertEqual(out["kind"], "incremental")
        self.assertEqual(out["events"], 0)

    def test_import_back_without_merge_documents(self):
        other = Ledger(self.root / "other2.db", device="DEV-O2")
        try:
            sm.export(self.led, self.root / "c.zip")
            back = sm.import_back(other, self.root / "c.zip",
                                  merge_documents=False)
            self.assertEqual(back["documents"]["documents"], 0)
        finally:
            other.close()

    def test_import_back_bad_bundle_raises(self):
        import zipfile
        good = self.root / "good.zip"
        sm.export(self.led, good)
        broken = self.root / "broken.zip"
        with zipfile.ZipFile(good) as zf:
            names = zf.namelist()
            bodies = {n: zf.read(n) for n in names}
        with zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zf:
            for n in names:
                zf.writestr(n, bodies[n])
        with zipfile.ZipFile(broken) as zf:
            manifest = json.loads(zf.read(sp.MANIFEST).decode("utf-8"))
        manifest["files"][0]["sha256"] = "0" * 64
        with zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(sp.MANIFEST, json.dumps(manifest, ensure_ascii=False,
                                                indent=1, sort_keys=True))
            for n in names:
                if n != sp.MANIFEST:
                    zf.writestr(n, bodies[n])
        with self.assertRaises(ValueError):
            sm.import_back(self.led, broken)

    # ---------- 中枢同步 ----------
    def setUpServer(self, cloud=None):
        self.hub = ss.HubStore(self.root / "hub.db")
        self.server = ss.serve(self.hub, port=0, cloud=cloud)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDownServer(self):
        if getattr(self, "server", None) is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        if getattr(self, "hub", None) is not None:
            self.hub.close()

    def test_hub_status_online(self):
        self.setUpServer()
        try:
            out = sm.hub_status(self.base)
            self.assertTrue(out["online"])
            self.assertEqual(out["events"], 0)
        finally:
            self.tearDownServer()

    def test_hub_status_offline(self):
        out = sm.hub_status("http://127.0.0.1:1", timeout=1.0)
        self.assertFalse(out["online"])
        self.assertIn("error", out)

    def test_push_to_hub_online(self):
        self.setUpServer()
        try:
            out = sm.push_to_hub(self.led, self.base, device="DEV-T")
            self.assertEqual(out["mode"], "online")
            self.assertGreaterEqual(out["added"], 1)
            self.assertEqual(self.hub.ledger.invariants(), [])
        finally:
            self.tearDownServer()

    def test_push_to_hub_offline_fallback(self):
        dest = self.root / "fallback.zip"
        out = sm.push_to_hub(self.led, "http://127.0.0.1:1",
                             fallback_bundle=dest, device="DEV-T")
        self.assertEqual(out["mode"], "offline-bundle")
        self.assertTrue(dest.is_file())
        self.assertEqual(sp.verify_bundle(dest), [])

    def test_push_to_hub_offline_without_fallback_raises(self):
        with self.assertRaises(ss.SyncError):
            sm.push_to_hub(self.led, "http://127.0.0.1:1", device="DEV-T")

    def test_pull_from_hub_offline_uses_bundle(self):
        bundle = self.root / "pull.zip"
        sp.export_bundle(self.led, bundle)
        other = Ledger(self.root / "pull-dest.db", device="DEV-P")
        try:
            out = sm.pull_from_hub(other, "http://127.0.0.1:1", bundle=bundle)
            self.assertEqual(out["mode"], "offline-bundle")
            self.assertGreaterEqual(out["merged"]["added"], 1)
            self.assertEqual(out["violations"], [])
        finally:
            other.close()

    def test_pull_from_hub_online_merges(self):
        self.setUpServer()
        try:
            peer = Ledger(self.root / "peer.db", device="DEV-Q")
            EventEngine(peer).post(
                "BANK_RECEIPT", {"date": "2026-02-08", "amount": "200.00",
                                 "counterparty": "庚方", "note": "对端"},
                occurred_at="2026-02-08")
            ss.SyncClient(peer, self.base).push()
            out = sm.pull_from_hub(self.led, self.base)
            self.assertEqual(out["mode"], "online")
            self.assertEqual(out["merged"]["added"], 1)
            self.assertEqual(out["violations"], [])
            peer.close()
        finally:
            self.tearDownServer()

    # ---------- 政策候选 ----------
    def test_propose_candidate_local(self):
        out = sm.propose_candidate(self.led, POLICY_TEXT, use_llm=False)
        self.assertTrue(out["degraded"])
        self.assertTrue(out["candidate_id"])
        self.assertEqual(out["errors"], [])
        rows = sm.pending_candidates(self.led)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "PENDING")

    def test_decide_candidate_confirm(self):
        out = sm.propose_candidate(self.led, POLICY_TEXT, use_llm=False)
        decided = sm.decide_candidate(self.led, out["candidate_id"], "CONFIRM",
                                      by="王秉钦")
        self.assertEqual(decided["decision"], "CONFIRM")
        self.assertTrue(decided["pack_id"])
        row = self.led.db.execute(
            "SELECT status FROM policy_packs WHERE pack_id=?",
            (decided["pack_id"],)).fetchone()
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(sm.pending_candidates(self.led), [])

    def test_decide_candidate_reject(self):
        out = sm.propose_candidate(self.led, POLICY_TEXT, use_llm=False)
        decided = sm.decide_candidate(self.led, out["candidate_id"], "REJECT",
                                      by="王秉钦", reason="文号存疑")
        self.assertEqual(decided["decision"], "REJECT")
        row = self.led.db.execute(
            "SELECT state, reason FROM policy_candidates WHERE id=?",
            (out["candidate_id"],)).fetchone()
        self.assertEqual(row["state"], "REJECTED")
        self.assertEqual(row["reason"], "文号存疑")

    def test_decide_candidate_bad_decision(self):
        out = sm.propose_candidate(self.led, POLICY_TEXT, use_llm=False)
        with self.assertRaises(ValueError):
            sm.decide_candidate(self.led, out["candidate_id"], "MAYBE")

    def test_candidate_after_confirm_shows_in_summary(self):
        out = sm.propose_candidate(self.led, POLICY_TEXT, use_llm=False)
        sm.decide_candidate(self.led, out["candidate_id"], "CONFIRM")
        info = sm.summary(self.led)
        self.assertEqual(len(info["packs"]), 1)
        self.assertEqual(info["packs"][0]["status"], "ACTIVE")

    # ---------- 冲突 ----------
    def _make_conflict(self):
        rows = sp.event_rows(self.led, device="DEV-T")
        target = dict(rows[-1])
        remote = Ledger(self.root / "remote-conflict.db", device="DEV-T")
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
                device="DEV-T",
            )
            target = dict(sp.event_rows(remote)[0])
        finally:
            remote.close()
        sp.merge_events(self.led, [target], replay=False)

    def test_conflicts_and_resolve_local(self):
        self._make_conflict()
        items = sm.conflicts(self.led)
        self.assertEqual(len(items), 1)
        out = sm.resolve(self.led, items[0]["conflict_id"], "LOCAL", by="王秉钦")
        self.assertEqual(out["choice"], "LOCAL")
        self.assertEqual(sm.conflicts(self.led), [])

    def test_conflicts_and_resolve_remote(self):
        self._make_conflict()
        cid = sm.conflicts(self.led)[0]["conflict_id"]
        out = sm.resolve(self.led, cid, "REMOTE", by="王秉钦")
        self.assertEqual(out["choice"], "REMOTE")
        self.assertEqual(sm.conflicts(self.led), [])

    # ---------- 工具 ----------
    def test_to_text_is_json(self):
        import json
        self.assertEqual(json.loads(sm.to_text({"a": 1})), {"a": 1})
        self.assertIn("a", sm.to_text({"a": 1}))

    def test_gui_class_exists(self):
        self.assertTrue(hasattr(sm.SyncModule, "__init__"))
        self.assertTrue(issubclass(sm.SyncModule, __import__("tkinter").Frame))

    def test_defaults(self):
        self.assertEqual(sm.DEFAULT_HUB, "http://127.0.0.1:8020")
        self.assertEqual(sm.DEFAULT_MODEL, "hermes-current")
        self.assertEqual(sm.DEVICE, "sync-panel")

    def test_config_value_supports_dict_and_app_config_object(self):
        cfg = types.SimpleNamespace(hub_url="http://10.0.0.8:8020")
        self.assertEqual(
            sm.config_value(cfg, "hub_url", sm.DEFAULT_HUB),
            "http://10.0.0.8:8020",
        )
        self.assertEqual(
            sm.config_value({"hub_url": "http://dict:8020"}, "hub_url", sm.DEFAULT_HUB),
            "http://dict:8020",
        )
        self.assertEqual(
            sm.config_value(object(), "hub_url", sm.DEFAULT_HUB),
            sm.DEFAULT_HUB,
        )


if __name__ == "__main__":
    unittest.main()
