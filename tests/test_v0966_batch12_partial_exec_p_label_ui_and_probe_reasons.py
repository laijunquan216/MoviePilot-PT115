"""v0.9.66 第十二批 7 项需求回归测试：
1. 执行门混合批次不整批 409：不符规则项自动剔除并降回大包（标注原因），其余合格项继续执行；仅 0 项可执行时才 409；
2. 规则档位标签全站统一为「规则P8」格式（不与杜比 Profile 8 混淆）；
3. 探索选片排版与 4. 删除快捷榜单导入三个按钮、保留手动添加 TMDB ID；
5. 执行记录回滚按钮收进展开明细并带二次确认弹窗；
6. 留在原大包子类筛选栏仅在留在原大包视图显示；
7. 留在大包细化人话未命中原因（无中文字幕/分辨率不足/编码不符等）、标记已探测，且一键安全探测跳过已探测项不重复探测。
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
core_executor = _PLUGIN.core_executor
core_jobs = _PLUGIN.core_jobs
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

_FFPROBE_PURE_DV_P5 = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "side_data_list": [
                {
                    "side_data_type": "DOVI configuration record",
                    "dv_profile": 5,
                    "dv_bl_signal_compatibility_id": 0,
                }
            ],
        }
    ]
}

_FFPROBE_4K_HDR_CHS = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "color_transfer": "smpte2084",
        },
        {
            "codec_type": "subtitle",
            "tags": {"language": "chi"},
        },
    ]
}

_FFPROBE_1080P_H264_NO_SUB = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
        }
    ]
}


def _strict_4k_chs_not_pure_dv(name: str, **_kw):
    upper = name.upper()
    has_4k = "2160P" in upper or "4K" in upper
    has_dv = "DV" in upper or "DOVI" in upper or "DOLBY" in upper
    has_hdr = "HDR" in upper
    has_chs = "CHS" in upper or "中字" in name
    if has_4k and has_chs and (not has_dv or has_hdr):
        return {"rule_group": "PT115", "priority_rank": 8, "pri_order": 93, "label": "P8"}
    return None


class V0966Batch12Tests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_mixed_batch_demotes_blocked_items_and_executes_remaining(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            now = 1_760_000_000_000
            core_config.save_core_config(store, {
                "u115_storage": "115网盘",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/大包"],
                "priority_rule_group": "PT115",
                "real_115_write_enabled": True,
            })
            core_probe.save_cached_probe(
                store, sha1="sha_bad", pickcode="pcbad123456789", source_path="/大包/BadP5.mkv",
                probe=core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5),
            )
            core_probe.save_cached_probe(
                store, sha1="sha_good", pickcode="pcgood12345678", source_path="/大包/Good4K.mkv",
                probe=core_probe.parse_ffprobe_json(_FFPROBE_4K_HDR_CHS),
            )
            scr_job = core_jobs.create_job(store, "package_screen", now=now)
            core_jobs.finish_job(
                store,
                scr_job["job_id"],
                status="done",
                phase="done",
                progress={"total_files": 2},
                result={
                    "items": [
                        {
                            "object_id": "oid_bad", "work_key": "movie:951", "media_type": "movie", "tmdb_id": "951",
                            "title": "纯P5被拦片", "year": 2024, "decision": "ADD", "name": "BadP5.2024.2160p.CHS.HDR.mkv",
                            "source_path": "/大包/BadP5.mkv", "pickcode": "pcbad123456789", "sha1": "sha_bad",
                            "size": 5_000_000_000, "probe_verified": False,
                            "target": {"target_path": "/影视资源/电影/外语电影/纯P5被拦片 (2024)/纯P5被拦片 (2024).mkv"},
                        },
                        {
                            "object_id": "oid_good", "work_key": "movie:952", "media_type": "movie", "tmdb_id": "952",
                            "title": "合格片", "year": 2024, "decision": "ADD", "name": "Good4K.2024.2160p.CHS.HDR.mkv",
                            "source_path": "/大包/Good4K.mkv", "pickcode": "pcgood12345678", "sha1": "sha_good",
                            "size": 5_000_000_000, "probe_verified": True,
                            "target": {"target_path": "/影视资源/电影/外语电影/合格片 (2024)/合格片 (2024).mkv"},
                        },
                    ],
                    "summary": {"total": 2, "add": 2},
                },
                now=now + 1000,
            )

            plugin = _PLUGIN.PT115Orchestrator()
            plugin.get_data_path = lambda: root  # type: ignore[method-assign]
            plugin._store = store
            plugin._enabled = True

            @contextmanager
            def _reuse_store(*args, **kwargs):
                yield store

            plugin._writable_store = _reuse_store  # type: ignore[method-assign]
            plugin._core_jobs = core_jobs.CoreJobManager(
                write_store_factory=_reuse_store,
                read_store_factory=lambda: store,
            )

            orig_adapter_cls = core_mp_adapter.MPNativeAdapter
            fake_adapter = orig_adapter_cls(
                priority_fn=_strict_4k_chs_not_pure_dv,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
            )
            core_mp_adapter.MPNativeAdapter = lambda *a, **kw: fake_adapter  # type: ignore[assignment]
            self.addCleanup(setattr, core_mp_adapter, "MPNativeAdapter", orig_adapter_cls)

            executed_oids: list[str] = []
            orig_exec = core_executor.execute_core_tasks

            def spy_exec(st, batch, cfg, adapter, *, dry_run=True, on_progress=None, cancel_event=None, **kw):
                executed_oids.extend(t["object_id"] for t in batch)
                return {
                    "run_id": "run-mixed",
                    "mode": "live",
                    "status": "completed",
                    "real_115_writes": 1,
                    "counts": {"total": len(batch), "done": len(batch), "failed": 0, "rolled_back": 0},
                    "steps": [{"step_order": 1, "object_id": batch[0]["object_id"], "status": "done", "error": ""}],
                }

            core_executor.execute_core_tasks = spy_exec  # type: ignore[assignment]
            self.addCleanup(setattr, core_executor, "execute_core_tasks", orig_exec)

            # 混合提交 2 项（1 项被探测门拦 + 1 项合格）：绝不整批 409，自动降回被拦项并执行其余 1 项
            submitted = plugin.run_core_execute({"object_ids": ["oid_bad", "oid_good"], "live": True, "dry_run": False})
            jid = submitted["job_id"]
            for _ in range(100):
                cur = core_jobs.get_job(store, jid)
                if cur and cur["status"] != "running":
                    break
                sleep(0.05)

            self.assertEqual(executed_oids, ["oid_good"])
            latest_scr = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest_scr["result"]["items"]}
            self.assertEqual(by_oid["oid_bad"]["decision"], "KEEP_IN_PACKAGE")
            self.assertIn("纯杜比视界", by_oid["oid_bad"]["reason"])

    def test_2_probe_unmatched_reasons_and_batch_probe_skips_already_probed(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=_strict_4k_chs_not_pure_dv,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
            )
            items = [
                {
                    "object_id": "u_unprobed", "work_key": "movie:961", "media_type": "movie", "tmdb_id": "961",
                    "title": "未探测片", "year": 2024, "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "missing_unmatched", "name": "OldMovie.2024.mkv",
                    "source_path": "/大包/OldMovie.2024.mkv", "pickcode": "pcu12345678901", "sha1": "shau1",
                    "size": 3_000_000_000,
                },
                {
                    "object_id": "u_probed", "work_key": "movie:962", "media_type": "movie", "tmdb_id": "962",
                    "title": "已探测片", "year": 2024, "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "missing_unmatched", "name": "AlreadyProbed.2024.mkv",
                    "source_path": "/大包/AlreadyProbed.2024.mkv", "pickcode": "pcu22345678902", "sha1": "shau2",
                    "size": 3_000_000_000, "probed": True, "probe_info": {"resolution": 1080},
                },
            ]
            job = core_jobs.create_job(store, "package_screen", now=now)
            core_jobs.finish_job(
                store, job["job_id"], status="done", phase="done",
                progress={"total_files": 2},
                result={"items": items, "summary": {"total": 2, "keep_in_package": 2}},
                now=now + 1000,
            )
            probed_urls: list[str] = []

            def fake_ffprobe(url: str, hdrs: dict):
                probed_urls.append(url)
                return _FFPROBE_1080P_H264_NO_SUB

            res = core_probe.run_safe_batch_probe(
                store, cfg, adapter,
                interval_seconds=0.0,
                stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                ffprobe_fn=fake_ffprobe,
            )
            # 仅探测未探测项，跳过已探测项
            self.assertEqual(res["total_candidates"], 1)
            self.assertEqual(len(probed_urls), 1)
            self.assertIn("pcu12345678901", probed_urls[0])

            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            it = by_oid["u_unprobed"]
            self.assertTrue(it["probed"])
            self.assertIn("无中文字幕", it["unmatched_reasons"])
            self.assertIn("分辨率不足(1080p)", it["unmatched_reasons"])
            self.assertIn("编码不符(x264)", it["unmatched_reasons"])
            self.assertIn("未命中原因：", it["reason"])

    def test_3_frontend_contracts_p_label_discover_rollback_and_keep_subfilters(self) -> None:
        core_loop_js = (SRC / "coreLoop.js").read_text(encoding="utf-8")
        self.assertIn("formatRulePriorityLabel", core_loop_js)
        self.assertIn("规则${raw.toUpperCase()}", core_loop_js)

        lib_vue = (SRC / "CoreLibraryTab.vue").read_text(encoding="utf-8")
        self.assertIn("formatRulePriorityLabel(row.priority_label)", lib_vue)
        self.assertIn("formatRulePriorityLabel(ep.priority_label)", lib_vue)

        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("formatRulePriorityLabel(entry.item.priority_label)", scr_vue)
        self.assertIn("已探测", scr_vue)
        self.assertIn("unmatched_reasons", scr_vue)

        exec_vue = (SRC / "CoreExecutionsTab.vue").read_text(encoding="utf-8")
        self.assertIn("确认逆序回滚本批次？", exec_vue)
        self.assertIn("confirmRollbackRun", exec_vue)

        sched_vue = (SRC / "PtScheduleTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("快捷榜单增量导入（自动跳过", sched_vue)
        self.assertIn("手动添加追片（TMDB ID", sched_vue)
        self.assertIn("pt115-discover-filter-row", sched_vue)
        self.assertIn("pt115-discover-exclude-row", sched_vue)


if __name__ == "__main__":
    unittest.main()
