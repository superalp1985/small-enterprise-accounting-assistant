#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import account_catalog as ac


class AccountCatalogEdgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = Path(__file__).resolve().parents[1] / ac.CATALOG_FILENAME
        cls.base = json.loads(cls.path.read_text(encoding="utf-8"))

    def test_validate_rejects_each_structural_fault(self):
        def bad(mutator, message):
            data = copy.deepcopy(self.base)
            mutator(data)
            with self.assertRaisesRegex(ValueError, message):
                ac.validate_account_catalog(data)

        bad(lambda d: d.update(accounts=d["accounts"][:-1]), "正好包含66")
        bad(lambda d: d["accounts"][0].update(code="ABC"), "无效科目编码")
        bad(lambda d: d["accounts"][1].update(code=d["accounts"][0]["code"]), "重复科目编码")
        bad(lambda d: d["accounts"][0].update(order=99), "顺序号")
        bad(lambda d: d.update(templates={}), "缺少行业启用模板")
        bad(lambda d: d["templates"]["服务业"].update(enabled_codes=[]), "没有启用")
        bad(
            lambda d: d["templates"]["服务业"].update(enabled_codes=["9999"]),
            "引用未知科目",
        )
        bad(
            lambda d: d["templates"]["服务业"].update(
                enabled_codes=["1001", "1001"]
            ),
            "重复科目编码",
        )
        solo_name = next(
            name for name, row in self.base["templates"].items()
            if row.get("solo_company_template")
        )
        bad(
            lambda d: d["templates"][solo_name].update(common_businesses=[]),
            "缺少common_businesses",
        )
        bad(
            lambda d: d["templates"][solo_name].update(monthly_focus=[]),
            "缺少monthly_focus",
        )
        bad(
            lambda d: d["templates"][solo_name].update(risk_hints=[]),
            "缺少risk_hints",
        )
        bad(
            lambda d: d["templates"][solo_name].update(recommended_details=[]),
            "建议明细科目格式无效",
        )
        bad(
            lambda d: d["templates"][solo_name].update(recommended_details={"9999": "x"}),
            "引用未启用科目",
        )

    def test_template_helpers_and_fallbacks(self):
        self.assertIn("服务业", ac.template_labels(self.base))
        fallback = ac.template_profile("不存在模板", self.base)
        self.assertTrue(fallback)
        summary = ac.template_summary("服务业", self.base)
        self.assertIn("启用", summary)
        self.assertEqual(
            ac.enabled_account_codes("不存在模板", self.base),
            ac.enabled_account_codes("服务业", self.base),
        )
        rows = ac.enabled_accounts("服务业", self.base)
        self.assertTrue(rows and all(str(row["code"]).isdigit() for row in rows))
        basis = ac.catalog_basis(self.base["accounts"][0], self.base)
        self.assertIn("科目依据", basis)
        self.assertIn("官方来源", basis)

    def test_default_catalog_path_prefers_meipass_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            target = bundle / ac.CATALOG_FILENAME
            target.write_text("{}", encoding="utf-8")
            with patch.object(sys, "_MEIPASS", str(bundle), create=True):
                self.assertEqual(ac.default_catalog_path(), target)

    def test_enrichment_handles_codes_details_and_unknown_accounts(self):
        records = [
            {"id": 1, "subject_code": "5602", "subject_detail": "-办公费"},
            {
                "id": 2, "subject": "5602 管理费用-办公费",
                "subject_detail": "",
            },
            {"id": 3, "subject": "1405"},
            {"id": 4, "subject": "9999 不存在"},
            {"id": 5, "subject": "没有编码"},
        ]
        enriched = ac.enrich_vocab_records(records, self.base)
        self.assertEqual(enriched[0]["subject"], "5602 管理费用-办公费")
        self.assertEqual(enriched[1]["subject_detail"], "办公费")
        self.assertEqual(enriched[2]["subject_code"], "1405")
        self.assertEqual(enriched[3]["subject"], "9999 不存在")
        self.assertEqual(enriched[4]["subject"], "没有编码")

    def test_semantic_payload_strips_master_fields_and_recovers_codes(self):
        payload = ac.semantic_payload([
            {"subject_code": "5602", "subject_name": "管理费用", "input": "办公费"},
            {"code": "1002", "input": "银行"},
            {"subject": "5001 主营业务收入", "input": "销售"},
            {"input": "无编码"},
        ])
        self.assertEqual([row.get("subject_code") for row in payload],
                         ["5602", "1002", "5001", None])
        self.assertNotIn("subject_name", payload[0])
        self.assertNotIn("code", payload[1])


if __name__ == "__main__":
    unittest.main()
