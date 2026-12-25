from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
import unittest

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_executor = _PLUGIN.core_executor
core_jobs = _PLUGIN.core_jobs
core_ledger = _PLUGIN.core_ledger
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
                {
                    "side_data_type": "DOVI configuration record",
                    "dv_profile": 5,
                    "dv_bl_signal_compatibility_id": 0,
                }
            ],
        }
    ]
}

_FFPROBE_NORMAL_4K_HDR = {
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "color_transfer": "smpte2084",
        }
    ]
}


def _not_dolby_or_hdr_priority(name: str, **_kw):
    upper = name.upper()
    has_4k = "2160P" in upper or "4K" in upper
    has_dv = "DV" in upper or "DOVI" in upper or "DOLBY" in upper
    has_hdr = "HDR" in upper
    if has_4k and (not has_dv or has_hdr):
        return {"rule_group": "PT115", "priority_rank": 1, "pri_order": 100, "label": "P1 4K"}
    return None


class V0958LegacyDvCacheAndApiProbeGateTests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_legacy_dv_cache_invalidated_and_reprobed_in_actionable_and_audit(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            # v0.9.54 旧格式 DV 缓存（dolby_vision=True, hdr=True，无 dv_profile / pure_dv）
            legacy_dv = {
                "width": 3840,
                "height": 2160,
                "resolution": 2160,
                "resolution_label": "4K",
                "codec": "hevc",
                "codec_tag": "H265",
                "dolby_vision": True,
                "hdr": True,
                "has_chinese_sub": False,
                "subtitle_langs": [],
                "synthesized_tags": "2160p H265 DV HDR",
            }
            # 普通非 DV 缓存应继续 100% 复用不失效
            normal_non_dv = {
                "width": 3840,
                "height": 2160,
                "resolution": 2160,
                "resolution_label": "4K",
                "codec": "hevc",
                "codec_tag": "H265",
                "dolby_vision": False,
                "hdr": True,
                "has_chinese_sub": False,
                "subtitle_langs": [],
                "synthesized_tags": "2160p H265 HDR",
            }
            core_probe.save_cached_probe(store, sha1="sha_leg_dv", pickcode="pc_leg_dv", source_path="/大包/LegP5.mkv", probe=legacy_dv)
            core_probe.save_cached_probe(store, sha1="sha_ok_hdr", pickcode="pc_ok_hdr", source_path="/大包/OkHdr.mkv", probe=normal_non_dv)

            self.assertTrue(core_probe.is_legacy_dv_probe_cache(legacy_dv))
            self.assertFalse(core_probe.is_legacy_dv_probe_cache(normal_non_dv))
            # 默认 get_cached_probe 必须使旧版 DV 缓存失效（返回 None），但保留非 DV 缓存
            self.assertIsNone(core_probe.get_cached_probe(store, sha1="sha_leg_dv"))
            self.assertIsNotNone(core_probe.get_cached_probe(store, sha1="sha_ok_hdr"))

            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
            )

            # 1) actionable 校验：旧 DV 缓存不得放行纯 P5，必须触发重探并降回 KEEP_IN_PACKAGE
            job = core_jobs.create_job(store, "package_screen", now=now)
            core_jobs.finish_job(
                store,
                job["job_id"],
                status="done",
                phase="done",
                progress={"total_files": 2},
                result={
                    "items": [
                        {
                            "object_id": "leg1", "work_key": "movie:910", "media_type": "movie", "tmdb_id": "910",
                            "title": "旧缓存纯P5", "year": 2024, "decision": "ADD", "name": "LegP5.2024.2160p.DV.HDR.mkv",
                            "source_path": "/大包/LegP5.mkv", "pickcode": "pc_leg_dv", "sha1": "sha_leg_dv",
                            "size": 8_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                            "target": {"target_path": "/影视资源/电影/旧缓存纯P5 (2024)/旧缓存纯P5 (2024).mkv"},
                        },
                        {
                            "object_id": "ok1", "work_key": "movie:911", "media_type": "movie", "tmdb_id": "911",
                            "title": "旧缓存非DV", "year": 2024, "decision": "ADD", "name": "OkHdr.2024.2160p.HDR.mkv",
                            "source_path": "/大包/OkHdr.mkv", "pickcode": "pc_ok_hdr", "sha1": "sha_ok_hdr",
                            "size": 8_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                            "target": {"target_path": "/影视资源/电影/旧缓存非DV (2024)/旧缓存非DV (2024).mkv"},
                        },
                    ],
                    "summary": {"total": 2, "add": 2},
                },
                now=now + 1000,
            )
            reprobed: list[str] = []

            def fake_probe(info: dict) -> dict:
                reprobed.append(info["source_path"])
                return _FFPROBE_PURE_DV_P5

            res = core_probe.run_actionable_verify_probe(
                store, cfg, adapter, interval_seconds=0.0, probe_fn=fake_probe,
            )
            # 仅旧 DV 缓存触发重探；非 DV 缓存直接复用（0 次 115 请求）
            self.assertEqual(reprobed, ["/大包/LegP5.mkv"])
            self.assertEqual(res["demoted"], 1)
            self.assertEqual(res["verified"], 1)
            latest = core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            self.assertEqual(by_oid["leg1"]["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(by_oid["leg1"]["keep_reason_code"], "unrecognized_or_excluded")
            self.assertEqual(by_oid["ok1"]["decision"], "ADD")
            self.assertTrue(by_oid["ok1"]["probe_verified"])

            # 2) dv-audit 漏网检查：旧 DV 缓存同样必须失效重探并检出纯 P5
            core_probe.save_cached_probe(
                store, sha1="sha_lib_leg", pickcode="pc_lib_leg", source_path="/影视资源/电影/台账旧缓存P5.mkv", probe=legacy_dv,
            )
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                        pickcode, sha1, size, cloud_path, rule_group, priority_rank, priority_label,
                        pri_order, strm_path, strm_status, updated_at
                    ) VALUES (
                        'movie:912', 'movie', '912', '台账旧缓存P5', 2024, 'o912', 'p912',
                        'pc_lib_leg', 'sha_lib_leg', 1024, '/影视资源/电影/台账旧缓存P5.mkv',
                        'PT115', 1, 'P1', 100, '', 'present', ?
                    )
                    """,
                    (now,),
                )
            audit_reprobed: list[str] = []

            def fake_audit_probe(info: dict) -> dict:
                audit_reprobed.append(info["cloud_path"])
                return _FFPROBE_PURE_DV_P5

            audit_res = core_probe.audit_library_pure_dv(
                store, cfg, interval_seconds=0.0, probe_fn=fake_audit_probe,
            )
            self.assertEqual(audit_reprobed, ["/影视资源/电影/台账旧缓存P5.mkv"])
            self.assertEqual(audit_res["pure_dv_count"], 1)
            self.assertEqual(audit_res["pure_dv_items"][0]["dv_profile"], 5)

    def test_2_api_run_core_execute_evaluates_cached_probe_and_wires_pre_exec_probe(self) -> None:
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

            # 写入一条新版纯 P5 缓存、一条旧版 DV 缓存、一条正常 4K HDR 缓存
            core_probe.save_cached_probe(
                store, sha1="sha_p5", pickcode="pc_p5", source_path="/大包/CachedP5.mkv",
                probe=core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5),
            )
            core_probe.save_cached_probe(
                store, sha1="sha_leg", pickcode="pc_leg", source_path="/大包/LegacyDv.mkv",
                probe={"resolution": 2160, "dolby_vision": True, "hdr": True, "synthesized_tags": "2160p DV HDR"},
            )
            core_probe.save_cached_probe(
                store, sha1="sha_ok", pickcode="pc_ok", source_path="/大包/Good4K.mkv",
                probe=core_probe.parse_ffprobe_json(_FFPROBE_NORMAL_4K_HDR),
            )

            job = core_jobs.create_job(store, "package_screen", now=now)
            core_jobs.finish_job(
                store,
                job["job_id"],
                status="done",
                phase="done",
                progress={"total_files": 3},
                result={
                    "items": [
                        {
                            "object_id": "oid_p5", "work_key": "movie:920", "media_type": "movie", "tmdb_id": "920",
                            "title": "缓存纯P5", "year": 2024, "decision": "ADD", "name": "CachedP5.2024.2160p.HDR.mkv",
                            "source_path": "/大包/CachedP5.mkv", "pickcode": "pc_p5", "sha1": "sha_p5",
                            "size": 5_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                            "target": {"target_path": "/影视资源/电影/缓存纯P5 (2024)/缓存纯P5 (2024).mkv"},
                        },
                        {
                            "object_id": "oid_leg", "work_key": "movie:921", "media_type": "movie", "tmdb_id": "921",
                            "title": "旧版DV缓存", "year": 2024, "decision": "ADD", "name": "LegacyDv.2024.2160p.DV.HDR.mkv",
                            "source_path": "/大包/LegacyDv.mkv", "pickcode": "pc_leg", "sha1": "sha_leg",
                            "size": 5_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                            "target": {"target_path": "/影视资源/电影/旧版DV缓存 (2024)/旧版DV缓存 (2024).mkv"},
                        },
                        {
                            "object_id": "oid_ok", "work_key": "movie:922", "media_type": "movie", "tmdb_id": "922",
                            "title": "正常4K", "year": 2024, "decision": "ADD", "name": "Good4K.2024.2160p.HDR.mkv",
                            "source_path": "/大包/Good4K.mkv", "pickcode": "pc_ok", "sha1": "sha_ok",
                            "size": 5_000_000_000, "probe_verified": True, "probe_verify_status": "verified",
                            "target": {"target_path": "/影视资源/电影/正常4K (2024)/正常4K (2024).mkv"},
                        },
                    ],
                    "summary": {"total": 3, "add": 3},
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
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR)"}],
            )
            core_mp_adapter.MPNativeAdapter = lambda *a, **kw: fake_adapter  # type: ignore[assignment]
            self.addCleanup(setattr, core_mp_adapter, "MPNativeAdapter", orig_adapter_cls)

            # A) 命中新版纯 P5 缓存且 probe_verified=False：API 直调必须应用缓存评估并 409 拦截，绝不可因“有缓存”直接放行
            with self.assertRaises(Exception) as ctx_p5:
                plugin.run_core_execute({"object_ids": ["oid_p5"], "live": True, "dry_run": False})
            self.assertEqual(getattr(ctx_p5.exception, "status_code", None), 409)
            self.assertIn("探测门拦截", str(getattr(ctx_p5.exception, "detail", ctx_p5.exception)))

            # B) 命中旧版 DV 缓存且 probe_verified=False：旧缓存失效，API 直调必须 409 拦截要求重新校验
            with self.assertRaises(Exception) as ctx_leg:
                plugin.run_core_execute({"object_ids": ["oid_leg"], "live": True, "dry_run": False})
            self.assertEqual(getattr(ctx_leg.exception, "status_code", None), 409)
            self.assertIn("尚未完成媒体流探测校验", str(getattr(ctx_leg.exception, "detail", ctx_leg.exception)))

            # C) 校验通过项进入后台执行：确认 run_core_execute 真实向 execute_core_tasks 透传 pre_exec_probe=True
            captured_kwargs: list[dict] = []
            orig_exec = core_executor.execute_core_tasks

            def spy_exec(st, batch, cfg, adapter, *, dry_run=True, on_progress=None, cancel_event=None, **kw):
                captured_kwargs.append({"dry_run": dry_run, **kw})
                return {
                    "run_id": "run-spy",
                    "mode": "live",
                    "status": "completed",
                    "real_115_writes": 0,
                    "counts": {"total": len(batch), "done": len(batch), "failed": 0, "rolled_back": 0},
                    "steps": [{"step_order": 1, "object_id": batch[0]["object_id"], "status": "done", "error": ""}],
                }

            core_executor.execute_core_tasks = spy_exec  # type: ignore[assignment]
            self.addCleanup(setattr, core_executor, "execute_core_tasks", orig_exec)

            submitted = plugin.run_core_execute({"object_ids": ["oid_ok"], "live": True, "dry_run": False})
            jid = submitted["job_id"]
            for _ in range(100):
                cur = core_jobs.get_job(store, jid)
                if cur and cur["status"] != "running":
                    break
                sleep(0.05)
            self.assertEqual(len(captured_kwargs), 1)
            self.assertFalse(captured_kwargs[0]["dry_run"])
            self.assertTrue(captured_kwargs[0]["pre_exec_probe"])


if __name__ == "__main__":
    unittest.main()
