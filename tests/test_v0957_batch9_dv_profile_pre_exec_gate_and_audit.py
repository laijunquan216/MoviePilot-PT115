"""v0.9.57 第九批需求回归测试：
1. parse_ffprobe_json 精确区分纯 DV Profile 5 (compat=0, hdr=False) 与 DV+HDR Profile 8.1 (compat=1, hdr=True)，
   且文件名带 HDR 的 P5 必排除、文件名不带 HDR 的 P8.1 必放行；
2. 真实执行前强制探测门：实为纯 DV P5 / 假 4K 时拦截该项（status='blocked'）留在大包，不影响其他项继续执行，且命中 probe_cache 时不重复探测；
3. 已入库纯 DV P5 漏网检查 audit_library_pure_dv 纯只读报告，绝不自动删除或替换。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_executor = _PLUGIN.core_executor
core_ledger = _PLUGIN.core_ledger
core_mp_adapter = _PLUGIN.core_mp_adapter
core_probe = _PLUGIN.core_probe

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

_FFPROBE_PURE_DV_P5 = {
    "streams": [{
        "codec_type": "video",
        "width": 3840,
        "height": 2160,
        "codec_name": "hevc",
        "codec_tag_string": "dvhe",
        "color_transfer": "bt2020-10",
        "side_data_list": [{
            "side_data_type": "DOVI configuration record",
            "dv_profile": 5,
            "dv_bl_signal_compatibility_id": 0,
        }],
    }],
}

_FFPROBE_DV_HDR_P81 = {
    "streams": [{
        "codec_type": "video",
        "width": 3840,
        "height": 2160,
        "codec_name": "hevc",
        "codec_tag_string": "dvh1",
        "color_transfer": "smpte2084",
        "side_data_list": [{
            "side_data_type": "DOVI configuration record",
            "dv_profile": 8,
            "dv_bl_signal_compatibility_id": 1,
        }],
    }],
}

_FFPROBE_NORMAL_4K_HDR = {
    "streams": [{
        "codec_type": "video",
        "width": 3840,
        "height": 2160,
        "codec_name": "hevc",
        "color_transfer": "smpte2084",
        "side_data_list": [],
    }],
}


def _not_dolby_or_hdr_priority(file_name: str, **_kw):
    """模拟 MP 过滤规则组 (!DOLBY | HDR)：含 DV 且不含 HDR 时排除，否则放行 P1。"""
    import re as _re
    low = file_name.lower()
    has_dv = bool(_re.search(r"(?<![a-z0-9])(?:dv|dovi|dolby)(?![a-z0-9])", low))
    has_hdr = bool(_re.search(r"(?<![a-z0-9])(?:hdr10\+|hdr10|hdr|hlg)(?![a-z0-9])", low))
    if has_dv and not has_hdr:
        return None
    if "2160p" not in low and "4k" not in low:
        return None
    return {"rank": 1, "pri_order": 100, "label": "P1", "rule_group": "PT115"}


class _FakeScrapeAdapter(core_mp_adapter.MPNativeAdapter):
    def scrape_strm(self, strm_path: str, media_info: dict) -> dict:
        return {"scraped": True}


class V0957Batch9DvProfileTests(unittest.TestCase):
    def _new_store(self, root: Path) -> Store:
        store = Store(root / "pt115.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_parse_dv_profile_5_vs_81_and_rule_matching(self) -> None:
        p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
        self.assertTrue(p5["dolby_vision"])
        self.assertFalse(p5["hdr"])
        self.assertTrue(p5["pure_dv"])
        self.assertEqual(p5["dv_profile"], 5)
        self.assertEqual(p5["dv_bl_signal_compatibility_id"], 0)
        self.assertIn("DV", p5["synthesized_tags"])
        self.assertNotIn("HDR", p5["synthesized_tags"])

        p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
        self.assertTrue(p81["dolby_vision"])
        self.assertTrue(p81["hdr"])
        self.assertFalse(p81["pure_dv"])
        self.assertEqual(p81["dv_profile"], 8)
        self.assertEqual(p81["dv_bl_signal_compatibility_id"], 1)
        self.assertIn("DV", p81["synthesized_tags"])
        self.assertIn("HDR", p81["synthesized_tags"])

        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "!DOLBY | HDR"}],
            )
            # 文件名虚标 HDR 的纯 P5 -> 必须排除，绝不误放行
            item_fake_hdr_p5 = {
                "object_id": "o_p5",
                "work_key": "movie:501",
                "media_type": "movie",
                "tmdb_id": "501",
                "title": "假HDR纯DV",
                "year": 2024,
                "name": "TestMovie.2024.2160p.DV.HDR10.mkv",
                "source_path": "/大包/TestMovie.2024.2160p.DV.HDR10.mkv",
                "size": 10_000_000_000,
            }
            res_p5 = core_probe._apply_probe_to_item(store, item_fake_hdr_p5, p5, cfg, adapter)
            self.assertEqual(res_p5["decision"], "KEEP_IN_PACKAGE")
            self.assertIn("纯杜比视界", res_p5["reason"])

            # 文件名不带 HDR 的 P8.1 -> 必须放行 ADD，绝不误排除
            item_no_hdr_p81 = {
                "object_id": "o_p81",
                "work_key": "movie:502",
                "media_type": "movie",
                "tmdb_id": "502",
                "title": "真DV带HDR",
                "year": 2024,
                "name": "RealP81.2024.2160p.DV.mkv",
                "source_path": "/大包/RealP81.2024.2160p.DV.mkv",
                "size": 10_000_000_000,
            }
            res_p81 = core_probe._apply_probe_to_item(store, item_no_hdr_p81, p81, cfg, adapter)
            self.assertEqual(res_p81["decision"], "ADD")

    def test_2_pre_exec_probe_gate_blocks_pure_dv_and_reuses_cache_without_blocking_others(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            strm_root = root / "strm"
            strm_root.mkdir(parents=True)
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                local_strm_root=str(strm_root),
                strm_helper_origin="http://127.0.0.1:3001",
                priority_rule_group="PT115",
                real_115_write_enabled=True,
            )
            adapter = _FakeScrapeAdapter(
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "!DOLBY | HDR"}],
            )
            src_bad = "/大包/HiddenP5.2024.2160p.mkv"
            dst_bad = "/影视资源/电影/外语电影/隐藏P5 (2024)/隐藏P5 (2024).mkv"
            src_good = "/大包/Good4K.2024.2160p.HDR.mkv"
            dst_good = "/影视资源/电影/外语电影/正常4K (2024)/正常4K (2024).mkv"

            # 给 src_good 预置 probe_cache，验证执行前探测门直接复用缓存（0 次新探测）
            core_probe.save_cached_probe(
                store,
                sha1="sha_good",
                pickcode="pcGood1",
                source_path=src_good,
                probe=core_probe.parse_ffprobe_json(_FFPROBE_NORMAL_4K_HDR),
            )

            probe_calls: list[str] = []

            def fake_probe(task_info: dict) -> dict:
                probe_calls.append(task_info["source_path"])
                return _FFPROBE_PURE_DV_P5

            storage = core_executor.SandboxCloudStorage({
                src_bad: {"path": src_bad, "pickcode": "pcBad1"},
                src_good: {"path": src_good, "pickcode": "pcGood1"},
            })
            tasks = [
                {
                    "object_id": "obj_bad", "work_key": "movie:601", "media_type": "movie", "tmdb_id": "601",
                    "title": "隐藏P5", "year": 2024, "decision": "ADD", "name": "HiddenP5.2024.2160p.mkv",
                    "source_path": src_bad, "pickcode": "pcBad1", "sha1": "sha_bad", "size": 5_000_000_000,
                    "target": {"target_path": dst_bad},
                },
                {
                    "object_id": "obj_good", "work_key": "movie:602", "media_type": "movie", "tmdb_id": "602",
                    "title": "正常4K", "year": 2024, "decision": "ADD", "name": "Good4K.2024.2160p.HDR.mkv",
                    "source_path": src_good, "pickcode": "pcGood1", "sha1": "sha_good", "size": 5_000_000_000,
                    "target": {"target_path": dst_good},
                },
            ]
            out = core_executor.execute_core_tasks(
                store, tasks, cfg, adapter, storage=storage, dry_run=False,
                pre_exec_probe=True, pre_exec_probe_fn=fake_probe, now=1_760_000_000_000,
            )
            # 仅未命中缓存的 src_bad 触发了新探测，src_good 直接命中缓存
            self.assertEqual(probe_calls, [src_bad])
            self.assertEqual(out["counts"]["blocked"], 1)
            self.assertEqual(out["counts"]["done"], 1)
            # 纯 P5 项被拦截留在原大包未移动，正常项成功移动入库
            self.assertTrue(storage.exists(src_bad))
            self.assertFalse(storage.exists(dst_bad))
            self.assertTrue(storage.exists(dst_good))
            by_oid = {s["object_id"]: s for s in out["steps"]}
            self.assertEqual(by_oid["obj_bad"]["status"], "blocked")
            self.assertIn("执行前探测门拦截", by_oid["obj_bad"]["error"])
            self.assertEqual(by_oid["obj_good"]["status"], "done")

    def test_3_library_pure_dv_audit_reports_only_without_deletion(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                        pickcode, sha1, size, cloud_path, rule_group, priority_rank, priority_label,
                        pri_order, strm_path, strm_status, updated_at
                    ) VALUES
                        ('movie:701', 'movie', '701', '在库纯P5片', 2024, 'o701', 'p701',
                         'pc701', 'sha701', 1024, '/影视资源/电影/在库纯P5片.mkv', 'PT115', 1, 'P1', 100, '', 'present', ?),
                        ('movie:702', 'movie', '702', '在库P81片', 2024, 'o702', 'p702',
                         'pc702', 'sha702', 1024, '/影视资源/电影/在库P81片.mkv', 'PT115', 1, 'P1', 100, '', 'present', ?)
                    """,
                    (now, now),
                )
            cfg = core_config.CoreLoopConfig(u115_storage="115网盘", u115_library_roots=["/影视资源"])

            def fake_audit_probe(info: dict) -> dict:
                if "纯P5" in info["cloud_path"]:
                    return _FFPROBE_PURE_DV_P5
                return _FFPROBE_DV_HDR_P81

            res = core_probe.audit_library_pure_dv(
                store, cfg, interval_seconds=0.0, probe_fn=fake_audit_probe,
            )
            self.assertEqual(res["total"], 2)
            self.assertEqual(res["checked"], 2)
            self.assertEqual(res["pure_dv_count"], 1)
            self.assertEqual(res["real_115_writes"], 0)
            self.assertEqual(res["pure_dv_items"][0]["title"], "在库纯P5片")
            self.assertEqual(res["pure_dv_items"][0]["dv_profile"], 5)
            self.assertEqual(res["pure_dv_items"][0]["dv_bl_signal_compatibility_id"], 0)
            # 确认纯只读：账本两行原封不动
            with store.read() as db:
                cnt = db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0]
            self.assertEqual(cnt, 2)

            # 前端 UI 入口契约检查
            lib_vue = (SRC / "CoreLibraryTab.vue").read_text(encoding="utf-8")
            self.assertIn("检查纯杜比 P5 漏网", lib_vue)
            self.assertIn("/core/library/dv-audit", lib_vue)

    def test_4_screening_stage_actionable_probe_demotes_p5_and_blocks_unverified_live_exec(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
                real_115_write_enabled=True,
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "!DOLBY | HDR"}],
            )
            # 1) 筛选后产出 2 项待新增（默认 probe_verified=False 标待校验）
            items = [
                {
                    "object_id": "s_p5", "work_key": "movie:801", "media_type": "movie", "tmdb_id": "801",
                    "title": "隐身P5", "year": 2024, "decision": "ADD", "name": "HiddenP5.2024.2160p.mkv",
                    "source_path": "/大包/HiddenP5.2024.2160p.mkv", "pickcode": "pcS1", "sha1": "shaS1",
                    "size": 5_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                    "target": {"target_path": "/影视资源/电影/隐身P5 (2024)/隐身P5 (2024).mkv"},
                },
                {
                    "object_id": "s_ok", "work_key": "movie:802", "media_type": "movie", "tmdb_id": "802",
                    "title": "真4KHDR", "year": 2024, "decision": "ADD", "name": "True4K.2024.2160p.HDR.mkv",
                    "source_path": "/大包/True4K.2024.2160p.HDR.mkv", "pickcode": "pcS2", "sha1": "shaS2",
                    "size": 5_000_000_000, "probe_verified": False, "probe_verify_status": "pending",
                    "target": {"target_path": "/影视资源/电影/真4KHDR (2024)/真4KHDR (2024).mkv"},
                },
            ]
            job = _PLUGIN.core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            _PLUGIN.core_jobs.finish_job(
                store,
                job["job_id"],
                status="done",
                phase="done",
                progress={"total_files": 2},
                result={"items": items, "summary": {"total": 2, "add": 2}},
                now=1_760_000_001_000,
            )

            # 2) 未通过校验前，尝试真实执行必须被后端 409 拦截
            from contextlib import contextmanager

            plugin = _PLUGIN.PT115Orchestrator()
            plugin.get_data_path = lambda: root  # type: ignore[method-assign]
            plugin._store = store
            plugin._enabled = True

            @contextmanager
            def _reuse_store(*args, **kwargs):
                yield store

            plugin._writable_store = _reuse_store  # type: ignore[method-assign]
            core_config.save_core_config(store, {
                "u115_storage": "115网盘",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/大包"],
                "priority_rule_group": "PT115",
                "real_115_write_enabled": True,
            })
            with self.assertRaises(Exception) as ctx:
                plugin.run_core_execute({"object_ids": ["s_p5", "s_ok"], "live": True, "dry_run": False})
            self.assertEqual(getattr(ctx.exception, "status_code", None), 409)

            # 3) 跑筛选阶段后台探测校验 run_actionable_verify_probe：纯 P5 降回 KEEP_IN_PACKAGE，真 4K 标 probe_verified=True
            def fake_probe(info: dict) -> dict:
                return _FFPROBE_PURE_DV_P5 if "HiddenP5" in info["source_path"] else _FFPROBE_NORMAL_4K_HDR

            res = core_probe.run_actionable_verify_probe(
                store, cfg, adapter, interval_seconds=0.0, probe_fn=fake_probe,
            )
            self.assertEqual(res["probed"], 2)
            self.assertEqual(res["verified"], 1)
            self.assertEqual(res["demoted"], 1)

            latest = _PLUGIN.core_jobs.get_latest_done_job(store, kind="package_screen")
            by_oid = {r["object_id"]: r for r in latest["result"]["items"]}
            self.assertEqual(by_oid["s_p5"]["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(by_oid["s_p5"]["probe_verify_status"], "demoted")
            self.assertIn("纯杜比视界", by_oid["s_p5"]["reason"])
            self.assertEqual(by_oid["s_ok"]["decision"], "ADD")
            self.assertTrue(by_oid["s_ok"]["probe_verified"])
            self.assertEqual(by_oid["s_ok"]["probe_verify_status"], "verified")

            # 前端待校验徽章与真实执行门禁契约
            scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
            self.assertIn("待校验", scr_vue)
            self.assertIn("实测通过", scr_vue)
            self.assertIn("校验待入库项", scr_vue)
            self.assertIn("selectedUnverifiedCount", scr_vue)

    def test_5_compound_not_dolby_or_hdr_rule_allows_dv_hdr_and_excludes_pure_dv(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )

            # 1) detect_rule_group_exclusions 区分 (!DOLBY | HDR) 为 dolby_pure，而非全量 dolby
            adapter_compound = core_mp_adapter.MPNativeAdapter(
                priority_fn=_not_dolby_or_hdr_priority,
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & (!DOLBY | HDR) & !BLU"}],
                recognize_fn=lambda path, **kw: (
                    {"media_type": "movie", "tmdb_id": "901", "title": "杜比兼容片", "year": 2024}
                    if "DvHdr" in path
                    else (
                        {"media_type": "movie", "tmdb_id": "902", "title": "纯杜比片", "year": 2024}
                        if "PureDv" in path
                        else {"media_type": "movie", "tmdb_id": "903", "title": "低清杜比兼容片", "year": 2024}
                    )
                ),
            )
            excls = core_ledger.detect_rule_group_exclusions(adapter_compound, "PT115")
            self.assertIn("dolby_pure", excls)
            self.assertNotIn("dolby", excls)
            self.assertIn("blu", excls)

            # 反向写法 (HDR | !DOLBY) 同样识别为 dolby_pure
            adapter_rev = core_mp_adapter.MPNativeAdapter(
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "(HDR10 | !DOLBY)"}],
            )
            excls_rev = core_ledger.detect_rule_group_exclusions(adapter_rev, "PT115")
            self.assertEqual(excls_rev, {"dolby_pure"})

            # 裸 !DOLBY 仍识别为全量 dolby
            adapter_bare = core_mp_adapter.MPNativeAdapter(
                rule_groups_fn=lambda: [{"name": "PT115", "rule_string": "4K & !DOLBY"}],
            )
            self.assertEqual(core_ledger.detect_rule_group_exclusions(adapter_bare, "PT115"), {"dolby"})

            # 2) 筛选重算：DV+HDR 文件名项进入待处理(ADD)，纯 DV 文件名项留在规则排除，DV+HDR 仅因非4K未命中则不误标 !DOLBY 排除
            package_files = [
                {
                    "object_id": "c_dvhdr", "provider_id": "p1", "pickcode": "pc1", "sha1": "s1",
                    "name": "DvHdr.2024.2160p.DV.HDR.mkv", "cloud_path": "/大包/DvHdr.2024.2160p.DV.HDR.mkv",
                    "size": 10_000_000_000,
                },
                {
                    "object_id": "c_puredv", "provider_id": "p2", "pickcode": "pc2", "sha1": "s2",
                    "name": "PureDv.2024.2160p.DV.mkv", "cloud_path": "/大包/PureDv.2024.2160p.DV.mkv",
                    "size": 10_000_000_000,
                },
                {
                    "object_id": "c_dvhdr_1080", "provider_id": "p3", "pickcode": "pc3", "sha1": "s3",
                    "name": "LowRes.2024.1080p.DV.HDR.mkv", "cloud_path": "/大包/LowRes.2024.1080p.DV.HDR.mkv",
                    "size": 4_000_000_000,
                },
            ]
            out = core_ledger.screen_package_files(
                store, package_files, cfg, adapter_compound,
            )
            by_oid = {r["object_id"]: r for r in out["items"]}
            self.assertEqual(by_oid["c_dvhdr"]["decision"], "ADD")
            self.assertEqual(by_oid["c_puredv"]["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(by_oid["c_puredv"]["keep_reason_code"], "unrecognized_or_excluded")
            self.assertFalse(by_oid["c_puredv"]["manual_eligible"])
            self.assertIn("纯杜比视界", by_oid["c_puredv"]["reason"])
            # 1080p DV+HDR 未命中是因为非 4K，绝不能误归类为 !DOLBY 排除
            self.assertEqual(by_oid["c_dvhdr_1080"]["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(by_oid["c_dvhdr_1080"]["keep_reason_code"], "missing_unmatched")
            self.assertTrue(by_oid["c_dvhdr_1080"]["manual_eligible"])

            # 3) 探测重算：(!DOLBY | HDR) 下纯 P5 归规则排除，P8.1 DV+HDR 正常放行 ADD
            p5 = core_probe.parse_ffprobe_json(_FFPROBE_PURE_DV_P5)
            p81 = core_probe.parse_ffprobe_json(_FFPROBE_DV_HDR_P81)
            res_p5 = core_probe._apply_probe_to_item(store, by_oid["c_puredv"], p5, cfg, adapter_compound)
            self.assertEqual(res_p5["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(res_p5["keep_reason_code"], "unrecognized_or_excluded")
            res_p81 = core_probe._apply_probe_to_item(store, by_oid["c_puredv"], p81, cfg, adapter_compound)
            self.assertEqual(res_p81["decision"], "ADD")


if __name__ == "__main__":
    unittest.main()
