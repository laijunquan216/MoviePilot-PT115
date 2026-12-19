import unittest

from support import load_plugin

plugin, _ = load_plugin()
advise = plugin.package_versions.advise
differences = plugin.package_duplicates.differences


def make_row(
    *,
    object_id=1,
    media_type="movie",
    tmdb_id="100",
    year=2024,
    season=None,
    episode=None,
    episodes=None,
    traits=None,
    ffprobe=None,
    conflicts=None,
    exact_keys=None,
    suspect_keys=None,
    dup_hits=None,
    dup_pending=None,
    dup_issues=None,
    target_included=True,
    target_conflicts=None,
    cross_action="add",
    cross_reason="快照未命中，独立新增",
    protected=False,
    version_review=False,
    alias=None,
):
    sources = {
        "index": {"size_bytes": [1024]},
        "filename": {},
    }
    if ffprobe:
        sources["ffprobe"] = ffprobe
    row = {
        "object_id": object_id,
        "identity_confirmed": bool(tmdb_id),
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "year": year,
        "season": season,
        "episode": episode,
        "episodes": episodes,
        "traits": traits or {"height": [1080], "codec": ["HEVC"]},
        "quality": {
            "sources": sources,
            "conflicts": list(conflicts or []),
            "external_subtitles": [],
        },
        "duplicates": {
            "hits": list(dup_hits or []),
            "pending": list(dup_pending or []),
            "issues": list(dup_issues or []),
        },
        "target": {
            "included": target_included,
            "conflicts": list(target_conflicts or []),
        },
        "suggestion": {
            "protected": protected,
            "points": {},
        },
        "version_review": version_review,
        "cross": {
            "action": cross_action,
            "reason": cross_reason,
            "exact_keys": list(exact_keys or []),
            "suspect_keys": list(suspect_keys or []),
        },
    }
    if alias is not None:
        row["alias"] = alias
    return row


class PackageVersionsTests(unittest.TestCase):
    def test_differences_ignores_unordered_sequence_permutation(self):
        left = {"audio": ["zh", "en"], "subtitles": ["chs", "eng"], "height": [2160]}
        right = {"audio": ["en", "zh"], "subtitles": ["eng", "chs"], "height": [2160]}
        self.assertEqual(differences(left, right), {})
        self.assertIn("audio", differences({"audio": ["zh"]}, {"audio": ["zh", "en"]}))

    def test_reordered_traits_do_not_force_coexist_in_version_advice(self):
        base_traits = {
            "height": [2160], "video_bps": [20000], "audio": ["en", "zh"],
            "audio_codec": ["AAC", "FLAC"], "subtitles": ["eng", "chs"],
            "codec": ["HEVC"], "source": ["WEB"],
        }
        peer_traits = {
            "height": [1080], "video_bps": [10000], "audio": ["zh", "en"],
            "audio_codec": ["FLAC", "AAC"], "subtitles": ["chs", "eng"],
            "codec": ["HEVC"], "source": ["WEB"],
        }
        row = make_row(traits=base_traits, ffprobe={"height": [2160], "video_bps": [20000]})
        peer = make_row(object_id=2, alias="lib-1", traits=peer_traits,
                        ffprobe={"height": [1080], "video_bps": [10000]})
        result = advise(row, [], [peer], {}, False)
        self.assertEqual(result["action"], "upgrade")
        self.assertTrue(result["manual_review"])

        keep_result = advise(peer, [], [dict(row, alias="lib-2")], {}, False)
        self.assertEqual(keep_result["action"], "keep")
        self.assertFalse(keep_result["manual_review"])

    def test_real_trait_difference_recommends_coexist(self):
        row = make_row(traits={"height": [2160], "dynamic_range": ["DV"], "codec": ["HEVC"]})
        peer = make_row(object_id=2, alias="lib-1",
                        traits={"height": [2160], "dynamic_range": ["SDR"], "codec": ["HEVC"]})
        result = advise(row, [], [peer], {}, False)
        self.assertEqual(result["action"], "coexist")
        self.assertEqual(result["relation"], "同作品异版")
        self.assertTrue(result["manual_review"])

    def test_exact_duplicate_and_suspected_duplicate(self):
        clean_exact = make_row(exact_keys=["lib-1"])
        res_exact = advise(clean_exact, [], [], {}, False)
        self.assertEqual(res_exact["action"], "skip")
        self.assertEqual(res_exact["relation"], "完全重复")
        self.assertFalse(res_exact["manual_review"])

        conflict_exact = make_row(exact_keys=["lib-1"], suspect_keys=["lib-2"])
        res_conflict = advise(conflict_exact, [], [], {}, False)
        self.assertEqual(res_conflict["action"], "skip")
        self.assertTrue(res_conflict["manual_review"])
        self.assertIn("身份或范围冲突需复核", res_conflict["reason"])

        suspected = make_row(suspect_keys=["lib-3"])
        res_suspect = advise(suspected, [], [], {}, False)
        self.assertEqual(res_suspect["action"], "review")
        self.assertEqual(res_suspect["relation"], "疑似相同")
        self.assertTrue(res_suspect["manual_review"])

    def test_missing_tv_episode_preserves_episode_action(self):
        row = make_row(
            media_type="tv", season=1, episode=2, episodes=[2],
            cross_action="episode", cross_reason="补充库内缺集",
        )
        peer = make_row(
            object_id=2, alias="lib-tv-1", media_type="tv",
            season=1, episode=1, episodes=[1],
        )
        result = advise(row, [], [peer], {}, False)
        self.assertEqual(result["action"], "episode")
        self.assertEqual(result["relation"], "补集")
        self.assertFalse(result["manual_review"])
        self.assertIn("缺集 S1E2", result["reason"])
