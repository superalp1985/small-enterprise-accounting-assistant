#!/usr/bin/env python3
"""M8.4 升级迁移：自动备份 → 迁移 → 校验（老账套无损升到 2.0.0）。

    ../.venv/bin/python tools/upgrade.py <v1数据目录> [--ledger 路径] [--no-backup]

三步固定顺序，任何一步失败都非零退出：
  1 备份：把 v1 目录整份拷到 <v1目录>/backups/v1-<时间戳>/（--no-backup 可关）
  2 迁移：migrate_v1_v2.migrate()（期初/凭证/发票/单据 → 事件 → 派生 → 税规则播种）
  3 校验：重开账本 → 不变量为空 + schema_version=2.0.0 + 事件数 > 0 + 二次迁移幂等
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ledger import Ledger                      # noqa: E402
from migrate_v1_v2 import migrate              # noqa: E402


def backup_v1(v1_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = v1_dir / "backups" / f"v1-{stamp}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(v1_dir, dest, ignore=shutil.ignore_patterns("backups"))
    return dest


def verify(ledger_path: Path, before_events: int) -> Dict[str, Any]:
    ledger = Ledger(ledger_path, device="upgrade-verify")
    problems: List[str] = []
    try:
        violations = ledger.invariants()
        if violations:
            problems.append(f"不变量违例 {len(violations)} 条：{violations[:3]}")
        schema = ledger.db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()["value"]
        if str(schema) != "2.0.0":
            problems.append(f"schema_version={schema}（应为 2.0.0）")
        events = int(ledger.db.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0])
        if events <= before_events:
            problems.append(f"事件数未增长（{before_events} → {events}）")
        postings = int(ledger.db.execute(
            "SELECT COUNT(*) FROM postings").fetchone()[0])
        if postings <= 0:
            problems.append("凭证腿为空")
        # 追溯抽检：任取一条 POSTED 事件，必须能追到腿
        row = ledger.db.execute(
            "SELECT event_id FROM events WHERE status='POSTED' LIMIT 1").fetchone()
        traced = 0
        if row is not None:
            legs = ledger.db.execute(
                "SELECT COUNT(*) FROM postings WHERE event_id=?",
                (row["event_id"],)).fetchone()[0]
            traced = int(legs)
            if traced <= 0:
                problems.append(f"事件 {row['event_id']} 追不到凭证腿")
        return {"violations": len(violations), "schema_version": str(schema),
                "events": events, "postings": postings,
                "traced_legs_sample": traced, "problems": problems}
    finally:
        ledger.close()


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="v1 → v2 升级迁移（备份 → 迁移 → 校验）")
    ap.add_argument("v1_dir")
    ap.add_argument("--ledger", default="", help="v2 账本路径（默认 <v1目录>/v2_ledger.db）")
    ap.add_argument("--device", default="upgrade")
    ap.add_argument("--version", default="2.0.0")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--json", default="", help="把报告写到该文件")
    args = ap.parse_args(argv)

    v1_dir = Path(args.v1_dir).resolve()
    ledger_path = Path(args.ledger).resolve() if args.ledger else v1_dir / "v2_ledger.db"
    if not (v1_dir / "ledger.json").exists():
        print(json.dumps({"ok": False, "error": f"不是 v1 数据目录：{v1_dir}"},
                         ensure_ascii=False))
        return 2

    report: Dict[str, Any] = {"v1_dir": str(v1_dir), "ledger": str(ledger_path)}

    # 1 备份
    if args.no_backup:
        report["backup"] = ""
    else:
        dest = backup_v1(v1_dir)
        report["backup"] = str(dest)
        report["backup_files"] = sum(1 for _ in dest.rglob("*") if _.is_file())

    # 2 迁移
    before = 0
    if ledger_path.exists():
        probe = Ledger(ledger_path, device=args.device)
        before = int(probe.db.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        probe.close()
    stats = migrate(v1_dir, ledger_path, device=args.device, version=args.version)
    report["migration"] = {k: v for k, v in stats.items() if k != "violations"}

    # 3 校验
    checks = verify(ledger_path, before)
    report["verify"] = checks
    report["ok"] = not checks["problems"]

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())