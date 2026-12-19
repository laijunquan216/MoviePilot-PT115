import unittest

from core_loop_fixture import (
    VPS_EQUIVALENT_CATEGORIES,
    VPS_EQUIVALENT_CORE_CONFIG,
    VPS_EQUIVALENT_RULE_GROUPS,
    evaluate_fixture_rule_group,
)


class M1CoreLoopFixtureTests(unittest.TestCase):
    def test_fixture_covers_multi_categories_and_p1_to_p12_priority_rules(self):
        self.assertGreaterEqual(len(VPS_EQUIVALENT_CATEGORIES["movie"]), 4)
        self.assertGreaterEqual(len(VPS_EQUIVALENT_CATEGORIES["tv"]), 4)
        self.assertEqual(len(VPS_EQUIVALENT_RULE_GROUPS[0]["tiers"]), 12)
        self.assertFalse(VPS_EQUIVALENT_CORE_CONFIG["real_115_write_enabled"])

        # P1 (2160p + 中字 + REMUX) 优于 P7 (1080p + 中字 + WEB-DL + HEVC)
        p1 = evaluate_fixture_rule_group("Movie.2024.2160p.REMUX.CHS.HEVC.mkv")
        p7 = evaluate_fixture_rule_group("Movie.2024.1080p.WEB-DL.CHS.H265.mkv")
        self.assertEqual(p1["label"], "P1")
        self.assertEqual(p1["pri_order"], 100)
        self.assertEqual(p7["label"], "P7")
        self.assertEqual(p7["pri_order"], 94)
        self.assertGreater(p1["pri_order"], p7["pri_order"])

        # 排除蓝光原盘与杜比视界
        self.assertIsNone(evaluate_fixture_rule_group("Movie.2024.2160p.BDMV.原盘.CHS.mkv"))
        self.assertIsNone(evaluate_fixture_rule_group("Movie.2024.2160p.REMUX.DV.CHS.mkv"))
        self.assertIsNone(evaluate_fixture_rule_group("Movie.2024.720p.HDTV.mkv"))
