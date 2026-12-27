"""v0.9.70 第十六批回归测试：
1. 父目录含 HDR+内置中字、文件实测纯 DV P5 -> 无条件降级 KEEP_IN_PACKAGE（规则排除栏、manual_eligible=False），父目录标签绝不掩盖；
2. 父目录无 HDR、文件实测 DV+HDR P8.1 -> 正常放行 ADD；
3. 剧集抽样组样本纯 P5（即使父目录带 HDR）-> 整组降级，0 放行；
4. 存量清扫 sweep_pure_dv_in_latest_screening 利用已有 probe_info/缓存把已误判 ADD 的纯 P5 降回，0 次 115 请求，不影响 P8.1；
5. 执行前探测门 verify_task_before_live_execute 在父目录带 HDR 时仍严格拦截纯 P5。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_jobs = _PLUGIN.core_jobs
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe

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
        }
    ]
}

_FFPROBE_DV_HDR_P81 = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "color_transfer": "smpte2084",
            "side_data_list": [
                {"side_data_type": "DOVI configuration record", "dv_profile": 8, "dv_bl_signal_compatibility_id": 1}
            ],
        },
        {"codec_type": "subtitle", "tags": {"language": "chi"}},
    ]
}


def _mp_like_priority_using_description(name: str, **kw):
    """模拟真实 MP 优先级求值：同时结合 file_name 与 description(parent_name) 判断 4K/中字/(!DOLBY|HDR)。"""
    combined = f"{name} {kw.get('description') or ''}"
    upper = combined.upper()
    has_4k = "2160P" in upper or "4K" in upper
    has_dv = "DV" in upper or "DOVI" in upper or "DOLBY" in upper
    has_hdr = "HDR" in upper
    has_chs = "CHS" in upper or "中字" in combined
    if has_4k and has_chs and (not has_dv or has_hdr):
        return {"rule_group": "PT115", "priority_rank": 3, "pri_order": 98, "label": "P3"}
    return None


class V0970Batch16PureDvHardGuardTests(unittest.TestCase):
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
        )

    def _adapter(self):
        return core_mp_adapter.MPNativeAdapter(
            priority_fn=_mp_like_priority_using_description,
            rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
        )

    def test_1_parent_hdr_and_cnsub_cannot_mask_pure_dv_p5(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
            item = {
                "object_id": "s01e16",
                "work_key": "tv:280001:S01E16",
                "media_type": "tv",
                "tmdb_id": "280001",
                "title": "神国之上",
                "year": 2025,
                "season": 1,
                "episode": 16,
                "decision": "ADD",
                "name": "Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                "source_path": (
                    "/电视剧大包/【4K国语内置中字】神国之上.第1季全.Over.the.Divine.Realms.S01.2025.2160p.WEB-DL.H265.HDR.AAC/"
                    "Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv"
                ),
                "size": 3_000_000_000,
            }
            # 即使测试用“始终返回 P3”的极端求值器，硬守卫也必须无条件降级纯 P5
            always_p3_adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=lambda *a, **kw: {"rule_group": "PT115", "priority_rank": 3, "pri_order": 98, "label": "P3"},
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
            )
            for adapter in (self._adapter(), always_p3_adapter):
                out = core_probe._apply_probe_to_item(store, item, p5, self._cfg(), adapter)
                self.assertEqual(out["decision"], "KEEP_IN_PACKAGE")
                self.assertEqual(out["keep_reason_code"], "unrecognized_or_excluded")
                self.assertFalse(out["manual_eligible"])
                self.assertIsNone(out["priority"])
                self.assertIn("纯杜比视界无 HDR", out["reason"])

    def test_2_dv_hdr_p81_without_parent_hdr_passes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
            item = {
                "object_id": "p81_e01",
                "work_key": "tv:280002:S01E01",
                "media_type": "tv",
                "tmdb_id": "280002",
                "title": "兼容杜比剧",
                "year": 2025,
                "season": 1,
                "episode": 1,
                "decision": "ADD",
                "name": "CompatDv.S01E01.2025.2160p.WEB-DL.H265.DV.CHS.mkv",
                "source_path": "/电视剧大包/普通剧目录/CompatDv.S01E01.2025.2160p.WEB-DL.H265.DV.CHS.mkv",
                "size": 3_000_000_000,
            }
            out = core_probe._apply_probe_to_item(store, item, p81, self._cfg(), self._adapter())
            self.assertEqual(out["decision"], "ADD")
            self.assertTrue(out["probe_verified"])

    def test_3_sampled_group_with_parent_hdr_demotes_all_episodes(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            items = [
                {
                    "object_id": f"sg{i}",
                    "work_key": f"tv:280003:S01E{i:02d}",
                    "media_type": "tv",
                    "tmdb_id": "280003",
                    "title": "神国之上",
                    "year": 2025,
                    "season": 1,
                    "episode": i,
                    "decision": "ADD",
                    "probe_verified": False,
                    "name": f"Over.the.Divine.Realms.S01E{i:02d}.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                    "source_path": (
                        f"/电视剧大包/【4K国语内置中字】神国之上.S01.2160p.HDR/"
                        f"Over.the.Divine.Realms.S01E{i:02d}.2025.2160p.WEB-DL.H265.DV.AAC.mkv"
                    ),
                    "pickcode": f"pcsg000000000{i}",
                    "sha1": f"shasg{i}",
                    "size": 3_000_000_000,
                }
                for i in range(1, 5)
            ]
            job = core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            core_jobs.finish_job(
                store, job["job_id"], status="done", phase="done",
                progress={"total_files": 4},
                result={"items": items, "summary": {"total": 4, "add": 4}},
                now=1_760_000_001_000,
            )
            res = core_probe.run_actionable_verify_probe(
                store, self._cfg(), self._adapter(), interval_seconds=0.0,
                probe_fn=lambda _info: _FFPROBE_PURE_DV_P5,
            )
            self.assertEqual(res["total_groups"], 1)
            self.assertEqual(res["verified"], 0)
            self.assertEqual(res["demoted"], 4)
            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            self.assertTrue(all(r["decision"] == "KEEP_IN_PACKAGE" for r in latest["result"]["items"]))

    def test_4_sweep_demotes_existing_misclassified_pure_dv_with_zero_115_requests(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
            p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
            items = [
                {
                    "object_id": "mis_p5",
                    "work_key": "tv:280001:S01E16",
                    "media_type": "tv",
                    "tmdb_id": "280001",
                    "title": "神国之上",
                    "year": 2025,
                    "season": 1,
                    "episode": 16,
                    "decision": "ADD",
                    "probe_verified": True,
                    "probe_info": p5,
                    "name": "Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                    "source_path": "/电视剧大包/【4K国语内置中字】神国之上.S01.2160p.HDR/Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                    "size": 3_000_000_000,
                },
                {
                    "object_id": "ok_p81",
                    "work_key": "tv:280002:S01E01",
                    "media_type": "tv",
                    "tmdb_id": "280002",
                    "title": "兼容杜比剧",
                    "year": 2025,
                    "season": 1,
                    "episode": 1,
                    "decision": "ADD",
                    "probe_verified": True,
                    "probe_info": p81,
                    "name": "CompatDv.S01E01.2025.2160p.WEB-DL.H265.DV.CHS.mkv",
                    "source_path": "/电视剧大包/普通剧目录/CompatDv.S01E01.2025.2160p.WEB-DL.H265.DV.CHS.mkv",
                    "size": 3_000_000_000,
                },
            ]
            job = core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            core_jobs.finish_job(
                store, job["job_id"], status="done", phase="done",
                progress={"total_files": 2},
                result={"items": items, "summary": {"total": 2, "add": 2}},
                now=1_760_000_001_000,
            )

            sweep_res = core_probe.sweep_pure_dv_in_latest_screening(store, self._cfg(), self._adapter())
            self.assertTrue(sweep_res["swept"])
            self.assertEqual(sweep_res["demoted_count"], 1)
            self.assertEqual(sweep_res["demoted_object_ids"], ["mis_p5"])
            self.assertEqual(sweep_res["real_115_writes"], 0)

            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            self.assertEqual(by_oid["mis_p5"]["decision"], "KEEP_IN_PACKAGE")
            self.assertFalse(by_oid["mis_p5"]["manual_eligible"])
            self.assertEqual(by_oid["ok_p81"]["decision"], "ADD")

    def test_5_pre_exec_probe_gate_blocks_pure_dv_despite_parent_hdr(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            task = {
                "object_id": "exec_p5",
                "work_key": "tv:280001:S01E16",
                "media_type": "tv",
                "tmdb_id": "280001",
                "title": "神国之上",
                "year": 2025,
                "season": 1,
                "episode": 16,
                "decision": "ADD",
                "name": "Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                "source_path": "/电视剧大包/【4K国语内置中字】神国之上.S01.2160p.HDR/Over.the.Divine.Realms.S01E16.2025.2160p.WEB-DL.H265.DV.AAC.mkv",
                "pickcode": "pcep5000000001",
                "sha1": "shaep5",
                "size": 3_000_000_000,
            }
            ok, reason, updated = core_probe.verify_task_before_live_execute(
                store, task, self._cfg(), self._adapter(),
                probe_fn=lambda _info: _FFPROBE_PURE_DV_P5,
            )
            self.assertFalse(ok)
            self.assertIn("纯杜比视界", reason)
            self.assertEqual(updated["decision"], "KEEP_IN_PACKAGE")

    def test_6_suspected_with_parent_hdr_and_pure_dv_p5_disables_manual_eligible(self) -> None:
        """suspected + 父目录 HDR + 实测纯 DV P5 → KEEP_IN_PACKAGE 且 manual_eligible=False；
        suspected + DV+HDR P8.1 保持 KEEP_IN_PACKAGE 且 manual_eligible=True（人工确认路径不变）。
        """
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
            p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
            sus_p5 = {
                "object_id": "sus_p5",
                "work_key": "movie:280009",
                "media_type": "movie",
                "tmdb_id": "280009",
                "title": "疑似纯杜比片",
                "year": 2025,
                "confidence": "suspected",
                "decision": "KEEP_IN_PACKAGE",
                "manual_eligible": True,
                "name": "SuspectedPureDV.2160p.WEB-DL.H265.DV.AAC.mkv",
                "source_path": "/大包/【4K国语内置中字】疑似纯杜比片.2160p.HDR/SuspectedPureDV.2160p.WEB-DL.H265.DV.AAC.mkv",
                "size": 4_000_000_000,
            }
            updated_p5 = core_probe._apply_probe_to_item(store, sus_p5, p5, self._cfg(), self._adapter())
            self.assertEqual(updated_p5["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(updated_p5["keep_reason_code"], "unrecognized_or_excluded")
            self.assertFalse(updated_p5["manual_eligible"])
            self.assertIn("纯杜比视界", updated_p5["reason"])

            sus_p81 = {
                **sus_p5,
                "object_id": "sus_p81",
                "name": "SuspectedP81.2160p.WEB-DL.H265.DV.CHS.mkv",
                "source_path": "/大包/普通目录/SuspectedP81.2160p.WEB-DL.H265.DV.CHS.mkv",
            }
            updated_p81 = core_probe._apply_probe_to_item(store, sus_p81, p81, self._cfg(), self._adapter())
            self.assertEqual(updated_p81["decision"], "KEEP_IN_PACKAGE")
            self.assertTrue(updated_p81["manual_eligible"])
            self.assertIn("疑似识别", updated_p81["reason"])

    def test_7_sweep_closes_manual_eligible_on_suspected_pure_dv_and_keeps_non_pure_dv(self) -> None:
        """存量清扫同样覆盖 suspected 的 KEEP 纯 P5 项（关闭 manual_eligible），且不误伤 suspected 非纯 DV 项，并幂等。"""
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
            p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
            items = [
                {
                    "object_id": "sus_keep_p5",
                    "work_key": "movie:280010",
                    "media_type": "movie",
                    "tmdb_id": "280010",
                    "title": "存量疑似纯P5",
                    "year": 2025,
                    "confidence": "suspected",
                    "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "unrecognized_or_excluded",
                    "manual_eligible": True,
                    "probe_info": p5,
                    "name": "SusKeepP5.2160p.WEB-DL.H265.DV.mkv",
                    "source_path": "/大包/【4K内置中字】存量疑似纯P5.HDR/SusKeepP5.2160p.WEB-DL.H265.DV.mkv",
                    "size": 4_000_000_000,
                },
                {
                    "object_id": "sus_keep_p81",
                    "work_key": "movie:280011",
                    "media_type": "movie",
                    "tmdb_id": "280011",
                    "title": "存量疑似P81",
                    "year": 2025,
                    "confidence": "suspected",
                    "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "unrecognized_or_excluded",
                    "manual_eligible": True,
                    "probe_info": p81,
                    "name": "SusKeepP81.2160p.WEB-DL.H265.DV.CHS.mkv",
                    "source_path": "/大包/普通目录/SusKeepP81.2160p.WEB-DL.H265.DV.CHS.mkv",
                    "size": 4_000_000_000,
                },
            ]
            job = core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            core_jobs.finish_job(
                store, job["job_id"], status="done", phase="done",
                progress={"total_files": 2},
                result={"items": items, "summary": {"total": 2, "keep_in_package": 2}},
                now=1_760_000_001_000,
            )

            sweep1 = core_probe.sweep_pure_dv_in_latest_screening(store, self._cfg(), self._adapter())
            self.assertTrue(sweep1["swept"])
            self.assertEqual(sweep1["demoted_count"], 1)
            self.assertEqual(sweep1["demoted_object_ids"], ["sus_keep_p5"])

            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            self.assertEqual(by_oid["sus_keep_p5"]["decision"], "KEEP_IN_PACKAGE")
            self.assertFalse(by_oid["sus_keep_p5"]["manual_eligible"])
            self.assertIn("纯杜比视界", by_oid["sus_keep_p5"]["reason"])
            self.assertEqual(by_oid["sus_keep_p81"]["decision"], "KEEP_IN_PACKAGE")
            self.assertTrue(by_oid["sus_keep_p81"]["manual_eligible"])

            # 二次清扫幂等：manual_eligible 已为 False，不再重复计入
            sweep2 = core_probe.sweep_pure_dv_in_latest_screening(store, self._cfg(), self._adapter())
            self.assertEqual(sweep2["demoted_count"], 0)


if __name__ == "__main__":
    unittest.main()
