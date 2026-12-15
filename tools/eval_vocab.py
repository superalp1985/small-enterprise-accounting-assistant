#!/usr/bin/env python3
"""M7 词库评测：跑评测集 → 准确率 / 误配率 / 逐科目命中率 / 失败样例。

规范：docs/v2/07-词库规范.md（准确率 ≥ 98%、误配率 ≤ 0.5%）。
产出：stdout JSON + docs/reports/M7-词库.md 所需的数字。

用法：
    python tools/eval_vocab.py                     # 评测 + 门禁
    python tools/eval_vocab.py --show-failures 20  # 多列失败样例
    python tools/eval_vocab.py --json out.json     # 落盘明细
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from model_runner import SemanticMatcher            # noqa: E402

VOCAB_PATH = PROJECT_ROOT / "vocab_library_small_enterprise.json"
CATEGORY_PATH = PROJECT_ROOT / "semantic_categories_small_enterprise.json"
CATALOG_PATH = PROJECT_ROOT / "account_catalog_small_enterprise.json"
EVAL_PATH = PROJECT_ROOT / "vocab_eval_small_enterprise.jsonl"

MIN_SAMPLES = 2000
MIN_ACCURACY = 0.98          # 科目 + 明细全对
MIN_SUBJECT_ACCURACY = 0.98  # 科目对（明细可空）
MAX_MISCONFIG = 0.005        # 配到完全不相干的科目
MAX_NO_MATCH = 0.02          # 一个词都没命中


class NoopRunner:
    """评测只走词库匹配，不需要模型。"""


def load_samples(path: Path = EVAL_PATH) -> List[Dict[str, Any]]:
    samples = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                samples.append(json.loads(line))
    return samples


def build_labels(vocab: List[Dict[str, Any]]) -> Dict[tuple, str]:
    """(科目编码, 明细) → 展示标签，直接取词库自带字段。"""
    labels: Dict[tuple, str] = {}
    for record in vocab:
        code = str(record.get("subject_code") or "")
        detail = str(record.get("subject_detail") or "")
        label = str(record.get("subject") or "").strip()
        if code and label:
            labels.setdefault((code, detail), label)
    return labels


def evaluate(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    matcher = SemanticMatcher(NoopRunner(), VOCAB_PATH, CATEGORY_PATH, CATALOG_PATH)
    vocab = json.loads(VOCAB_PATH.read_text(encoding="utf-8"))
    labels = build_labels(vocab)

    def label_of(code: str, detail: str) -> str:
        return labels.get((code, detail)) or (f"{code} {detail}".strip())

    total = 0
    exact = 0            # 科目 + 明细都对
    subject_hit = 0      # 科目对
    misconfig = 0        # 命中了别的科目（不是期望科目）
    no_match = 0         # 词库一个词都没接住
    per_source: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    per_subject: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    failures: List[Dict[str, Any]] = []

    for sample in samples:
        total += 1
        text = str(sample.get("input") or "")
        expect = sample.get("expect") or {}
        expect_code = str(expect.get("subject_code") or "")
        expect_detail = str(expect.get("detail") or "")
        expect_in = [str(x) for x in (sample.get("expect_in") or [])]
        source = str(sample.get("source") or "vocab")
        bucket = per_source[source]
        bucket["total"] += 1
        if expect_code:
            subject_bucket = per_subject[expect_code]
            subject_bucket["total"] += 1

        matches = matcher.match_exact(text)
        if not matches:
            no_match += 1
            bucket["no_match"] += 1
            if expect_code:
                subject_bucket["no_match"] = subject_bucket.get("no_match", 0) + 1
            failures.append({"input": text, "source": source, "reason": "no_match",
                             "expect": label_of(expect_code, expect_detail),
                             "got": ""})
            continue

        top = matches[0]
        record = top["record"]
        got_code = str(record.get("subject_code") or "")
        got_detail = str(record.get("subject_detail") or "")
        got_label = str(record.get("subject") or label_of(got_code, got_detail))

        if expect_in and got_label in expect_in:
            # 反例：落在 A 或 B 任一侧都算对
            exact += 1
            subject_hit += 1
            bucket["exact"] += 1
            bucket["subject"] += 1
            continue
        # 期望只给到科目（明细空）时，命中该科目的任意明细都算对
        if expect_code and got_code == expect_code and (
                not expect_detail or got_detail == expect_detail):
            exact += 1
            subject_hit += 1
            bucket["exact"] += 1
            bucket["subject"] += 1
            if expect_code:
                subject_bucket["exact"] = subject_bucket.get("exact", 0) + 1
                subject_bucket["subject"] = subject_bucket.get("subject", 0) + 1
            continue
        if expect_code and got_code == expect_code:
            subject_hit += 1
            bucket["subject_only"] += 1
            if expect_code:
                subject_bucket["subject"] = subject_bucket.get("subject", 0) + 1
            failures.append({"input": text, "source": source,
                             "reason": "detail_mismatch",
                             "expect": label_of(expect_code, expect_detail),
                             "got": got_label,
                             "matched_word": top.get("matched_word", ""),
                             "match_type": top.get("match_type", "")})
            continue
        misconfig += 1
        bucket["misconfig"] += 1
        if expect_code:
            subject_bucket["misconfig"] = subject_bucket.get("misconfig", 0) + 1
        failures.append({"input": text, "source": source, "reason": "misconfig",
                         "expect": label_of(expect_code, expect_detail),
                         "got": got_label,
                         "matched_word": top.get("matched_word", ""),
                         "match_type": top.get("match_type", "")})

    def rate(numerator: int, denominator: int) -> float:
        return round(numerator / denominator, 6) if denominator else 0.0

    per_subject_report = {
        code: {"total": stats["total"],
               "exact": stats.get("exact", 0),
               "subject": stats.get("subject", 0),
               "misconfig": stats.get("misconfig", 0),
               "no_match": stats.get("no_match", 0),
               "exact_rate": rate(stats.get("exact", 0), stats["total"])}
        for code, stats in sorted(per_subject.items())
    }
    return {
        "samples": total,
        "exact": exact,
        "subject_hit": subject_hit,
        "misconfig": misconfig,
        "no_match": no_match,
        "accuracy": rate(exact, total),
        "subject_accuracy": rate(subject_hit, total),
        "misconfig_rate": rate(misconfig, total),
        "no_match_rate": rate(no_match, total),
        "subjects_covered": len(per_subject_report),
        "per_source": {name: dict(stats) for name, stats in sorted(per_source.items())},
        "per_subject": per_subject_report,
        "failures": failures,
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="四层词库 v2 评测")
    ap.add_argument("--show-failures", type=int, default=10)
    ap.add_argument("--json", default="", help="把完整明细写到该文件")
    args = ap.parse_args(argv)

    samples = load_samples()
    report = evaluate(samples)
    failures = report.pop("failures")

    ok = (report["samples"] >= MIN_SAMPLES
          and report["accuracy"] >= MIN_ACCURACY
          and report["subject_accuracy"] >= MIN_SUBJECT_ACCURACY
          and report["misconfig_rate"] <= MAX_MISCONFIG
          and report["no_match_rate"] <= MAX_NO_MATCH)

    summary = dict(report)
    summary["thresholds"] = {"samples": MIN_SAMPLES, "accuracy": MIN_ACCURACY,
                             "subject_accuracy": MIN_SUBJECT_ACCURACY,
                             "misconfig_rate": MAX_MISCONFIG,
                             "no_match_rate": MAX_NO_MATCH}
    summary["verdict"] = "PASS" if ok else "FAIL"
    print(json.dumps(summary, ensure_ascii=False, indent=1))

    print(f"\n失败样例（共 {len(failures)} 条，显示前 {args.show_failures}）：")
    for item in failures[:args.show_failures]:
        print(f"  [{item['reason']}] {item['input']} → 期望 {item['expect']}"
              f" 实得 {item.get('got') or '—'}"
              f"（{item.get('matched_word', '')}/{item.get('match_type', '')}）")

    if args.json:
        Path(args.json).write_text(
            json.dumps({"summary": summary, "failures": failures},
                       ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())