#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import unittest

from tools import golden


class GoldenGateTests(unittest.TestCase):
    def _report(self):
        return {
            "ok": True,
            "months_processed": 12,
            "covered_account_count": 66,
            "account_catalog_count": 66,
            "v2": {"violations": []},
        }

    def _snap(self):
        return {name: [] for name in golden.EXPECTED_SHEETS}

    def test_valid_acceptance_passes(self):
        self.assertEqual(golden.validate_acceptance(self._report(), self._snap()), [])

    def test_failed_acceptance_is_rejected_even_if_workbook_matches(self):
        report = self._report()
        report["ok"] = False
        self.assertTrue(golden.validate_acceptance(report, self._snap()))

    def test_migration_violation_is_rejected(self):
        report = self._report()
        report["v2"]["violations"] = ["orphan posting"]
        self.assertTrue(any(
            "迁移存在违例" in message
            for message in golden.validate_acceptance(report, self._snap())
        ))

    def test_missing_sheet_is_rejected_even_when_snapshot_matches(self):
        snap = self._snap()
        snap.pop("使用说明")
        self.assertTrue(any(
            "工作表集合不符" in message
            for message in golden.validate_acceptance(self._report(), snap)
        ))


if __name__ == "__main__":
    unittest.main()
