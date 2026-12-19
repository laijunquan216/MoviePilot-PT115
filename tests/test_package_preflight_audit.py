import unittest

from support import load_plugin

plugin, _ = load_plugin()
build = plugin.package_preflight.build
summarize = plugin.package_preflight.summarize


class PreflightAuditTests(unittest.TestCase):
    def test_upstream_chinese_conflicts_and_coexist_suspected_are_auditable(self):
        rows = [
            {
                "object_id": 10,
                "target": "/PT115测试/媒体库/电影/Movie (2024)/Movie (2024).mkv",
                "version_advice": {"action": "coexist", "relation": "同作品异版", "manual_review": True},
                "conflicts": ["包内目标重名", "版本待复核"],
                "realtime_source_verified": True,
                "target_authorized": True,
                "write_authorized": True,
                "actual_eligible": True,
            },
            {
                "object_id": 11,
                "target": "/PT115测试/媒体库/电影/Other (2024)/Other (2024).mkv",
                "version_advice": {"action": "review", "relation": "疑似相同", "manual_review": True},
                "conflicts": [],
                "realtime_source_verified": True,
                "target_authorized": True,
                "write_authorized": True,
                "actual_eligible": True,
            },
            {
                "object_id": 12,
                "target": "/PT115测试/媒体库/电影/Dup (2024)/Dup (2024).mkv",
                "version_advice": {"action": "skip", "relation": "完全重复", "manual_review": False},
                "conflicts": [],
                "existing_library": True,
                "realtime_source_verified": True,
                "target_authorized": True,
                "write_authorized": True,
                "actual_eligible": True,
            },
        ]
        plan = build(rows, allowed_prefixes=("/PT115测试/媒体库/",))

        self.assertNotIn("target_out_of_scope", plan["10"]["conflicts"])
        self.assertIn("包内目标重名", plan["10"]["conflict_reason"])
        self.assertIn("多版本共存待人工复核", plan["10"]["conflict_reason"])
        self.assertEqual(plan["10"]["actual_eligible"], 0)
        self.assertTrue(plan["10"]["manual_review"])

        self.assertIn("疑似重复待核", plan["11"]["conflict_reason"])
        self.assertIn("版本决策待人工复核", plan["11"]["conflict_reason"])
        self.assertEqual(plan["11"]["actual_eligible"], 0)
        self.assertTrue(plan["11"]["manual_review"])

        self.assertIn("命中完全重复对象", plan["12"]["conflict_reason"])
        self.assertIn("命中现有媒体库", plan["12"]["conflict_reason"])
        self.assertEqual(plan["12"]["actual_eligible"], 0)

        summary = summarize(plan)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["allowed"], 0)
        self.assertEqual(summary["passed"], 0)
        self.assertEqual(summary["execution_forbidden"], 3)
        self.assertEqual(summary["manual_review"], 3)
        self.assertEqual(summary["actions"], {"coexist": 1, "review": 1, "skip": 1})

    def test_clean_readonly_row_has_empty_conflict_reason_and_remains_forbidden(self):
        rows = [{
            "object_id": 1,
            "target": "/影视资源/电影/Clean (2024)/Clean (2024).mkv",
            "version_advice": {"action": "add", "relation": "独立新增", "manual_review": False},
            "conflicts": [],
            "realtime_source_verified": True,
            "target_authorized": True,
            "write_authorized": True,
            "actual_eligible": True,
        }]
        result = build(rows)["1"]
        self.assertEqual(result["actual_eligible"], 1)
        self.assertFalse(result["allowed"])
        self.assertFalse(result["passed"])
        self.assertFalse(result["manual_review"])
        self.assertEqual(result["execution_status"], "forbidden_readonly_preflight")
        self.assertEqual(result["conflict_reason"], "")
        self.assertIn("仅生成只读计划", result["reason"])
