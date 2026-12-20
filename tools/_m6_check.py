"""tools/_m6_check.py — M6 端到端冒烟：中枢同步 + 断网降级 + 云端候选 + 冲突裁决。"""
from __future__ import annotations

import json
import hashlib
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import sync_pack as sp                                    # noqa: E402
import sync_server as ss                                  # noqa: E402
from events import EventEngine                            # noqa: E402
from ledger import Ledger, _canonical, _event_hash        # noqa: E402
from modules import sync_module as sm                     # noqa: E402
from policy_cloud import validate_candidate               # noqa: E402
from test_policy_cloud import good_pack                   # noqa: E402
from test_sync_pack import build_v1                       # noqa: E402

POLICY_TEXT = (
    "财政部 税务总局公告2023年第19号 《关于增值税小规模纳税人减免增值税政策的公告》\n"
    "2023年8月2日发布：增值税小规模纳税人适用3%征收率的应税销售收入，"
    "减按1%征收率征收增值税；执行至2027年12月31日。")


def _rehash_event(target: dict) -> dict:
    payload = json.loads(target["payload_json"])
    target["payload_sha256"] = hashlib.sha256(
        _canonical(payload).encode("utf-8")
    ).hexdigest()
    target["hash"] = _event_hash(
        str(target["device_id"]), int(target["seq"]), str(target["type"]),
        str(target["occurred_at"]), str(target["payload_sha256"]),
        str(target["prev_hash"]), str(target["recorded_at"]),
    )
    return target


def negative_cases() -> tuple:
    """强校验器负向用例计数（缺文号 / 超范围 / 幻觉字段 / 日期倒挂 …）。"""
    cases = []
    p = good_pack(); p["pack_id"] = ""
    cases.append(p)
    p = good_pack(); p["version"] = ""
    cases.append(p)
    p = good_pack(); p["issued_at"] = ""
    cases.append(p)
    p = good_pack(); p["effective_from"] = ""
    cases.append(p)
    p = good_pack(); p["authority"] = "税务局"          # 幻觉字段
    cases.append(p)
    p = good_pack(); p["basis"] = []
    cases.append(p)
    p = good_pack(); p["basis"][0]["doc_no"] = ""
    cases.append(p)
    p = good_pack(); p["basis"][0]["doc_no"] = "财税文件"
    cases.append(p)
    p = good_pack(); p["basis"][0]["doc_no"] = "财政部 税务总局公告2023年第1200号"
    cases.append(p)
    p = good_pack(); p["basis"][0]["date"] = ""
    cases.append(p)
    p = good_pack(); p["basis"][0]["date"] = "2023-02-30"
    cases.append(p)
    p = good_pack(); p["basis"][0]["expires"] = "2020-01-01"
    cases.append(p)
    p = good_pack(); p["basis"][0]["extra"] = 1
    cases.append(p)
    p = good_pack(); p["rules"] = []
    cases.append(p)
    p = good_pack(); p["rules"][0]["kind"] = "TAX_RATEZ"
    cases.append(p)
    p = good_pack(); p["rules"][0]["rule_id"] = "vat-levy-x"
    cases.append(p)
    p = good_pack(); p["rules"].append(dict(p["rules"][0]))
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"] = {}
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"]["foo"] = 1
    cases.append(p)
    p = good_pack(); p["rules"][0]["priority"] = 1
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"] = {"note": "无 rate"}
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"] = {"rate": "9/10"}
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"] = {"rate": "-1/100"}
    cases.append(p)
    p = good_pack(); p["rules"][0]["body"] = {"rate": "一点点"}
    cases.append(p)
    p = good_pack(); p["rules"][0] = {"rule_id": "cit-small-micro",
                                      "kind": "THRESHOLD", "body": {"unit": "万元"}}
    cases.append(p)
    p = good_pack(); p["rules"][0] = {"rule_id": "cit-small-micro",
                                      "kind": "THRESHOLD", "body": {"threshold": 0}}
    cases.append(p)
    p = good_pack(); p["rules"][0] = {"rule_id": "cit-small-micro",
                                      "kind": "THRESHOLD",
                                      "body": {"threshold": 300, "unit": "箱"}}
    cases.append(p)
    p = good_pack(); p["rules"][0] = {"rule_id": "vat-levy", "kind": "POLICY_WINDOW",
                                      "body": {"note": "窗口"}}
    cases.append(p)
    p = good_pack(); p["rules"][0] = {"rule_id": "cit-small-micro",
                                      "kind": "QUALIFICATION", "body": {"note": ""}}
    cases.append(p)
    p = good_pack(); p["effective_from"] = "2020-01-01"
    cases.append(p)
    p = good_pack(); p["rules"][0]["effective_from"] = "2020-01-01"
    cases.append(p)
    p = good_pack(); p["rules"][0]["effective_to"] = "2026-01-01"
    cases.append(p)
    p = good_pack(issued_at="2026-12-01"); p["basis"][0]["date"] = "2009-01-01"
    cases.append(p)
    p = good_pack(issued_at="2026-12-01"); p["basis"][0]["date"] = "2030-01-01"
    cases.append(p)
    rejected = sum(1 for c in cases if validate_candidate(c))
    return rejected, len(cases)


