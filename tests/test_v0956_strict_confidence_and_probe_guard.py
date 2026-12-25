"""v0.9.56 回归测试：
1. evaluate_recognition_confidence 严格规范化精确相等（别名表内精确相等），杜绝续集/衍生作误认正片；
2. suspected 条目经单项探测 _apply_probe_to_item 与免扫重算 recompute_cached_screening（含缓存探测+命中优先级）
   仍强制保持 KEEP_IN_PACKAGE + 疑似识别原因，绝不绕过自动变成 ADD/UPGRADE。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_jobs = _PLUGIN.core_jobs
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe


class V0956StrictConfidenceAndProbeGuardTests(unittest.TestCase):
    def _new_store(self, root: Path) -> Store:
        store = Store(root / "pt115.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_evaluate_confidence_rejects_sequel_and_derivative_substring_matches(self) -> None:
        # 续集/衍生作与正片年份相同但片名仅包含不相等 -> 必须 rejected，绝不 confirmed
        self.assertEqual(
            core_mp_adapter.evaluate_recognition_confidence(
                "唐山大兄", 1971, {"tmdb_id": "101", "title": "唐山大兄续集", "year": 1971},
            ),
            "rejected",
        )
        self.assertEqual(
            core_mp_adapter.evaluate_recognition_confidence(
                "少林寺", 1982, {"tmdb_id": "102", "title": "少林寺传奇", "year": 1982},
            ),
            "rejected",
        )
        # 别名表内规范化精确相等 + 年份双吻合 -> confirmed
        mi_alias = SimpleNamespace(title="The Big Boss", names=["唐山大兄", "Fists of Fury"])
        self.assertEqual(
            core_mp_adapter.evaluate_recognition_confidence(
                "唐山大兄", 1971, {"tmdb_id": "103", "title": "The Big Boss", "year": 1971, "mediainfo": mi_alias},
            ),
            "confirmed",
        )

    def test_2_suspected_cannot_be_promoted_by_probe_or_cached_recompute(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=lambda p: {
                    "media_type": "movie",
                    "tmdb_id": "222",
                    "title": "醉拳",
                    "year": 1978,
                    "confidence": "suspected",
                },
                priority_fn=lambda *a, **kw: {"rank": 1, "pri_order": 100, "label": "P1", "rule_group": "PT115"},
            )
            probe_data = {
                "resolution": 2160,
                "resolution_label": "2160p",
                "codec_tag": "HEVC",
                "hdr": False,
                "dolby_vision": False,
                "has_chinese_sub": True,
                "synthesized_tags": "2160p HEVC 中字",
            }
            item = {
                "object_id": "obj_sus_1",
                "provider_id": "obj_sus_1",
                "pickcode": "pcSus1",
                "sha1": "sha1sus1",
                "size": 2_000_000_000,
                "name": "醉拳.mkv",
                "source_path": "/大包/醉拳.mkv",
                "work_key": "movie:222",
                "media_type": "movie",
                "tmdb_id": "222",
                "title": "醉拳",
                "year": 1978,
                "confidence": "suspected",
                "decision": "KEEP_IN_PACKAGE",
                "keep_reason_code": "unrecognized_or_excluded",
                "reason": "疑似识别：《醉拳》(1978) [TMDB 222]",
            }

            # 2a. 直接走 _apply_probe_to_item（单项/批量探测路径）命中 P1 优先级，依然保持 KEEP_IN_PACKAGE
            probed = core_probe._apply_probe_to_item(store, item, probe_data, cfg, adapter)
            self.assertEqual(probed["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(probed["confidence"], "suspected")
            self.assertIsNone(probed["target"])
            self.assertIn("疑似识别", probed["reason"])

            # 2b. 写入缓存探测并走 recompute_cached_screening(recompute_all=True)，依然保持 KEEP_IN_PACKAGE
            core_probe.save_cached_probe(
                store,
                sha1="sha1sus1",
                pickcode="pcSus1",
                source_path="/大包/醉拳.mkv",
                probe=probe_data,
            )
            job = core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            core_jobs.finish_job(
                store,
                job["job_id"],
                status="done",
                phase="done",
                progress={"total_files": 1},
                result={"items": [item], "summary": {"total": 1, "keep_in_package": 1}},
                now=1_760_000_001_000,
            )
            recomputed = core_probe.recompute_cached_screening(
                store, cfg, adapter, recompute_all=True,
            )
            rec_item = recomputed["result"]["items"][0]
            self.assertEqual(rec_item["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(rec_item["confidence"], "suspected")
            self.assertIsNone(rec_item["target"])
            self.assertIn("疑似识别", rec_item["reason"])


if __name__ == "__main__":
    unittest.main()
