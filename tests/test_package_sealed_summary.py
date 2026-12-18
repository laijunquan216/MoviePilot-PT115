import unittest
from support import load_plugin

plugin, _ = load_plugin()
simulation_summary = plugin.package_sealed.simulation_summary


def item(action=None):
    return {
        "identity": "automatic", "tmdb_id": 1, "candidates": [1],
        "media_type": "movie", "episode_checked": False, "protected": False,
        "variant": False, "exact": False, "included": action in ("add", "episode"),
        "mp_status": "matched", "mp_cache_hit": 0, "mp_page_hit": 1,
        "version_review": action in ("review", "upgrade", "coexist"),
        "review": action == "review", "suggestion": "建议入库" if action == "add" else "等待人工确认",
        "classification": {"rule": "电影", "folder": "电影", "conflicts": []},
        "preview": bool(action), "conflicts": [], "actual_eligible": 0,
        "cross_library": "双库快照已比对", "version_advice": ({"action": action} if action else {}),
    }


class SealedSummaryTests(unittest.TestCase):
    def test_version_actions_are_exposed_for_plan_summary(self):
        summary = simulation_summary([item("add"), item("skip"), item("coexist"), item("review")])
        self.assertEqual(summary["version_advice_count"], 4)
        self.assertEqual(summary["version_actions"], {
            "add": 1, "episode": 0, "skip": 1, "review": 1,
            "upgrade": 0, "keep": 0, "coexist": 1,
        })
