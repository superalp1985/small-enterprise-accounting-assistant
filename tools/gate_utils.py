"""Shared release gate helpers for structured tests and coverage."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
MARKER = "__UNITTEST_SUMMARY__"


def run(args, timeout=2400):
    proc = subprocess.run(
        args,
        cwd=REPO,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def suite_gate(min_tests: int, log_path: Path | None = None):
    code, out, err = run(
        [PY, "tools/unittest_summary.py", "--min-tests", str(min_tests)]
    )
    summary = {}
    marker_index = out.rfind(MARKER)
    if marker_index >= 0:
        try:
            summary = json.loads(out[marker_index + len(MARKER):].strip())
        except json.JSONDecodeError:
            summary = {}
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(out + "\n" + err, encoding="utf-8")
    return code == 0 and summary.get("ok") is True, summary, out + "\n" + err


def coverage_gate(
    min_tests: int,
    *,
    include: str = "",
    omit: str = "",
    min_percent: float = 0.0,
    label: str = "module",
):
    with tempfile.TemporaryDirectory(prefix="sea-coverage-") as temp_dir:
        temp = Path(temp_dir)
        data_file = temp / ".coverage"
        report_json = temp / "coverage.json"
        code_run, out_run, err_run = run([
            PY, "-m", "coverage", "run", "--branch",
            f"--data-file={data_file}", "--source=.",
            "tools/unittest_summary.py", "--min-tests", str(min_tests),
        ])
        if code_run != 0:
            return False, {
                "stage": "run", "returncode": code_run,
                "label": label, "error": (err_run or out_run)[-1200:],
            }
        args = [
            PY, "-m", "coverage", "json", f"--data-file={data_file}",
            "-o", str(report_json),
        ]
        if include:
            args.append(f"--include={include}")
        if omit:
            args.append(f"--omit={omit}")
        code_json, out_json, err_json = run(args)
        if code_json != 0 or not report_json.exists():
            return False, {
                "stage": "json", "returncode": code_json,
                "label": label, "error": (err_json or out_json)[-1200:],
            }
        payload = json.loads(report_json.read_text(encoding="utf-8"))
        totals = payload.get("totals") or {}
        percent = float(totals.get("percent_covered") or 0.0)
        statements = int(totals.get("num_statements") or 0)
        covered_lines = int(totals.get("covered_lines") or 0)
        branches = int(totals.get("num_branches") or 0)
        covered_branches = int(totals.get("covered_branches") or 0)
        summary = {
            "label": label,
            "percent": percent,
            "covered_lines": covered_lines,
            "statements": statements,
            "statement_percent": round(
                100.0 * covered_lines / statements, 2
            ) if statements else 0.0,
            "covered_branches": covered_branches,
            "branches": branches,
            "branch_percent": round(
                100.0 * covered_branches / branches, 2
            ) if branches else 0.0,
            "numeric_percent": round(
                100.0 * (covered_lines + covered_branches)
                / (statements + branches), 2
            ) if statements + branches else 0.0,
        }
        return percent >= min_percent, summary


def coverage_gates(min_tests: int, specs: list[dict[str, Any]]):
    """Run tests under coverage once, then evaluate multiple report scopes."""
    with tempfile.TemporaryDirectory(prefix="sea-coverage-") as temp_dir:
        temp = Path(temp_dir)
        data_file = temp / ".coverage"
        code_run, out_run, err_run = run([
            PY, "-m", "coverage", "run", "--branch",
            f"--data-file={data_file}", "--source=.",
            "tools/unittest_summary.py", "--min-tests", str(min_tests),
        ])
        if code_run != 0:
            failure = {
                "stage": "run", "returncode": code_run,
                "error": (err_run or out_run)[-1200:],
            }
            return {spec["label"]: (False, failure) for spec in specs}
        results = {}
        for spec in specs:
            label = spec["label"]
            report_json = temp / f"{label}.json"
            args = [
                PY, "-m", "coverage", "json", f"--data-file={data_file}",
                "-o", str(report_json),
            ]
            if spec.get("include"):
                args.append(f"--include={spec['include']}")
            if spec.get("omit"):
                args.append(f"--omit={spec['omit']}")
            code_json, out_json, err_json = run(args)
            if code_json != 0 or not report_json.exists():
                results[label] = (False, {
                    "stage": "json", "returncode": code_json,
                    "error": (err_json or out_json)[-1200:],
                })
                continue
            payload = json.loads(report_json.read_text(encoding="utf-8"))
            totals = payload.get("totals") or {}
            percent = float(totals.get("percent_covered") or 0.0)
            statements = int(totals.get("num_statements") or 0)
            covered_lines = int(totals.get("covered_lines") or 0)
            branches = int(totals.get("num_branches") or 0)
            covered_branches = int(totals.get("covered_branches") or 0)
            summary = {
                "label": label,
                "percent": percent,
                "covered_lines": covered_lines,
                "statements": statements,
                "statement_percent": round(
                    100.0 * covered_lines / statements, 2
                ) if statements else 0.0,
                "covered_branches": covered_branches,
                "branches": branches,
                "branch_percent": round(
                    100.0 * covered_branches / branches, 2
                ) if branches else 0.0,
            }
            results[label] = (
                percent >= float(spec.get("min_percent", 0.0)), summary
            )
        return results


def format_coverage(summary: dict[str, Any]) -> str:
    if summary.get("stage"):
        return f"阶段={summary['stage']} 返回码={summary.get('returncode')} {summary.get('error', '')}"
    return (
        f"综合={summary.get('percent', 0):.2f}% "
        f"语句={summary.get('statement_percent', 0):.2f}% "
        f"分支={summary.get('branch_percent', 0):.2f}% "
        f"({summary.get('covered_lines')}/{summary.get('statements')} 行, "
        f"{summary.get('covered_branches')}/{summary.get('branches')} 分支)"
    )
