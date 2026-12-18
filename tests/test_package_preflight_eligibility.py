import unittest
from support import load_plugin

plugin, _ = load_plugin()
build = plugin.package_preflight.build


class PreflightEligibilityTests(unittest.TestCase):
    def base(self, **extra):
        value = {"object_id": 1, "target": "/影视资源/电影/A",
                 "version_advice": {"action": "add", "relation": "独立新增"},
                 "conflicts": [], "realtime_source_verified": True,
                 "target_authorized": True, "write_authorized": True}
        value.update(extra)
        return value

    def test_actual_eligible_zero_is_explicitly_forbidden(self):
        result = build([self.base()])["1"]
        self.assertEqual(result["actual_eligible"], 0)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["execution_status"], "forbidden_actual_eligible_zero")
        self.assertIn("执行资格为0", result["conflict_reason"])

    def test_conflict_forces_zero_even_when_identity_is_eligible(self):
        result = build([self.base(actual_eligible=True, conflicts=["same_batch_target_conflict"])])["1"]
        self.assertEqual(result["actual_eligible"], 0)
        self.assertEqual(result["execution_status"], "forbidden_actual_eligible_zero")
        self.assertIn("本批次目标路径冲突", result["conflict_reason"])

    def test_readonly_plan_never_allows_execution(self):
        result = build([self.base(actual_eligible=True)])["1"]
        self.assertEqual(result["actual_eligible"], 1)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["execution_status"], "forbidden_readonly_preflight")
