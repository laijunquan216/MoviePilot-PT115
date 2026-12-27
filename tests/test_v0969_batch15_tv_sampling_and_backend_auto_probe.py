"""v0.9.69 第十五批回归测试：
1. 剧集规格签名抽样探测：同组只探 1 集样本（优先复用缓存）、异签名/异 DV 声明分开成组、样本不符整组降级绝不放行、电影逐部实探不抽样、未命中池同规格抽样升入待处理；
2. 自动探测触发迁至后端：页面不开时 package_screen 完成由后端 on_done 自动提交 batch_probe(auto_all)、重复回调不重复提交、已有探测运行时不叠加、插件启动对未探测存量扫描自动补触发。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_jobs = _PLUGIN.core_jobs
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

_FFPROBE_4K_HDR_CHS = {
    "streams": [
        {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160, "color_transfer": "smpte2084"},
        {"codec_type": "subtitle", "tags": {"language": "chi"}},
    ]
}

_FFPROBE_PURE_DV_P5 = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "side_data_list": [
                {"side_data_type": "DOVI configuration record", "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}
            ],
        },
        {"codec_type": "subtitle", "tags": {"language": "chi"}},
    ]
}


def _strict_4k_chs_not_pure_dv(name: str, **_kw):
    upper = name.upper()
    has_4k = "2160P" in upper or "4K" in upper
    has_dv = "DV" in upper or "DOVI" in upper or "DOLBY" in upper
    has_hdr = "HDR" in upper
    has_chs = "CHS" in upper or "中字" in name
    if has_4k and has_chs and (not has_dv or has_hdr):
        return {"rule_group": "PT115", "priority_rank": 1, "pri_order": 100, "label": "P1"}
    return None


class V0969Batch15TvSamplingAndBackendAutoProbeTests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def _cfg(self) -> core_config.CoreLoopConfig:
        return core_config.CoreLoopConfig(
            u115_storage="115网盘",
            u115_library_roots=["/影视资源"],
            u115_package_roots=["/电视剧大包"],
            priority_rule_group="PT115",
            auto_probe_after_screen=True,
        )

    def _adapter(self):
        return core_mp_adapter.MPNativeAdapter(
            priority_fn=_strict_4k_chs_not_pure_dv,
            rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
        )

    def _seed_screen_job(self, store, items: list[dict], *, now: int = 1_760_000_000_000) -> str:
        job = core_jobs.create_job(store, "package_screen", now=now)
        core_jobs.finish_job(
            store,
            job["job_id"],
            status="done",
            phase="done",
            progress={"total_files": len(items)},
            result={"items": items, "summary": {"total": len(items)}},
            now=now + 1000,
        )
        return job["job_id"]

    def test_1_tv_same_spec_probes_one_sample_and_derives_siblings_plus_cache_reuse(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": f"ep{i}", "work_key": f"tv:10001:S01E{i:02d}", "media_type": "tv",
                    "tmdb_id": "10001", "title": "繁花", "year": 2023, "season": 1, "episode": i,
                    "decision": "ADD", "probe_verified": False,
                    "name": f"Blossoms.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR.CHS-OurTV.mkv",
                    "source_path": f"/电视剧大包/繁花/S01/Blossoms.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR.CHS-OurTV.mkv",
                    "pickcode": f"pcfh000000000{i}", "sha1": f"shafh{i}", "size": 4_000_000_000,
                }
                for i in range(1, 6)
            ]
            self._seed_screen_job(store, items)
            probe_calls: list[str] = []

            def fake_probe(info: dict) -> dict:
                probe_calls.append(info["source_path"])
                return _FFPROBE_4K_HDR_CHS

            res = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0, probe_fn=fake_probe,
            )
            # 5 集同规格只探 1 次样本，覆盖全部 5 集
            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(res["total_groups"], 1)
            self.assertEqual(res["probed_groups"], 1)
            self.assertEqual(res["verified"], 5)
            self.assertEqual(res["sampled_files"], 4)

            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            self.assertEqual(by_oid["ep1"]["probe_method"], "direct")
            self.assertTrue(by_oid["ep1"]["probe_verified"])
            for i in range(2, 6):
                self.assertEqual(by_oid[f"ep{i}"]["probe_method"], "sampled")
                self.assertIn("S01E01", by_oid[f"ep{i}"]["probe_sample_source"])
                self.assertTrue(by_oid[f"ep{i}"]["probe_verified"])

            # 复用已有缓存：若组内第 3 集已有缓存，重新运行校验 0 次新探测
            for it in items:
                it["probe_verified"] = False
            core_probe.save_cached_probe(
                store, sha1="shafh3", pickcode="pcfh0000000003",
                source_path=items[2]["source_path"],
                probe=core_probe.parse_ffprobe_json(_FFPROBE_4K_HDR_CHS),
            )
            self._seed_screen_job(store, items, now=1_760_000_010_000)
            probe_calls.clear()
            res_cached = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0, probe_fn=fake_probe,
            )
            self.assertEqual(probe_calls, [])
            self.assertEqual(res_cached["cache_hits"], 1)
            self.assertEqual(res_cached["verified"], 5)

    def test_2_different_spec_signatures_split_into_separate_groups(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": "d1", "work_key": "tv:20001:S01E01", "media_type": "tv",
                    "tmdb_id": "20001", "title": "异规格剧", "year": 2024, "season": 1, "episode": 1,
                    "decision": "ADD", "probe_verified": False,
                    "name": "Show.S01E01.2160p.WEB-DL.HEVC.DV.HDR.CHS-GroupA.mkv",
                    "source_path": "/电视剧大包/异规格剧/Show.S01E01.2160p.WEB-DL.HEVC.DV.HDR.CHS-GroupA.mkv",
                    "pickcode": "pcd00000000001", "sha1": "shad1", "size": 4_000_000_000,
                },
                {
                    # 仅 DV 无 HDR（DV_ONLY vs DV+HDR）必须独立成组，绝不可混推绕过 DV 校验
                    "object_id": "d2", "work_key": "tv:20001:S01E02", "media_type": "tv",
                    "tmdb_id": "20001", "title": "异规格剧", "year": 2024, "season": 1, "episode": 2,
                    "decision": "ADD", "probe_verified": False,
                    "name": "Show.S01E02.2160p.WEB-DL.HEVC.DV.CHS-GroupA.mkv",
                    "source_path": "/电视剧大包/异规格剧/Show.S01E02.2160p.WEB-DL.HEVC.DV.CHS-GroupA.mkv",
                    "pickcode": "pcd00000000002", "sha1": "shad2", "size": 4_000_000_000,
                },
                {
                    # 不同发布组 GroupB 必须独立成组
                    "object_id": "d3", "work_key": "tv:20001:S01E03", "media_type": "tv",
                    "tmdb_id": "20001", "title": "异规格剧", "year": 2024, "season": 1, "episode": 3,
                    "decision": "ADD", "probe_verified": False,
                    "name": "Show.S01E03.2160p.WEB-DL.HEVC.DV.HDR.CHS-GroupB.mkv",
                    "source_path": "/电视剧大包/异规格剧/Show.S01E03.2160p.WEB-DL.HEVC.DV.HDR.CHS-GroupB.mkv",
                    "pickcode": "pcd00000000003", "sha1": "shad3", "size": 4_000_000_000,
                },
            ]
            self._seed_screen_job(store, items)
            probe_calls: list[str] = []

            def fake_probe(info: dict) -> dict:
                probe_calls.append(info["source_path"])
                return _FFPROBE_PURE_DV_P5 if "S01E02" in info["source_path"] else _FFPROBE_4K_HDR_CHS

            res = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0, probe_fn=fake_probe,
            )
            self.assertEqual(res["total_groups"], 3)
            self.assertEqual(len(probe_calls), 3)
            self.assertEqual(res["verified"], 2)
            self.assertEqual(res["demoted"], 1)

    def test_3_sample_mismatch_demotes_entire_group_never_passes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": f"p5_{i}", "work_key": f"tv:30001:S01E{i:02d}", "media_type": "tv",
                    "tmdb_id": "30001", "title": "伪HDR纯P5剧", "year": 2024, "season": 1, "episode": i,
                    "decision": "ADD", "probe_verified": False,
                    "name": f"HiddenP5.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR.CHS-BadGrp.mkv",
                    "source_path": f"/电视剧大包/HiddenP5/HiddenP5.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR.CHS-BadGrp.mkv",
                    "pickcode": f"pcp5000000000{i}", "sha1": f"shap5_{i}", "size": 4_000_000_000,
                }
                for i in range(1, 5)
            ]
            self._seed_screen_job(store, items)
            res = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0, probe_fn=lambda _i: _FFPROBE_PURE_DV_P5,
            )
            self.assertEqual(res["total_groups"], 1)
            self.assertEqual(res["verified"], 0)
            self.assertEqual(res["demoted"], 4)
            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            self.assertTrue(all(r["decision"] == "KEEP_IN_PACKAGE" for r in latest["result"]["items"]))

    def test_4_movies_never_sampled_each_probed_individually(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": f"m{i}", "work_key": f"movie:{40000 + i}", "media_type": "movie",
                    "tmdb_id": str(40000 + i), "title": f"电影{i}", "year": 2024,
                    "decision": "ADD", "probe_verified": False,
                    "name": f"Movie{i}.2024.2160p.WEB-DL.HEVC.HDR.CHS-OurTV.mkv",
                    "source_path": f"/电视剧大包/Movies/Movie{i}.2024.2160p.WEB-DL.HEVC.HDR.CHS-OurTV.mkv",
                    "pickcode": f"pcm0000000000{i}", "sha1": f"sham{i}", "size": 8_000_000_000,
                }
                for i in range(1, 3)
            ]
            self._seed_screen_job(store, items)
            calls: list[str] = []

            def fake_probe(info: dict) -> dict:
                calls.append(info["source_path"])
                return _FFPROBE_4K_HDR_CHS

            res = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0, probe_fn=fake_probe,
            )
            self.assertEqual(res["total_groups"], 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(res["sampled_files"], 0)

    def test_5_missing_unmatched_tv_sampling_promotes_group(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": f"mu{i}", "work_key": f"tv:50001:S01E{i:02d}", "media_type": "tv",
                    "tmdb_id": "50001", "title": "内封中字剧", "year": 2024, "season": 1, "episode": i,
                    "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "missing_unmatched",
                    "name": f"InnerSub.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR-OurTV.mkv",
                    "source_path": f"/电视剧大包/InnerSub/InnerSub.S01E{i:02d}.2160p.WEB-DL.HEVC.HDR-OurTV.mkv",
                    "pickcode": f"pcmu000000000{i}", "sha1": f"shamu{i}", "size": 4_000_000_000,
                }
                for i in range(1, 4)
            ]
            self._seed_screen_job(store, items)
            calls: list[str] = []

            def fake_ffprobe(url: str, hdrs: dict):
                calls.append(url)
                return _FFPROBE_4K_HDR_CHS

            res = core_probe.run_safe_batch_probe(
                store, self._cfg(), self._adapter(),
                interval_seconds=0.0,
                stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                ffprobe_fn=fake_ffprobe,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(res["total_groups"], 1)
            self.assertEqual(res["promoted_add"], 3)
            self.assertEqual(res["sampled_files"], 2)

    def test_6_backend_auto_probe_on_done_idempotent_no_stack_and_boot_catchup(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            core_config.save_core_config(store, {
                "u115_storage": "115网盘",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/电视剧大包"],
                "priority_rule_group": "PT115",
                "auto_probe_after_screen": True,
            })

            plugin = _PLUGIN.PT115Orchestrator()
            plugin.get_data_path = lambda: root  # type: ignore[method-assign]
            plugin._store = store
            plugin._enabled = True

            @contextmanager
            def _reuse_store(*args, **kwargs):
                yield store

            plugin._writable_store = _reuse_store  # type: ignore[method-assign]
            plugin._read_store = lambda: store  # type: ignore[method-assign]
            plugin._core_jobs = core_jobs.CoreJobManager(
                write_store_factory=_reuse_store,
                read_store_factory=lambda: store,
            )

            submitted_scopes: list[str] = []

            def spy_start_probe(body: dict | None = None):
                sc = str((body or {}).get("scope") or "")
                submitted_scopes.append(sc)
                return {"job_id": f"bp-{len(submitted_scopes)}", "status": "running", "scope": sc}

            plugin.start_core_batch_probe = spy_start_probe  # type: ignore[method-assign]

            items = [
                {
                    "object_id": "a1", "work_key": "tv:60001:S01E01", "media_type": "tv",
                    "tmdb_id": "60001", "title": "新扫剧", "year": 2024, "season": 1, "episode": 1,
                    "decision": "ADD", "probe_verified": False,
                    "name": "NewShow.S01E01.2160p.HEVC.CHS.mkv",
                    "source_path": "/电视剧大包/NewShow.S01E01.2160p.HEVC.CHS.mkv",
                    "pickcode": "pcns0000000001", "sha1": "shans1", "size": 4_000_000_000,
                }
            ]

            # 1) 页面未打开：package_screen 任务完成 on_done 自动提交 auto_all
            scr_job = plugin._core_jobs.submit(
                "package_screen",
                lambda report, cancel: ({"items": items, "summary": {"total": 1, "add": 1}}, {"message": "done"}),
                on_done=lambda jid, res: plugin._maybe_trigger_auto_probe_after_screen(jid, res),
            )
            for _ in range(100):
                cur = core_jobs.get_job(store, scr_job["job_id"])
                if cur and cur["status"] != "running":
                    break
                sleep(0.05)
            sleep(0.05)
            self.assertEqual(submitted_scopes, ["auto_all"])

            # 2) 重复回调同一 screen_job_id：幂等不重复提交
            dup = plugin._maybe_trigger_auto_probe_after_screen(scr_job["job_id"], {"items": items})
            self.assertFalse(dup["triggered"])
            self.assertEqual(dup["reason"], "already_triggered")
            self.assertEqual(submitted_scopes, ["auto_all"])

            # 3) 已有 batch_probe 在运行：不叠加
            orig_is_running = plugin._core_jobs.is_running
            plugin._core_jobs.is_running = lambda k: "bp-active" if k == "batch_probe" else None  # type: ignore[method-assign]
            busy = plugin._maybe_trigger_auto_probe_after_screen("package_screen-new", {"items": items})
            self.assertFalse(busy["triggered"])
            self.assertEqual(busy["reason"], "already_running")
            plugin._core_jobs.is_running = orig_is_running  # type: ignore[method-assign]

            # 4) 存量补触发：模拟重启后内存集合清空、最近已完成扫描尚未跑过 batch_probe -> 启动自动补触发
            plugin._auto_probed_screen_job_ids.clear()
            catchup = plugin._maybe_catchup_auto_probe_on_boot(store)
            self.assertTrue(catchup["triggered"])
            self.assertEqual(catchup["scope"], "auto_all")
            self.assertEqual(submitted_scopes, ["auto_all", "auto_all"])

            # 5) 独立保存开关接口不覆写其他配置
            saved_off = plugin.save_core_auto_probe({"enabled": False})
            self.assertFalse(saved_off["auto_probe_after_screen"])
            self.assertEqual(saved_off["config"]["u115_storage"], "115网盘")

            # 6) 前端契约：唯一停止按钮、按组进度与补跑入口
            scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
            self.assertEqual(scr_vue.count('@click="stopBatchProbe"'), 1)
            self.assertIn("已探组数", scr_vue)
            self.assertIn("覆盖文件", scr_vue)
            self.assertIn("已探测·抽样推导", scr_vue)
            self.assertIn("一键补跑自动安全探测", scr_vue)
            self.assertIn("/core/config/auto-probe", scr_vue)


if __name__ == "__main__":
    unittest.main()
