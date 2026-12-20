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
import hashlib
import json
import re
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
MIN_STRICT_SAMPLES = 1850
MIN_CONTRACT_SAMPLES = 80
MIN_FORBID_AUTOPICK = 80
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


def evaluate(
    samples: List[Dict[str, Any]],
    *,
    vocab_path: Path = VOCAB_PATH,
    category_path: Path = CATEGORY_PATH,
    catalog_path: Path = CATALOG_PATH,
) -> Dict[str, Any]:
    matcher = SemanticMatcher(
        NoopRunner(), vocab_path, category_path, catalog_path
    )
    vocab = matcher.vocab_library
    labels = build_labels(vocab)

    def label_of(code: str, detail: str) -> str:
        return labels.get((code, detail)) or (f"{code} {detail}".strip())

    total = 0
    strict_samples = 0
    strict_exact = 0
    strict_subject = 0
    contract_samples = 0
    contract_passed = 0
    safe_expected = 0
    safe_abstained = 0
    forbid_autopick_count = 0
    unsafe_autopick = 0
    autopick_count = 0
    autopick_correct = 0
    wrong_autopick = 0
    strict_misconfig = 0
    strict_no_match = 0
    contract_mismatch = 0
    contract_no_match = 0
    per_source: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    per_subject: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    failures: List[Dict[str, Any]] = []
    unique_samples = []
    input_seen: Dict[str, tuple] = {}
    duplicate_conflicts = 0
    duplicate_samples = 0
    for sample in samples:
        text = str(sample.get("input") or "")
        normalized_input = re.sub(r"\s+", " ", text).strip().casefold()
        expect_in = tuple(sorted(str(x) for x in (sample.get("expect_in") or [])))
        is_contract = bool(expect_in or sample.get("expect_alt"))
        expect = sample.get("expect") or {}
        if is_contract:
            allowed = set(expect_in)
            if sample.get("expect_alt"):
                allowed.add(str(sample.get("expect_alt")))
            expect_code_value = str(expect.get("subject_code") or "")
            if expect_code_value:
                allowed.add(label_of(
                    expect_code_value, str(expect.get("detail") or "")
                ))
            signature = (
                "contract",
                tuple(sorted(allowed)),
                bool(sample.get("allow_no_match")),
                bool(sample.get("forbid_autopick")),
            )
        else:
            signature = (
                "strict",
                str(expect.get("subject_code") or ""),
                str(expect.get("detail") or ""),
                bool(sample.get("allow_no_match")),
                bool(sample.get("forbid_autopick")),
            )
        previous = input_seen.get(normalized_input)
        if previous is not None:
            if previous != signature:
                duplicate_conflicts += 1
                failures.append({
                    "input": text,
                    "reason": "duplicate_input_contract_conflict",
                    "expect": "同一业务输入仅允许一个一致契约",
                    "got": "同输入存在冲突期望或契约类型",
                })
            else:
                duplicate_samples += 1
            continue
        input_seen[normalized_input] = signature
        unique_samples.append(sample)
    samples = unique_samples

    for sample in samples:
        total += 1
        text = str(sample.get("input") or "")
        expect = sample.get("expect") or {}
        expect_code = str(expect.get("subject_code") or "")
        expect_detail = str(expect.get("detail") or "")
        expect_in = [str(x) for x in (sample.get("expect_in") or [])]
        expect_alt = str(sample.get("expect_alt") or "")
        source = str(sample.get("source") or "vocab")
        is_contract = bool(expect_in or expect_alt)
        allow_no_match = bool(sample.get("allow_no_match"))
        forbid_autopick = bool(sample.get("forbid_autopick"))
        bucket = per_source[source]
        bucket["total"] += 1
        if is_contract:
            contract_samples += 1
            bucket["contract"] += 1
        else:
            strict_samples += 1
            bucket["strict"] += 1
        if allow_no_match:
            safe_expected += 1
        if not is_contract and expect_code:
            subject_bucket = per_subject[expect_code]
            subject_bucket["total"] += 1

        allowed_labels = set(expect_in)
        if expect_alt:
            allowed_labels.add(expect_alt)
        if expect_code:
            allowed_labels.add(label_of(expect_code, expect_detail))

        rule_matches = matcher.match_rules(text)
        if rule_matches:
            autopick_count += 1
            auto_record = rule_matches[0].get("record", {})
            auto_code = str(auto_record.get("subject_code") or "")
            auto_detail = str(auto_record.get("subject_detail") or "")
            auto_label = str(
                auto_record.get("subject") or label_of(auto_code, auto_detail)
            )
            if is_contract:
                auto_ok = auto_label in allowed_labels
            else:
                auto_ok = (
                    auto_code == expect_code
                    and auto_detail == expect_detail
                )
            if auto_ok:
                autopick_correct += 1
            else:
                wrong_autopick += 1

        if forbid_autopick:
            forbid_autopick_count += 1
            if rule_matches:
                unsafe_autopick += 1
                bucket["unsafe_autopick"] += 1
                failures.append({
                    "input": text,
                    "source": source,
                    "reason": "unsafe_autopick",
                    "expect": "不得自动入账",
                    "got": "match_rules 返回自动候选",
                })

        matches = matcher.match_exact(text)
        if not matches:
            if allow_no_match:
                safe_abstained += 1
                bucket["safe_abstained"] += 1
                if is_contract:
                    contract_passed += 1
                    bucket["contract_passed"] += 1
                continue
            if is_contract:
                contract_no_match += 1
            else:
                strict_no_match += 1
            bucket["no_match"] += 1
            if not is_contract and expect_code:
                subject_bucket["no_match"] = subject_bucket.get("no_match", 0) + 1
            failures.append({"input": text, "source": source, "reason": "no_match",
                             "expect": " | ".join(sorted(allowed_labels)),
                             "got": ""})
            continue

        top = matches[0]
        record = top["record"]
        got_code = str(record.get("subject_code") or "")
        got_detail = str(record.get("subject_detail") or "")
        got_label = str(record.get("subject") or label_of(got_code, got_detail))

        if is_contract:
            if got_label in allowed_labels:
                contract_passed += 1
                bucket["contract_passed"] += 1
            else:
                contract_mismatch += 1
                bucket["contract_mismatch"] += 1
                failures.append({
                    "input": text, "source": source,
                    "reason": "contract_mismatch",
                    "expect": " | ".join(sorted(allowed_labels)),
                    "got": got_label,
                    "matched_word": top.get("matched_word", ""),
                    "match_type": top.get("match_type", ""),
                })
            continue

        # 严格样本要求科目编码与明细完全一致，包括明确要求空明细。
        if expect_code and got_code == expect_code and got_detail == expect_detail:
            strict_exact += 1
            strict_subject += 1
            bucket["exact"] += 1
            bucket["subject"] += 1
            if expect_code:
                subject_bucket["exact"] = subject_bucket.get("exact", 0) + 1
                subject_bucket["subject"] = subject_bucket.get("subject", 0) + 1
            continue
        if expect_code and got_code == expect_code:
            strict_subject += 1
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
        strict_misconfig += 1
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
        "evaluation_scope": "vocab_rule_regression",
        "model_included": False,
        "independence": "samples include vocabulary/disambiguation forms; use tools/eval_natural_model.py for independent model evaluation",
        "samples": total,
        "strict_samples": strict_samples,
        "strict_exact": strict_exact,
        "strict_subject_hit": strict_subject,
        "strict_accuracy": rate(strict_exact, strict_samples),
        "strict_subject_accuracy": rate(strict_subject, strict_samples),
        "contract_samples": contract_samples,
        "contract_passed": contract_passed,
        "contract_accuracy": rate(contract_passed, contract_samples),
        "safe_abstain_expected": safe_expected,
        "safe_abstained": safe_abstained,
        "safe_abstention_rate": rate(safe_abstained, safe_expected),
        "forbid_autopick_samples": forbid_autopick_count,
        "unsafe_autopick": unsafe_autopick,
        "autopick_samples": autopick_count,
        "autopick_correct": autopick_correct,
        "autopick_precision": rate(autopick_correct, autopick_count),
        "wrong_autopick": wrong_autopick,
        "exact": strict_exact,
        "subject_hit": strict_subject,
        "misconfig": strict_misconfig,
        "no_match": strict_no_match,
        "contract_mismatch": contract_mismatch,
        "contract_no_match": contract_no_match,
        "accuracy": rate(strict_exact, strict_samples),
        "subject_accuracy": rate(strict_subject, strict_samples),
        "misconfig_rate": rate(strict_misconfig, strict_samples),
        "no_match_rate": rate(strict_no_match, strict_samples),
        "strict_misconfig_rate": rate(strict_misconfig, strict_samples),
        "strict_no_match_rate": rate(strict_no_match, strict_samples),
        "contract_mismatch_rate": rate(contract_mismatch, contract_samples),
        "contract_no_match_rate": rate(contract_no_match, contract_samples),
        "subjects_covered": len(per_subject_report),
        "per_source": {name: dict(stats) for name, stats in sorted(per_source.items())},
        "per_subject": per_subject_report,
        "duplicate_contract_conflicts": duplicate_conflicts,
        "duplicate_samples_removed": duplicate_samples,
        "failures": failures,
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="四层词库 v2 评测")
    ap.add_argument("--show-failures", type=int, default=10)
    ap.add_argument("--json", default="", help="把完整明细写到该文件")
    ap.add_argument(
        "--snapshot-dir",
        type=Path,
        default=None,
        help="固定从候选快照目录评测词库、分类、科目目录和评测集",
    )
    args = ap.parse_args(argv)

    snapshot_info = {}
    if args.snapshot_dir is not None:
        snapshot = args.snapshot_dir.resolve()
        manifest_path = snapshot / "manifest.json"
        if not manifest_path.is_file():
            ap.error(f"候选快照缺少 manifest.json：{snapshot}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        artifacts = manifest.get("artifacts") or {}
        required = {
            "vocab_library_reviewed.json",
            "semantic_categories_candidate.json",
            "account_catalog_small_enterprise.json",
            "vocab_eval_candidate.jsonl",
        }
        for name in required:
            path = snapshot / name
            if not path.is_file():
                ap.error(f"候选快照缺少制品：{name}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != artifacts.get(name):
                ap.error(f"候选快照制品摘要不一致：{name}")
        vocab_path = snapshot / "vocab_library_reviewed.json"
        category_path = snapshot / "semantic_categories_candidate.json"
        catalog_path = snapshot / "account_catalog_small_enterprise.json"
        eval_path = snapshot / "vocab_eval_candidate.jsonl"
        snapshot_info = {
            "snapshot_run_id": str(manifest.get("run_id") or ""),
            "manifest_sha256": hashlib.sha256(
                manifest_path.read_bytes()
            ).hexdigest(),
            "catalog_sha256": hashlib.sha256(
                catalog_path.read_bytes()
            ).hexdigest(),
        }
    else:
        vocab_path = VOCAB_PATH
        category_path = CATEGORY_PATH
        catalog_path = CATALOG_PATH
        eval_path = EVAL_PATH

    samples = load_samples(eval_path)
    report = evaluate(
        samples,
        vocab_path=vocab_path,
        category_path=category_path,
        catalog_path=catalog_path,
    )
    failures = report.pop("failures")

    ok = (report["samples"] >= MIN_SAMPLES
          and report["strict_samples"] >= MIN_STRICT_SAMPLES
          and report["contract_samples"] >= MIN_CONTRACT_SAMPLES
          and report["forbid_autopick_samples"] >= MIN_FORBID_AUTOPICK
          and report["accuracy"] >= MIN_ACCURACY
          and report["subject_accuracy"] >= MIN_SUBJECT_ACCURACY
          and report["contract_accuracy"] >= 1.0
          and report["unsafe_autopick"] == 0
          and report["wrong_autopick"] == 0
          and report["autopick_samples"] > 0
          and report["autopick_precision"] >= 0.98
          and report["duplicate_contract_conflicts"] == 0
          and report["misconfig_rate"] <= MAX_MISCONFIG
          and report["no_match_rate"] <= MAX_NO_MATCH)

    summary = dict(report)
    summary.update(snapshot_info)
    summary["thresholds"] = {"samples": MIN_SAMPLES, "accuracy": MIN_ACCURACY,
                             "strict_samples": MIN_STRICT_SAMPLES,
                             "contract_samples": MIN_CONTRACT_SAMPLES,
                             "forbid_autopick_samples": MIN_FORBID_AUTOPICK,
                             "subject_accuracy": MIN_SUBJECT_ACCURACY,
                             "contract_accuracy": 1.0,
                             "unsafe_autopick": 0,
                             "wrong_autopick": 0,
                             "autopick_precision": 0.98,
                             "misconfig_rate": MAX_MISCONFIG,
                             "no_match_rate": MAX_NO_MATCH}
    summary["verdict"] = "PASS" if ok else "FAIL"
    summary["gate_meaning"] = "规则词库回归集门禁，不代表本地模型准确率"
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
