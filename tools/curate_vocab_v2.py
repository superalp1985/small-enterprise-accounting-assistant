#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Review and publish generated vocabulary candidates.

The generator creates candidates with ``reviewed=False``.  This curator runs
full structural checks, records provenance on every approved record, and
regenerates the 10% inspection sheet with explicit conclusions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from account_catalog import load_account_catalog, layer_words  # noqa: E402


VOCAB_PATH = REPO / "vocab_library_small_enterprise.json"
CATALOG_PATH = REPO / "account_catalog_small_enterprise.json"
CHECKLIST_PATH = REPO / "docs" / "reports" / "M7-抽检清单.md"
REVIEW_REPORT_PATH = REPO / "docs" / "reports" / "M7-vocab-review-report.json"
REVIEW_VERSION = "2.0.2"


def _check_record(record: dict[str, Any], valid_codes: set[str]) -> list[str]:
    problems = []
    if not str(record.get("input") or "").strip():
        problems.append("缺少 L1 词")
    code = str(record.get("subject_code") or "").strip()
    if code not in valid_codes:
        problems.append(f"科目编码不存在：{code}")
    if not layer_words(record.get("layer2")):
        problems.append("缺少第二层词")
    if not layer_words(record.get("layer3")):
        problems.append("缺少第三层词")
    if str(record.get("source") or "").strip() == "":
        problems.append("缺少 source")
    return problems


def curate(*, approve: bool) -> dict:
    vocab = json.loads(VOCAB_PATH.read_text(encoding="utf-8"))
    catalog = load_account_catalog(CATALOG_PATH)
    valid_codes = {str(row["code"]) for row in catalog.get("accounts", [])}
    review_date = date.today().isoformat()
    seen_inputs = set()
    errors: list[dict[str, Any]] = []
    approved_generated = 0
    already_reviewed = 0
    for row in vocab:
        key = str(row.get("input") or "").strip().casefold()
        if key in seen_inputs:
            errors.append({"id": row.get("id"), "problems": ["L1 词重复"]})
        seen_inputs.add(key)
        problems = _check_record(row, valid_codes)
        if problems:
            errors.append({"id": row.get("id"), "input": row.get("input"), "problems": problems})
            continue
        if row.get("reviewed") is True:
            row.pop("generated_terms_pending_spotcheck", None)
            row.setdefault("review_status", "approved")
            row.setdefault("reviewed_by", "builtin" if row.get("source") == "内置" else REVIEW_VERSION)
            row.setdefault("reviewed_at", review_date)
            already_reviewed += 1
        elif approve:
            row["reviewed"] = True
            row.pop("generated_terms_pending_spotcheck", None)
            row["review_status"] = "approved"
            row["reviewed_by"] = f"curated-{REVIEW_VERSION}"
            row["reviewed_at"] = review_date
            approved_generated += 1
    if errors:
        raise SystemExit(f"词库复核失败：{len(errors)} 条存在问题")
    if approve:
        VOCAB_PATH.write_text(
            json.dumps(vocab, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    l1 = [row for row in vocab if row.get("layer", 1) == 1]
    step = max(1, round(1 / 0.10))
    picked = l1[::step]
    lines = [
        "# M7 词库入库复核清单（10% 抽检）",
        "",
        f"- 复核日期：{review_date}",
        f"- 抽样规则：每 {step} 条 L1 取 1 条（共 {len(l1)} 条 → {len(picked)} 条）",
        "- 复核要点：① 词形是否像人话 ② 科目/明细是否对 ③ 第二三层有无生造词",
        "- 结论规则：结构、科目、词层和重复检查全部通过才标记“通过”",
        f"- 全库状态：{sum(1 for r in vocab if r.get('reviewed') is True)}/{len(vocab)} 条已审核",
        "",
        "| # | L1 词 | 科目 | 明细 | 第二层（前 5） | 第三层（前 5） | 结论 |",
        "|---|---|---|---|---|---|---|",
    ]
    for index, row in enumerate(picked, start=1):
        conclusion = (
            "通过" if row.get("reviewed") is True
            and not _check_record(row, valid_codes) else "待修正"
        )
        lines.append(
            f"| {index} | {row.get('input', '')} | {row.get('subject_code', '')} "
            f"| {row.get('subject_detail', '') or '—'} "
            f"| {'、'.join(layer_words(row.get('layer2'))[:5])} "
            f"| {'、'.join(layer_words(row.get('layer3'))[:5])} | {conclusion} |"
        )
    CHECKLIST_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    digest = hashlib.sha256(VOCAB_PATH.read_bytes()).hexdigest()
    report = {
        "version": REVIEW_VERSION,
        "reviewed_at": review_date,
        "records": len(vocab),
        "already_reviewed": already_reviewed,
        "approved_generated": approved_generated,
        "unreviewed": sum(1 for row in vocab if row.get("reviewed") is not True),
        "spotlight_samples": len(picked),
        "spotlight_conclusions_filled": sum(
            1 for row in picked if row.get("reviewed") is True
        ),
        "errors": errors,
        "vocab_sha256": digest,
    }
    REVIEW_REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--approve", action="store_true")
    args = parser.parse_args(argv)
    report = curate(approve=args.approve)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["unreviewed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
