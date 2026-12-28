"""v0.9.92 第三十一批回归测试：消除执行主循环 O(N²) 退化（门禁跳过冗余 recommend_target、按批次查台账、resolve_media_subpath O(1) 前缀切分与批末计时）。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import monotonic, time
from unittest.mock import patch

from support import load_plugin


plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_ledger = plugin_mod.core_ledger
core_mp_adapter = plugin_mod.core_mp_adapter
core_probe = plugin_mod.core_probe


class _CountingAdapter:
    def __init__(self, rule_def: str = "(!DOLBY | HDR) & CNSUB") -> None:
        self.rule_def = rule_def
        self.recommend_calls = 0

    def list_rule_groups(self) -> list[dict]:
        return [{"name": "默认规则", "rule_string": self.rule_def}]

    def evaluate_priority(self, name, *, description="", rule_group="", **kwargs):
        text = f"{name} {description}".upper()
        if ("2160P" in text or "4K" in text) and "HDR" in text:
            return {"rule_group": rule_group, "rank": 1, "pri_order": 1, "label": "P1"}
        return None

    def recommend_target(self, source_path, rec, **kwargs):
        self.recommend_calls += 1
        return {"target_path": f"/影视资源/电视剧/测试剧集/Season 1/{PurePosixPath(source_path).name}"}

    def scrape_strm(self, local_strm_path, recognition):
        return {"scraped": True}


def _seed_large_ledger(store, count: int) -> None:
    now_ms = int(time() * 1000)
    rows = []
    for i in range(count):
        show = i // 30
        ep = (i % 30) + 1
        rows.append((
            f"tv:{100000 + show}:S01E{ep:02d}",
            "tv",
            str(100000 + show),
            f"已入库剧集 {show}",
            2024,
            1,
            ep,
            f"lib-oid-{i}",
            f"lib-oid-{i}",
            f"lib-pc-{i}",
            "",
            1_000_000_000,
            f"/影视资源/电视剧/国产剧/已入库剧集 {show} (2024)/Season 1/S01E{ep:02d}.mkv",
            "默认规则",
            1,
            "P1",
            1,
            f"/strm/电视剧/国产剧/已入库剧集 {show} (2024)/Season 1/S01E{ep:02d}.strm",
            "present",
            "电视剧",
            "国产剧",
            "",
            f"S01E{ep:02d}.mkv",
            now_ms,
        ))
    with store.write() as db:
        core_ledger.ensure_ledger_schema(db)
        db.executemany(
            """
            INSERT OR REPLACE INTO core_library_ledger(
                work_key, media_type, tmdb_id, title, year, season, episode,
                object_id, provider_id, pickcode, sha1, size, cloud_path,
                rule_group, priority_rank, priority_label, pri_order,
                strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )


