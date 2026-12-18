import unittest
from types import SimpleNamespace

from support import load_plugin
plugin, _ = load_plugin()
compare_versions = plugin.package_cross.compare_versions
_quality_value_equal = plugin.package_cross._quality_value_equal


def row(**traits):
    quality = traits.pop("quality", {"conflicts": [], "external_subtitles": []})
    return {"traits": traits, "quality": quality}


class VersionDecisionTests(unittest.TestCase):
    def test_quality_lists_are_order_insensitive(self):
        self.assertTrue(_quality_value_equal(["AAC", "FLAC"], ["FLAC", "AAC"]))
        self.assertTrue(_quality_value_equal((2, 1), [1, 2]))
        self.assertFalse(_quality_value_equal(["AAC"], ["AAC", "FLAC"]))

    def test_reordered_tracks_do_not_force_coexistence(self):
        base = row(height=[2160], video_bps=[20], audio=["en", "zh"], audio_codec=["AAC"],
                   audio_tracks=[2], channels=[6], dynamic_range=["HDR"], subtitles=["zh"],
                   external_subtitles=[], bit_depth=[10], source=["WEB"], codec=["HEVC"])
        peer = row(height=[1080], video_bps=[10], audio=["zh", "en"], audio_codec=["AAC"],
                   audio_tracks=[2], channels=[6], dynamic_range=["HDR"], subtitles=["zh"],
                   external_subtitles=[], bit_depth=[10], source=["WEB"], codec=["HEVC"])
        action, reason = compare_versions(base, [peer])
        self.assertEqual(action, "upgrade")
        self.assertIn("分辨率或码率更高", reason)
