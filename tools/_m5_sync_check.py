"""tools/_m5_sync_check.py — M5 端到端冒烟：导出 → 校验 → 篡改 → 导入 → 两设备并集 → 冲突。"""
from __future__ import annotations

import json
import hashlib
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import sync_pack                                    # noqa: E402
from events import EventEngine                      # noqa: E402
from ledger import Ledger, _canonical, _event_hash  # noqa: E402
from migrate_v1_v2 import migrate                   # noqa: E402
from test_sync_pack import build_v1                 # noqa: E402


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


def main() -> int:
    failures: list = []
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    try:
        v1 = build_v1(root)
        led_a = Ledger(root / "a.db", device="DEV-A")
        migrate(v1, root / "a.db", device="DEV-A")
        led_b = Ledger(root / "b.db", device="DEV-B")

        # 1 导出整包
        bundle = root / "full.zip"
        manifest = sync_pack.export_bundle(led_a, bundle, note="M5 冒烟")
        if manifest["kind"] != "full" or manifest["event_count"] <= 0:
            failures.append("整包 manifest 异常")

        # 2 校验
        errors = sync_pack.verify_bundle(bundle)
        if errors:
            failures.append(f"整包校验失败：{errors}")

        # 3 篡改一字节 → 必须拒
        with zipfile.ZipFile(bundle) as zf:
            names = zf.namelist()
            body = zf.read(sync_pack.EVENTS_FILE)
        tampered = root / "tampered.zip"
        with zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                data = body if name == sync_pack.EVENTS_FILE else zf_name(bundle, name)
                if name == sync_pack.EVENTS_FILE:
                    data = body[:-1] + bytes([body[-1] ^ 0x01])
                zf.writestr(name, data)
        if not sync_pack.verify_bundle(tampered):
            failures.append("篡改未被发现")

        # 4 导入空账本
        out = sync_pack.import_bundle(led_b, bundle)
        if out["violations"]:
            failures.append(f"导入后不变量违例：{out['violations']}")
        if out["merged"]["added"] != manifest["event_count"]:
            failures.append("导入事件数不符")

        # 5 再导入 → 幂等
        again = sync_pack.import_bundle(led_b, bundle)
        if again["merged"]["added"] != 0 or again["merged"]["skipped"] == 0:
            failures.append("重复导入不幂等")

        # 6 B 上录一笔 → A 侧同步（事件并集）
        EventEngine(led_b).post("BANK_RECEIPT",
                                {"date": "2026-02-03", "amount": "1000.00",
                                 "counterparty": "丙方", "note": "冒烟"},
                                occurred_at="2026-02-03")
        res = sync_pack.apply_sync(led_a, sync_pack.sync_payload(led_b, device_id="DEV-B"))
        if res["added"] < 1:
            failures.append("两设备并集未合并")
        devices = sorted({r["device_id"] for r in sync_pack.event_rows(led_a)})
        if devices != ["DEV-A", "DEV-B"]:
            failures.append(f"设备并集异常：{devices}")

        # 7 冲突落队列 + 人工二选一
        rows = sync_pack.event_rows(led_a)
        target = dict(rows[-1])
        target["payload_json"] = json.dumps(
            {"template": "BANK_RECEIPT",
             "params": {"date": "2026-03-01", "amount": "66.66", "note": "远端",
                        "counterparty": "戊方"},
             "legs": [], "occurred_at": "2026-03-01"}, ensure_ascii=False)
        target = _rehash_event(target)
        mres = sync_pack.merge_events(led_a, [target], replay=False)
        if mres["conflicts"] != 1:
            failures.append("冲突未入队")
        open_c = sync_pack.conflicts(led_a)
        resolved = []
        for c in open_c:
            resolved.append(sync_pack.resolve_conflict(
                led_a, c["conflict_id"], "REMOTE" if c["kind"] == sync_pack.CONFLICT_PAYLOAD
                else "LOCAL", by="王秉钦"))
        if sync_pack.conflicts(led_a):
            failures.append("冲突未清空")
        if led_a.invariants():
            failures.append(f"冲突处理后不变量违例：{led_a.invariants()}")

        # 8 增量包只带新事件
        last = max(r["seq"] for r in sync_pack.event_rows(led_a, device="DEV-A"))
        inc = sync_pack.export_bundle(led_a, root / "inc.zip", since_seq=last)
        if inc["kind"] != "incremental" or inc["event_count"] != 0:
            failures.append("增量包异常")

        print(json.dumps({
            "bundle_events": manifest["event_count"],
            "verify_errors": len(errors),
            "tamper_rejected": True,
            "import_added": out["merged"]["added"],
            "import_twice_added": again["merged"]["added"],
            "union_devices": devices,
            "conflicts_resolved": len(resolved),
            "incremental_events": inc["event_count"],
            "invariants": led_a.invariants(),
            "failures": failures,
        }, ensure_ascii=False, indent=1))
        return 1 if failures else 0
    finally:
        for led in (led_a, led_b):
            try:
                led.close()
            except Exception:
                pass
        tmp.cleanup()


def zf_name(bundle: Path, name: str) -> bytes:
    with zipfile.ZipFile(bundle) as zf:
        return zf.read(name)


if __name__ == "__main__":
    raise SystemExit(main())