class Batch31ExecPerfON2FixTests(unittest.TestCase):
    def test_1_verify_gate_skips_recommend_target_while_keeping_all_guards(self) -> None:
        """执行前探测门跳过冗余 recommend_target，但纯 DV P5 硬守卫、suspected 守卫与 DV+HDR 放行完全保持不变。"""
        with TemporaryDirectory() as tmp:
            store = plugin_mod.Store(Path(tmp) / "pt115.sqlite3")
            store.start()
            try:
                cfg = core_config.CoreLoopConfig(
                    u115_storage="u115",
                    u115_library_roots=["/影视资源"],
                    priority_rule_group="默认规则",
                    real_115_write_enabled=True,
                )
                adapter = _CountingAdapter()

                # 1) 合法 DV+HDR P8.1 + 内封中字 → 放行，recommend_target 调用次数 = 0
                ok_task = {
                    "object_id": "oid-ok",
                    "pickcode": "pc-ok",
                    "source_path": "/电视剧大包/剧集A/S01E01.2160p.DV.HDR.mkv",
                    "work_key": "tv:90001:S01E01",
                    "media_type": "tv",
                    "tmdb_id": "90001",
                    "title": "剧集A",
                    "year": 2025,
                    "season": 1,
                    "episode": 1,
                    "decision": "ADD",
                    "probe_verified": True,
                    "probe_info": {
                        "resolution": 2160,
                        "resolution_label": "4K/2160p",
                        "codec": "hevc",
                        "codec_tag": "x265",
                        "dolby_vision": True,
                        "dv_profile": 8,
                        "dv_bl_signal_compatibility_id": 1,
                        "pure_dv": False,
                        "hdr": True,
                        "has_chinese_sub": True,
                    },
                    "target": {"target_path": "/影视资源/电视剧/剧集A/Season 1/S01E01.mkv"},
                }
                gate_ok, reason, _ = core_probe.verify_task_before_live_execute(
                    store, ok_task, cfg, adapter, ledger_by_work={}, rule_exclusions={"dolby_pure"},
                )
                self.assertTrue(gate_ok, reason)
                self.assertEqual(adapter.recommend_calls, 0)

                # 2) 父目录带 HDR+中字，但文件实测纯 DV P5 → 必须拦截，recommend_target 仍为 0
                p5_task = {
                    **ok_task,
                    "object_id": "oid-p5",
                    "pickcode": "pc-p5",
                    "source_path": "/电视剧大包/【4K内置中字 HDR】剧集A/S01E02.2160p.DV.mkv",
                    "work_key": "tv:90001:S01E02",
                    "episode": 2,
                    "probe_info": {
                        "resolution": 2160,
                        "resolution_label": "4K/2160p",
                        "codec": "hevc",
                        "codec_tag": "x265",
                        "dolby_vision": True,
                        "dv_profile": 5,
                        "dv_bl_signal_compatibility_id": 0,
                        "pure_dv": True,
                        "hdr": False,
                        "has_chinese_sub": True,
                    },
                }
                gate_p5, reason_p5, updated_p5 = core_probe.verify_task_before_live_execute(
                    store, p5_task, cfg, adapter, ledger_by_work={}, rule_exclusions={"dolby_pure"},
                )
                self.assertFalse(gate_p5)
                self.assertIn("纯杜比视界", reason_p5)
                self.assertFalse(bool((updated_p5 or {}).get("manual_eligible")))
                self.assertEqual(adapter.recommend_calls, 0)

                # 3) suspected 疑似识别即使参数达标仍必须拦截，recommend_target 仍为 0
                sus_task = {**ok_task, "object_id": "oid-sus", "pickcode": "pc-sus", "confidence": "suspected"}
                gate_sus, reason_sus, _ = core_probe.verify_task_before_live_execute(
                    store, sus_task, cfg, adapter, ledger_by_work={}, rule_exclusions={"dolby_pure"},
                )
                self.assertFalse(gate_sus)
                self.assertIn("疑似识别", reason_sus)
                self.assertEqual(adapter.recommend_calls, 0)

                # 4) 假 4K / 实测无 HDR（文件名标 2160p HDR 但实测 720p 无 HDR）必须被探测门拦截，recommend_target 仍为 0
                fake4k_task = {
                    **ok_task,
                    "object_id": "oid-fake4k",
                    "pickcode": "pc-fake4k",
                    "probe_info": {
                        "resolution": 720,
                        "resolution_label": "720p",
                        "codec": "h264",
                        "codec_tag": "x264",
                        "dolby_vision": False,
                        "pure_dv": False,
                        "hdr": False,
                        "has_chinese_sub": True,
                    },
                }
                gate_f4k, reason_f4k, _ = core_probe.verify_task_before_live_execute(
                    store, fake4k_task, cfg, adapter, ledger_by_work={}, rule_exclusions={"dolby_pure"},
                )
                self.assertFalse(gate_f4k)
                self.assertIn("未命中", reason_f4k)
                self.assertEqual(adapter.recommend_calls, 0)
            finally:
                store.stop()

    def test_2_scoped_ledger_load_and_constant_time_with_large_ledger(self) -> None:
        """15,000 行台账下执行 100 项：仅按批次查台账、不触发全表加载，batch_init + pre_probe 恒定在亚秒级。"""
        with TemporaryDirectory() as tmp:
            store = plugin_mod.Store(Path(tmp) / "pt115.sqlite3")
            store.start()
            try:
                _seed_large_ledger(store, 15_000)

                # 验证 _load_ledger_map_for_works 只返回本批次命中的 work_key
                hit_map = core_ledger._load_ledger_map_for_works(
                    store, ["tv:100000:S01E01", "tv:100001:S01E05", "tv:999999:S01E01"],
                )
                self.assertEqual(set(hit_map.keys()), {"tv:100000:S01E01", "tv:100001:S01E05"})

                cfg = core_config.CoreLoopConfig(
                    u115_storage="u115",
                    u115_library_roots=["/影视资源"],
                    local_strm_root=str(Path(tmp) / "strm"),
                    strm_helper_origin="http://127.0.0.1:8000",
                    priority_rule_group="默认规则",
                    real_115_write_enabled=True,
                )
                adapter = _CountingAdapter()

                tasks = []
                initial_files = {}
                for i in range(100):
                    src = f"/电视剧大包/新剧/Season 1/S01E{i + 1:03d}.2160p.DV.HDR.mkv"
                    dst = f"/影视资源/电视剧/新剧 (2025)/Season 1/S01E{i + 1:03d}.mkv"
                    initial_files[src] = {"size": 1000, "fileid": f"fid{i}", "pickcode": f"pc{i}"}
                    tasks.append({
                        "object_id": f"fid{i}",
                        "provider_id": f"fid{i}",
                        "pickcode": f"pc{i}",
                        "source_path": src,
                        "work_key": f"tv:299999:S01E{i + 1:03d}",
                        "media_type": "tv",
                        "tmdb_id": "299999",
                        "title": "新剧",
                        "year": 2025,
                        "season": 1,
                        "episode": i + 1,
                        "decision": "ADD",
                        "probe_verified": True,
                        "probe_info": {
                            "resolution": 2160,
                            "resolution_label": "4K/2160p",
                            "codec": "hevc",
                            "codec_tag": "x265",
                            "dolby_vision": True,
                            "dv_profile": 8,
                            "dv_bl_signal_compatibility_id": 1,
                            "pure_dv": False,
                            "hdr": True,
                            "has_chinese_sub": True,
                        },
                        "target": {"target_path": dst},
                    })

                storage = core_executor.SandboxCloudStorage(initial_files)
                storage.is_real_storage = True

                with patch.object(core_executor, "_load_ledger_maps", side_effect=AssertionError("不应全表加载台账")):
                    t0 = monotonic()
                    res = core_executor.execute_core_tasks(
                        store,
                        tasks,
                        cfg,
                        adapter,
                        storage=storage,
                        dry_run=False,
                        pre_exec_probe=True,
                    )
                    elapsed = monotonic() - t0

                self.assertEqual(res["counts"]["done"], 100)
                self.assertEqual(res["counts"]["failed"], 0)
                self.assertEqual(adapter.recommend_calls, 0)
                timing = res.get("timing") or {}
                self.assertIn("batch_init_s", timing)
                self.assertIn("pre_probe_s", timing)
                self.assertLess(timing["batch_init_s"], 0.5, f"batch_init 过慢: {timing}")
                self.assertLess(timing["batch_init_s"] + timing["pre_probe_s"], 5.0, f"init+pre_probe 过慢: {timing}")
                self.assertLess(elapsed, 15.0)
            finally:
                store.stop()

    def test_3_resolve_media_subpath_fast_prefix_semantics_and_speed(self) -> None:
        """resolve_media_subpath 20,000 条现有路径下语义不变且耗时在毫秒级。"""
        existing = [
            f"/影视资源/电视剧/国产剧/剧集{i}/Season 1/S01E01.mkv"
            for i in range(19_998)
        ] + [
            "/影视资源/电影/华语电影/无间道 (2002)/无间道.mkv",
            "/影视资源/纪录片/地球脉动/S01E01.mkv",
        ]
        t0 = monotonic()
        sub_movie = core_mp_adapter.resolve_media_subpath(
            "movie", "华语电影", "/影视资源", mp_dirs=[], existing_paths=existing,
        )
        sub_doc = core_mp_adapter.resolve_media_subpath(
            "tv", "纪录片", "/影视资源", mp_dirs=[], existing_paths=existing,
        )
        sub_tv = core_mp_adapter.resolve_media_subpath(
            "tv", "国产剧", "/影视资源", mp_dirs=[], existing_paths=existing,
        )
        elapsed = monotonic() - t0

        self.assertEqual(sub_movie, "电影/华语电影")
        self.assertEqual(sub_doc, "纪录片")
        self.assertEqual(sub_tv, "电视剧/国产剧")
        self.assertLess(elapsed, 0.2, f"resolve_media_subpath 20k 路径耗时过高: {elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
