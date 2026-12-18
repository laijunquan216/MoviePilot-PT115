import unittest
from support import load_plugin

plugin, _ = load_plugin()
build = plugin.package_preflight.build


class PreflightConflictTests(unittest.TestCase):
    def test_conflict_reason_explains_target_collision(self):
        rows = [
            {"object_id": 1, "target": "/影视资源/电影/A", "version_advice": {"action": "add"},
             "conflicts": ["same_batch_target_conflict"], "realtime_source_verified": True,
             "target_authorized": True, "write_authorized": True},
        ]
        result = build(rows)["1"]
        self.assertFalse(result["allowed"])
        self.assertIn("本批次目标路径冲突", result["reason"])
        self.assertIn("same_batch_target_conflict", result["conflicts"])

    def test_scope_and_existing_library_reasons_are_retained(self):
        rows = [{"object_id": 2, "target": "/other/A", "version_advice": {"action": "skip"},
                 "conflicts": [], "existing_library": True, "realtime_source_verified": True,
                 "target_authorized": True, "write_authorized": True}]
        result = build(rows)["2"]
        self.assertIn("目标路径超出授权范围", result["reason"])
        self.assertIn("命中现有媒体库", result["reason"])