def main() -> int:
    failures: list = []
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    hub = store_b = None
    server = None
    thread = None
    try:
        # ---- 中枢 ----
        hub = ss.HubStore(root / "hub.db")
        server = ss.serve(hub, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        v1 = build_v1(root)
        import types
        store_a = types.SimpleNamespace(data_dir=str(v1))
        led_a, _ = sm.open_ledger(store_a, device="DEV-A")
        led_b = Ledger(root / "b.db", device="DEV-B")
        client_a = ss.SyncClient(led_a, base)
        client_b = ss.SyncClient(led_b, base)

        health = client_a.health()
        if not health.get("ok"):
            failures.append("中枢健康检查失败")

        res_a = client_a.push()
        EventEngine(led_b).post("BANK_RECEIPT",
                                {"date": "2026-02-03", "amount": "1000.00",
                                 "counterparty": "丙方", "note": "冒烟"},
                                occurred_at="2026-02-03")
        res_b = client_b.push()
        if res_a["added"] < 1 or res_b["added"] < 1:
            failures.append("两台设备推送未合并")
        stats = client_a.health()
        if sorted(d["device_id"] for d in stats["devices"]) != ["DEV-A", "DEV-B"]:
            failures.append(f"中枢设备登记异常：{stats['devices']}")

        merged = client_a.pull_and_merge()
        if merged["merged"]["added"] < 1 or merged["violations"]:
            failures.append(f"客户端拉取合并异常：{merged}")

        # ---- 迁移包（HTTP）----
        dest = root / "hub.zip"
        exported = client_a.export_bundle(dest)
        if sp.verify_bundle(dest):
            failures.append("中枢导出的包校验失败")
        imported = client_b.import_bundle_remote(dest)
        if imported["merged"]["added"] != 0:
            failures.append("同包重复导入不幂等")

        # ---- 冲突（HTTP）----
        rows = sp.event_rows(led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps(
            {"template": "BANK_RECEIPT",
             "params": {"date": "2026-03-01", "amount": "66.66", "note": "远端",
                        "counterparty": "戊方"},
             "legs": [], "occurred_at": "2026-03-01"}, ensure_ascii=False)
        target = _rehash_event(target)
        sp.merge_events(hub.ledger, [target], replay=False)
        items = client_a.conflicts()
        if len(items) != 1:
            failures.append(f"冲突路由异常：{items}")
        else:
            resolved = client_a.resolve(items[0]["conflict_id"], "REMOTE",
                                        by="王秉钦")
            if not resolved.get("replayed"):
                failures.append("REMOTE 裁决未重放")
            if client_a.conflicts():
                failures.append("裁决后冲突未清零")
        if hub.ledger.invariants():
            failures.append(f"中枢不变量违例：{hub.ledger.invariants()}")

        # ---- 断网降级 ----
        dead = ss.SyncClient(led_b, "http://127.0.0.1:1", timeout=1.0)
        off_push = dead.push_or_bundle(root / "off.zip")
        if off_push["mode"] != "offline-bundle" or not (root / "off.zip").is_file():
            failures.append("断网推包降级失败")
        off_pull = dead.pull_or_bundle(root / "off.zip")
        if off_pull["mode"] != "offline-bundle":
            failures.append("断网拉包降级失败")

        # ---- 云端候选（降级为本地解析）----
        cand = sm.propose_candidate(led_a, POLICY_TEXT, use_llm=False)
        if not cand["candidate_id"] or cand["errors"]:
            failures.append(f"候选生成异常：{cand}")
        decided = sm.decide_candidate(led_a, cand["candidate_id"], "CONFIRM",
                                      by="王秉钦")
        active_rows = [dict(r) for r in led_a.db.execute(
            "SELECT pack_id, status FROM policy_packs WHERE status='ACTIVE'")]
        hub_packs = client_a.packs()
        if (not active_rows or "packs" not in hub_packs
                or "candidates" not in hub_packs):
            failures.append(f"候选确认后未生效或 /packs 路由异常："
                            f"{active_rows} {hub_packs}")

        neg, neg_total = negative_cases()
        if neg < 15:
            failures.append(f"强校验器负向用例不足：{neg}/{neg_total}")

        print(json.dumps({
            "hub_events": stats["events"],
            "hub_devices": [d["device_id"] for d in stats["devices"]],
            "push_added": [res_a["added"], res_b["added"]],
            "pull_merged": merged["merged"]["added"],
            "bundle_events": exported["events"],
            "bundle_id": exported["bundle_id"],
            "conflicts_resolved": len(items),
            "offline_modes": [off_push["mode"], off_pull["mode"]],
            "candidate_id": cand["candidate_id"],
            "active_pack": decided["pack_id"],
            "active_packs_local": [r["pack_id"] for r in active_rows],
            "degraded": cand["degraded"],
            "negative_cases": f"{neg}/{neg_total}",
            "failures": failures,
        }, ensure_ascii=False, indent=1))
        return 1 if failures else 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        for led in (hub.ledger if hub else None, led_a, led_b):
            try:
                if led:
                    led.close()
            except Exception:
                pass
        import shutil
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
