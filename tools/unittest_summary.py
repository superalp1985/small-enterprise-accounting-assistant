#!/usr/bin/env python3
"""Run the complete unittest suite and emit a machine-readable summary."""
from __future__ import annotations

import argparse
import io
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-tests", type=int, default=0)
    args = parser.parse_args(argv)
    suite = unittest.defaultTestLoader.discover(str(REPO / "tests"))
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    summary = {
        "testsRun": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expectedFailures": len(result.expectedFailures),
        "unexpectedSuccesses": len(result.unexpectedSuccesses),
    }
    summary["ok"] = (
        summary["testsRun"] >= args.min_tests
        and summary["failures"] == 0
        and summary["errors"] == 0
        and summary["skipped"] == 0
        and summary["expectedFailures"] == 0
        and summary["unexpectedSuccesses"] == 0
    )
    sys.stderr.write(stream.getvalue())
    sys.stdout.write("\n__UNITTEST_SUMMARY__" + json.dumps(summary, ensure_ascii=False) + "\n")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
