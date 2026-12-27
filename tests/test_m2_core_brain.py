from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core_loop_fixture import (
    VPS_EQUIVALENT_CORE_CONFIG,
    VPS_EQUIVALENT_RULE_GROUPS,
    evaluate_fixture_rule_group,
)
from support import load_plugin

plugin, _ = load_plugin()
core_config = plugin.core_config
core_mp_adapter = plugin.core_mp_adapter
core_ledger = plugin.core_ledger


def fake_recognize(path: str) -> dict | None:
    name = Path(path).name
    if "Alpha" in name:
        return {"media_type": "movie", "tmdb_id": "1001", "title": "Alpha", "year": 2024, "category": "电影/外语电影"}
    if "Beta" in name:
        return {"media_type": "movie", "tmdb_id": "1002", "title": "Beta", "year": 2023, "category": "电影/华语电影"}
    if "Gamma" in name:
        return {"media_type": "tv", "tmdb_id": "2001", "title": "Gamma", "year": 2025, "season": 1, "episode": 2, "category": "电视剧/国产剧"}
    if "Excluded" in name:
        return {"media_type": "movie", "tmdb_id": "1009", "title": "Excluded", "year": 2024, "category": "电影/外语电影"}
    return None


class M2CoreBrainTests(unittest.TestCase):
    def test_generic_config_validation_overlap_guard_and_restart_persistence(self):
        with self.assertRaises(ValueError):
            core_config.CoreLoopConfig.load({
                "u115_library_roots": ["/媒体库/电影"],
                "u115_package_roots": ["/媒体库/电影/大包"],
            })
        with self.assertRaises(ValueError):
            core_config.CoreLoopConfig.load({
                "u115_library_roots": ["/媒体库/电影"],
                "u115_staging_root": "/媒体库/电影/暂存",
            })

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                saved = core_config.save_core_config(store, VPS_EQUIVALENT_CORE_CONFIG, now=100)
                self.assertEqual(saved.priority_rule_group, "通用影视洗版规则组")
                self.assertFalse(saved.real_115_write_enabled)
            finally:
                store.stop()

            store2 = plugin.Store(db_path)
            store2.start()
            try:
                reloaded = core_config.load_core_config(store2)
                self.assertEqual(reloaded.to_dict(), saved.to_dict())
            finally:
                store2.stop()

    def test_library_ledger_and_three_state_package_screening(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            # Alpha 在本地已有 .strm，Beta 本地缺失 .strm
            alpha_strm = strm_root / "Alpha (2024)" / "Alpha.2024.1080p.WEB-DL.CHS.H265.strm"
            alpha_strm.parent.mkdir(parents=True)
            alpha_strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pklibalpha0000001\n")

            cfg_raw = dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root))
            cfg = core_config.CoreLoopConfig.load(cfg_raw)

            adapter = core_mp_adapter.MPNativeAdapter(
                rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                recognize_fn=fake_recognize,
                priority_fn=lambda name, rule_group, size=0, mediainfo=None: evaluate_fixture_rule_group(name, rule_group),
            )

            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                library_files = [
                    {
                        "id": "lib-1", "provider_id": "plib1", "kind": "file",
                        "path": "/测试媒体库/电影/Alpha (2024)/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv",
                        "size": 5000, "sha1": "a" * 40, "pickcode": "pklibalpha0000001",
                    },
                    {
                        "id": "lib-2", "provider_id": "plib2", "kind": "file",
                        "path": "/测试媒体库/电影/Beta (2023)/Beta.2023.2160p.REMUX.CHS.HEVC.mkv",
                        "size": 9000, "sha1": "b" * 40, "pickcode": "pklibbeta00000002",
                    },
                ]
                sync_res = core_ledger.sync_library_ledger(store, library_files, cfg, adapter, now=100)
                self.assertEqual(sync_res["indexed"], 2)
                self.assertEqual(sync_res["real_115_writes"], 0)

                ledger = core_ledger.list_library_ledger(store)
                by_key = {row["work_key"]: row for row in ledger["items"]}
                self.assertEqual(by_key["movie:1001"]["priority_label"], "P7")
                self.assertEqual(by_key["movie:1001"]["strm_status"], "present")
                self.assertEqual(by_key["movie:1002"]["priority_label"], "P1")
                self.assertEqual(by_key["movie:1002"]["strm_status"], "missing")

                package_files = [
                    # 1. UPGRADE：Alpha 新版 P1 (2160p REMUX CHS) 优于库内 P7 (1080p WEB-DL CHS)
                    {
                        "id": "pkg-1", "provider_id": "ppkg1", "kind": "file",
                        "path": "/测试待处理/大包01/Alpha.2024.2160p.REMUX.CHS.HEVC.mkv",
                        "size": 15000, "sha1": "1" * 40, "pickcode": "pkpkgalpha0000001",
                    },
                    # 2. ADD：Gamma S01E02 库里没有，命中 P3 (2160p WEB-DL CHS HEVC)
                    {
                        "id": "pkg-2", "provider_id": "ppkg2", "kind": "file",
                        "path": "/测试待处理/大包01/Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv",
                        "size": 4000, "sha1": "2" * 40, "pickcode": "pkpkggamma0000002",
                    },
                    # 3. KEEP_IN_PACKAGE：Beta 新版 P7 不优于库内 P1
                    {
                        "id": "pkg-3", "provider_id": "ppkg3", "kind": "file",
                        "path": "/测试待处理/大包01/Beta.2023.1080p.WEB-DL.CHS.H265.mkv",
                        "size": 3000, "sha1": "3" * 40, "pickcode": "pkpkgbeta00000003",
                    },
                    # 4. KEEP_IN_PACKAGE：与库内 Alpha SHA1+大小完全重复
                    {
                        "id": "pkg-4", "provider_id": "ppkg4", "kind": "file",
                        "path": "/测试待处理/大包01/Alpha.dup.mkv",
                        "size": 5000, "sha1": "a" * 40, "pickcode": "pkpkgdup000000004",
                    },
                    # 5. KEEP_IN_PACKAGE：命中排除规则（杜比视界 DV）
                    {
                        "id": "pkg-5", "provider_id": "ppkg5", "kind": "file",
                        "path": "/测试待处理/大包01/Excluded.2024.2160p.REMUX.DV.CHS.mkv",
                        "size": 12000, "sha1": "5" * 40, "pickcode": "pkpkgexcl00000005",
                    },
                    # 6. KEEP_IN_PACKAGE：未识别文件
                    {
                        "id": "pkg-6", "provider_id": "ppkg6", "kind": "file",
                        "path": "/测试待处理/大包01/UnknownSample.mkv",
                        "size": 500, "sha1": "6" * 40, "pickcode": "pkpkgunk000000006",
                    },
                ]
                screened = core_ledger.screen_package_files(store, package_files, cfg, adapter)
                self.assertEqual(screened["real_115_writes"], 0)
                self.assertEqual(screened["summary"], {
                    "total": 6, "add": 1, "upgrade": 1, "executed": 0, "keep_in_package": 4,
                    "keep_missing_no_rule": 0, "keep_intra_dup": 0,
                    "keep_unrecognized_or_iso": 2, "keep_not_better": 2,
                    "pending_verify": 2,
                    "total_works": 4, "pending_works": 2, "add_works": 1, "upgrade_works": 1,
                    "executed_works": 0, "keep_works": 2, "unrecognized_files": 2,
                })

                by_id = {row["object_id"]: row for row in screened["items"]}
                self.assertEqual(by_id["pkg-1"]["decision"], "UPGRADE")
                self.assertEqual(by_id["pkg-1"]["upgrade_compare"]["old_label"], "P7")
                self.assertEqual(by_id["pkg-1"]["upgrade_compare"]["new_label"], "P1")
                self.assertIn("/测试暂存/洗版旧文件/", by_id["pkg-1"]["staging_path"])

                self.assertEqual(by_id["pkg-2"]["decision"], "ADD")
                self.assertEqual(by_id["pkg-2"]["priority"]["label"], "P3")
                self.assertIn("Season 1", by_id["pkg-2"]["target"]["target_path"])

                for keep_id in ("pkg-3", "pkg-4", "pkg-5", "pkg-6"):
                    self.assertEqual(by_id[keep_id]["decision"], "KEEP_IN_PACKAGE")
                    self.assertIsNone(by_id[keep_id]["target"])
            finally:
                store.stop()

    def test_p115_helper_import_sanitizes_secrets_and_local_dir_browse(self):
        res = core_config.extract_p115_helper_config({
            "cookies": "UID=secret_should_never_leak",
            "token": "secret_token",
            "moviepilot_address": "http://192.168.1.5:3000/",
            "strm_url_format": "pickname",
            "full_sync_strm_paths": "/vol1/strm/movies#/媒体库/电影\n/vol1/strm/tv#/媒体库/电视剧#0",
            "monitor_life_paths": "/vol1/strm/movies#/媒体库/电影",
        })
        self.assertTrue(res["found"])
        imported = res["imported"]
        self.assertEqual(imported["u115_library_roots"], ["/媒体库/电影", "/媒体库/电视剧"])
        self.assertEqual(imported["local_strm_root"], "/vol1/strm")
        self.assertEqual(imported["strm_helper_origin"], "http://192.168.1.5:3000")
        self.assertEqual(imported["strm_url_format"], "pickname")
        self.assertNotIn("cookies", str(res))
        self.assertNotIn("secret_should_never_leak", str(res))
        self.assertNotIn("secret_token", str(res))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "movies").mkdir()
            (root / "tv").mkdir()
            (root / "ignore.txt").write_text("x", encoding="utf-8")
            listing = core_config.browse_local_directories(str(root))
            self.assertEqual(listing["directory"]["path"], str(root))
            self.assertEqual([item["name"] for item in listing["items"]], ["movies", "tv"])
            with self.assertRaises(FileNotFoundError):
                core_config.browse_local_directories(str(root / "nonexistent"))

            root_listing = core_config.browse_local_directories("/", pinned_dirs=[str(root / "movies")])
            self.assertEqual(root_listing["directory"], {"path": "/", "parent": "/"})
            names = [item["name"] for item in root_listing["items"]]
            self.assertTrue(root_listing["items"][0].get("pinned"))
            self.assertEqual(root_listing["items"][0]["path"], str(root / "movies"))
            for excluded in ("proc", "sys", "dev"):
                self.assertNotIn(excluded, names)

    def test_write_core_config_without_collector_defaults_staging_and_returns_422(self):
        with TemporaryDirectory() as directory:
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = Path(directory)
            # 未启用旧观察采集器、数据库尚未创建时，POST /core/config 仍应安全落盘而不报 500
            res = instance.write_core_config({
                "u115_storage": "storage-20a6e693-f657-4fdd-a104-fff363206076",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/待整理大包"],
                "local_strm_root": "/网盘/STRM",
                "u115_staging_root": "",
                "priority_rule_group": "通用影视洗版规则组",
                "strm_helper_origin": "http://127.0.0.1:3000",
                "strm_url_format": "pickcode",
                "real_115_write_enabled": False,
            })
            self.assertEqual(res["config"]["u115_staging_root"], "/PT115洗版暂存")
            self.assertEqual(res["config"]["u115_library_roots"], ["/影视资源"])
            self.assertEqual(res["real_115_writes"], 0)
            # 重新读取确认持久化
            reloaded = instance.read_core_config()
            self.assertEqual(reloaded["config"]["u115_staging_root"], "/PT115洗版暂存")
            self.assertEqual(reloaded["config"]["priority_rule_group"], "通用影视洗版规则组")

            # 非法字段类型/相对路径/重叠路径必须返回明确中文 422
            for bad_body in (
                {"local_strm_root": "relative/path"},
                {"u115_library_roots": ["/影视资源"], "u115_package_roots": ["/影视资源/子目录"]},
                {"strm_helper_origin": "ftp://invalid-host"},
                {"real_115_write_enabled": "yes"},
                {"u115_storage": 12345},
            ):
                with self.subTest(bad_body=bad_body):
                    with self.assertRaises(plugin.HTTPException) as ctx:
                        instance.write_core_config(bad_body)
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertTrue(str(ctx.exception))

    def test_p115_helper_v3_plugin_instance_case_insensitive_and_cloud_browse_uuid(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        fake_row = SimpleNamespace(
            instance_id="p115strmhelper",
            source_plugin_id="P115StrmHelper",
            is_enabled=True,
            config_data={
                "cookies": "UID=secret_v3",
                "monitor_life_paths": "/网盘/STRM#/影视资源",
                "moviepilot_address": "http://192.168.1.9:3000",
                "strm_url_format": "pickcode",
            },
        )
        fake_oper = SimpleNamespace(list_all=lambda: [fake_row], get_config_data=lambda _id: None)
        with patch.dict(sys.modules, {
            "app.db.oper.plugininstance": SimpleNamespace(PluginInstanceOper=lambda: fake_oper),
        }):
            found = core_config.read_p115_helper_config()
        self.assertTrue(found["found"])
        self.assertEqual(found["imported"]["u115_library_roots"], ["/影视资源"])
        self.assertEqual(found["imported"]["local_strm_root"], "/网盘/STRM")
        self.assertNotIn("priority_rule_group", found["imported"])
        self.assertNotIn("secret_v3", str(found))

        # 验证 storage-... UUID + 根路径 / 且 U115Pan 返回 storage="u115" 时不触发 422
        uuid_storage = "storage-20a6e693-f657-4fdd-a104-fff363206076"
        chain = Mock()
        chain.list_files.return_value = [
            SimpleNamespace(type="dir", storage="u115", path="/影视资源/", fileid="101",
                            parent_fileid="0", size=None, modify_time=None, pickcode=None),
        ]
        with (
            patch.dict(sys.modules, {
                "app.chain.storage": SimpleNamespace(StorageChain=lambda: chain),
                "app.schemas.file": SimpleNamespace(FileItem=SimpleNamespace),
            }),
            patch.dict(plugin.browse.__globals__, configured_storages=lambda: [{"id": uuid_storage, "name": "PT115-Test"}]),
        ):
            res = plugin.browse(uuid_storage, "/", 0)
            self.assertEqual(res["directory"], {"id": "0", "path": "/"})
            self.assertEqual(res["items"], [{"id": "101", "path": "/影视资源"}])

    def test_live_recursive_115_scan_for_library_and_package_on_empty_db(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        tree = {
            "/影视资源": [
                SimpleNamespace(type="dir", path="/影视资源/电影/", name="电影", fileid="10"),
            ],
            "/影视资源/电影": [
                SimpleNamespace(
                    type="file", path="/影视资源/电影/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv",
                    name="Alpha.2024.1080p.WEB-DL.CHS.H265.mkv", fileid="11", size=5000,
                    sha1="a" * 40, pickcode="pkalpha001",
                ),
                SimpleNamespace(type="file", path="/影视资源/电影/poster.jpg", name="poster.jpg", fileid="12", size=100),
            ],
            "/测试大包": [
                SimpleNamespace(type="dir", path="/测试大包/子目录/", name="子目录", fileid="20"),
            ],
            "/测试大包/子目录": [
                SimpleNamespace(
                    type="file", path="/测试大包/子目录/Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv",
                    name="Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv", fileid="21", size=4000,
                    sha1="2" * 40, pickcode="pkgamma002",
                ),
            ],
        }
        sleeps = []

        def fake_get_item(sid, p):
            key = str(p).rstrip("/") or "/"
            if key in tree:
                return SimpleNamespace(type="dir", path=key, name=Path(key).name, fileid=f"id-{key}")
            return None

        def fake_list_files(item):
            key = str(item.path).rstrip("/") or "/"
            return list(tree.get(key, []))

        videos, stats = core_ledger.scan_115_roots_live(
            "storage-test",
            ["/测试大包"],
            throttle_seconds=0.1,
            get_item_fn=fake_get_item,
            list_files_fn=fake_list_files,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(len(videos), 1)
        self.assertEqual(stats["scanned_dirs"], 2)
        self.assertEqual(stats["video_files"], 1)
        self.assertEqual(stats["reason"], "")
        self.assertGreaterEqual(len(sleeps), 2)

        # 不存在的目录应给出明确原因
        empty_videos, missing_stats = core_ledger.scan_115_roots_live(
            "storage-test",
            ["/不存在目录"],
            throttle_seconds=0.0,
            get_item_fn=fake_get_item,
            list_files_fn=fake_list_files,
        )
        self.assertEqual(empty_videos, [])
        self.assertIn("/不存在目录", missing_stats["reason"])

        # 全新空库：配置 -> 后台异步扫描资源库入账本 -> 后台异步扫描大包筛选 -> 持久化恢复与失败记录
        import time as _time
        with TemporaryDirectory() as directory:
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = Path(directory)
            try:
                instance.write_core_config({
                    "u115_storage": "storage-test",
                    "u115_library_roots": ["/影视资源"],
                    "u115_package_roots": ["/测试大包"],
                    "local_strm_root": "/网盘/STRM",
                    "priority_rule_group": "通用影视洗版规则组",
                })
                fake_adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(name, rule_group),
                )

                def _fake_scan(st, roots, **kw):
                    on_prog = kw.get("on_progress")
                    if on_prog:
                        on_prog({"scanned_dirs": 2, "scanned_files": 1, "video_files": 1, "current_path": roots[0]})
                    if tuple(roots) == ("/影视资源",):
                        files = [{
                            "id": "11", "provider_id": "11", "kind": "file",
                            "path": "/影视资源/电影/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv",
                            "name": "Alpha.2024.1080p.WEB-DL.CHS.H265.mkv",
                            "size": 5000, "sha1": "a" * 40, "pickcode": "pkalpha001",
                        }]
                    else:
                        files = [{
                            "id": "21", "provider_id": "21", "kind": "file",
                            "path": "/测试大包/子目录/Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv",
                            "name": "Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv",
                            "size": 4000, "sha1": "2" * 40, "pickcode": "pkgamma002",
                        }]
                    return files, {"scanned_dirs": 2, "scanned_files": 1, "video_files": 1, "reason": "", "real_115_writes": 0}

                def _wait_done(job_id):
                    deadline = _time.monotonic() + 5.0
                    while _time.monotonic() < deadline:
                        j = instance.read_core_job(job_id)
                        if j["status"] != "running":
                            return j
                        _time.sleep(0.02)
                    raise AssertionError(f"job {job_id} timed out")

                with (
                    patch.object(core_ledger, "scan_115_roots_live", side_effect=_fake_scan),
                    patch.object(core_mp_adapter, "MPNativeAdapter", return_value=fake_adapter),
                ):
                    t0 = _time.monotonic()
                    lib_job = instance.scan_core_library({})
                    self.assertLess(_time.monotonic() - t0, 1.0)
                    self.assertIn("job_id", lib_job)
                    done_lib = _wait_done(lib_job["job_id"])
                    self.assertEqual(done_lib["status"], "done")
                    self.assertEqual(done_lib["result"]["indexed"], 1)
                    self.assertEqual(done_lib["progress"]["scanned_dirs"], 2)
                    self.assertEqual(done_lib["progress"]["recognized"], 1)
                    self.assertEqual(instance.read_core_library()["total"], 1)
                    latest_lib = instance.read_latest_core_job("library_scan")["job"]
                    self.assertEqual(latest_lib["job_id"], lib_job["job_id"])

                    t1 = _time.monotonic()
                    scr_job = instance.run_core_screen({})
                    self.assertLess(_time.monotonic() - t1, 1.0)
                    done_scr = _wait_done(scr_job["job_id"])
                    self.assertEqual(done_scr["status"], "done")
                    self.assertEqual(done_scr["result"]["summary"]["total"], 1)
                    self.assertEqual(done_scr["result"]["summary"]["add"], 1)
                    self.assertEqual(done_scr["result"]["scan"]["scanned_dirs"], 2)
                    latest_scr = instance.read_latest_core_job("package_screen")["job"]
                    self.assertEqual(latest_scr["job_id"], scr_job["job_id"])
                    self.assertEqual(latest_scr["result"]["summary"]["add"], 1)

                # 异常任务应持久化 failed 状态与明确错误原因，且 latest_done_job 仍保留最近一次成功筛选结果
                with patch.object(core_ledger, "scan_115_roots_live", side_effect=RuntimeError("115 授权已过期")):
                    fail_job = instance.run_core_screen({})
                    done_fail = _wait_done(fail_job["job_id"])
                    self.assertEqual(done_fail["status"], "failed")
                    self.assertIn("115 授权已过期", done_fail["error"])

                latest_after_fail = instance.read_latest_core_job("package_screen")
                self.assertEqual(latest_after_fail["job"]["status"], "failed")
                self.assertIsNotNone(latest_after_fail["latest_done_job"])
                self.assertEqual(latest_after_fail["latest_done_job"]["job_id"], scr_job["job_id"])
                self.assertEqual(latest_after_fail["latest_done_job"]["result"]["summary"]["add"], 1)

                with self.assertRaises(plugin.HTTPException) as ctx404:
                    instance.read_core_job("nonexistent-job-id")
                self.assertEqual(ctx404.exception.status_code, 404)
            finally:
                instance.stop_service()

    def test_v066_intrapackage_dedup_antidowngrade_and_chinese_sub_compat(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(VPS_EQUIVALENT_CORE_CONFIG)

                def _rec(path: str) -> dict | None:
                    name = Path(path).name
                    if "阿凡达" in name:
                        return {"media_type": "movie", "tmdb_id": "19995", "title": "阿凡达", "year": 2009, "category": "电影/外语电影", "original_language": "en"}
                    if "李茶的姑妈" in name:
                        return {"media_type": "movie", "tmdb_id": "547565", "title": "李茶的姑妈", "year": 2018, "category": "电影/华语电影", "original_language": "zh"}
                    if "Foreign" in name:
                        return {"media_type": "movie", "tmdb_id": "88888", "title": "Foreign", "year": 2024, "category": "电影/外语电影", "original_language": "en"}
                    if "Multi" in name:
                        return {"media_type": "movie", "tmdb_id": "77777", "title": "Multi", "year": 2024, "category": "电影/外语电影", "original_language": "en"}
                    if "ShowS01E02" in name:
                        return {"media_type": "tv", "tmdb_id": "66666", "title": "Show", "year": 2024, "season": 1, "episode": 2, "category": "电视剧/欧美剧", "original_language": "en"}
                    if "ShowS01E03" in name:
                        return {"media_type": "tv", "tmdb_id": "66666", "title": "Show", "year": 2024, "season": 1, "episode": 3, "category": "电视剧/欧美剧", "original_language": "en"}
                    if "LowLib" in name:
                        return {"media_type": "movie", "tmdb_id": "55555", "title": "LowLib", "year": 2022, "category": "电影/外语电影", "original_language": "en"}
                    return None

                def _prio(name: str, rule_group: str, size: int = 0, mediainfo=None, description: str = ""):
                    text = f"{name} {description}".upper()
                    has_zh = any(k in text for k in ("CHS", "CHT", "中字"))
                    if "2160P" in text or "4K" in text:
                        if "REMUX" in text and has_zh:
                            return {"rule_group": rule_group, "pri_order": 100, "rank": 1, "label": "P1", "desc": "P1"}
                        if ("HEVC" in text or "H265" in text or "WEB-DL" in text) and has_zh:
                            return {"rule_group": rule_group, "pri_order": 98, "rank": 3, "label": "P3", "desc": "P3"}
                    if "1080P" in text and has_zh:
                        if "REMUX" in text:
                            return {"rule_group": rule_group, "pri_order": 99, "rank": 2, "label": "P2", "desc": "P2"}
                        return {"rule_group": rule_group, "pri_order": 94, "rank": 7, "label": "P7", "desc": "P7"}
                    return None

                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=_rec,
                    priority_fn=_prio,
                )

                # 现库：1) 重命名后的 2160p 阿凡达（缺少编码/字幕标签导致 pri_order=0）；2) 1080p REMUX LowLib（P2）
                core_ledger.sync_library_ledger(
                    store,
                    [
                        {
                            "id": "lib-avatar", "provider_id": "lib-avatar", "kind": "file",
                            "path": "/测试媒体库/电影/阿凡达 (2009)/阿凡达 (2009) - 2160p.mkv",
                            "size": 30000, "sha1": "a" * 40, "pickcode": "pklibavatar",
                        },
                        {
                            "id": "lib-low", "provider_id": "lib-low", "kind": "file",
                            "path": "/测试媒体库/电影/LowLib (2022)/LowLib.2022.1080p.REMUX.CHS.mkv",
                            "size": 25000, "sha1": "b" * 40, "pickcode": "pkliblow",
                        },
                    ],
                    cfg,
                    adapter,
                    now=100,
                )

                package_files = [
                    # Bug 3 防降级：1080p REMUX (P2) 绝对禁止洗版现库 2160p (pri_order=0)
                    {"id": "p-av-1080", "provider_id": "p-av-1080", "kind": "file", "path": "/测试待处理/阿凡达.2009.1080p.REMUX.CHS.mkv", "size": 20000},
                    # Bug 3 允许：同 2160p 下更高优先级 P1 允许洗版现库 2160p (pri_order=0)
                    {"id": "p-av-2160", "provider_id": "p-av-2160", "kind": "file", "path": "/测试待处理/阿凡达.2009.2160p.REMUX.CHS.mkv", "size": 40000},
                    # Bug 3 允许：更高分辨率 4K WEB-DL (P3) 允许洗版现库 1080p REMUX (P2)
                    {"id": "p-low-4k", "provider_id": "p-low-4k", "kind": "file", "path": "/测试待处理/LowLib.2022.2160p.WEB-DL.CHS.mkv", "size": 15000},
                    # Bug 2 大包内同电影多版本去重：2160p(12GB) > 2160p(8GB) > 1080p REMUX(20GB)
                    {"id": "p-m-1080", "provider_id": "p-m-1080", "kind": "file", "path": "/测试待处理/Multi.2024.1080p.REMUX.CHS.mkv", "size": 20000},
                    {"id": "p-m-4k-small", "provider_id": "p-m-4k-small", "kind": "file", "path": "/测试待处理/Multi.2024.2160p.WEB-DL.CHS.small.mkv", "size": 8000},
                    {"id": "p-m-4k-big", "provider_id": "p-m-4k-big", "kind": "file", "path": "/测试待处理/Multi.2024.2160p.WEB-DL.CHS.big.mkv", "size": 12000},
                    # Bug 2 大包内同集去重 vs 不同集保留
                    {"id": "p-tv-e2-a", "provider_id": "p-tv-e2-a", "kind": "file", "path": "/测试待处理/ShowS01E02.1080p.WEB-DL.CHS.mkv", "size": 2000},
                    {"id": "p-tv-e2-b", "provider_id": "p-tv-e2-b", "kind": "file", "path": "/测试待处理/ShowS01E02.2160p.WEB-DL.CHS.mkv", "size": 5000},
                    {"id": "p-tv-e3", "provider_id": "p-tv-e3", "kind": "file", "path": "/测试待处理/ShowS01E03.1080p.WEB-DL.CHS.mkv", "size": 2000},
                    # Bug 4 华语片字幕兼容：未写中字但 TMDB 原语言 zh -> 自动匹配 4K+HEVC+CNSUB -> ADD
                    {"id": "p-zh", "provider_id": "p-zh", "kind": "file", "path": "/测试待处理/李茶的姑妈 2018 4K.HEVC.mp4", "size": 9000},
                    # Bug 4 对照：外语片未写中字 -> 不自动补中字 -> KEEP_IN_PACKAGE 且有清晰中文原因
                    {"id": "p-en", "provider_id": "p-en", "kind": "file", "path": "/测试待处理/Foreign.2024.4K.HEVC.mp4", "size": 9000},
                ]

                screened = core_ledger.screen_package_files(store, package_files, cfg, adapter)
                by_id = {row["object_id"]: row for row in screened["items"]}

                # Bug 3 断言
                self.assertEqual(by_id["p-av-1080"]["decision"], "KEEP_IN_PACKAGE")
                self.assertIn("禁止低分辨率洗版高分辨率", by_id["p-av-1080"]["reason"])
                self.assertEqual(by_id["p-av-2160"]["decision"], "UPGRADE")
                self.assertEqual(by_id["p-low-4k"]["decision"], "UPGRADE")

                # Bug 2 断言：Multi 只保留唯一 2160p 大体积版本，其余均 KEEP 并注明替代者
                self.assertEqual(by_id["p-m-4k-big"]["decision"], "ADD")
                for loser in ("p-m-1080", "p-m-4k-small"):
                    self.assertEqual(by_id[loser]["decision"], "KEEP_IN_PACKAGE")
                    self.assertIn("Multi.2024.2160p.WEB-DL.CHS.big.mkv", by_id[loser]["reason"])
                self.assertEqual(by_id["p-tv-e2-b"]["decision"], "ADD")
                self.assertEqual(by_id["p-tv-e2-a"]["decision"], "KEEP_IN_PACKAGE")
                self.assertIn("ShowS01E02.2160p.WEB-DL.CHS.mkv", by_id["p-tv-e2-a"]["reason"])
                self.assertEqual(by_id["p-tv-e3"]["decision"], "ADD")

                # Bug 4 断言
                self.assertEqual(by_id["p-zh"]["decision"], "ADD")
                self.assertEqual(by_id["p-en"]["decision"], "KEEP_IN_PACKAGE")
                self.assertIn("未命中优先级规则组", by_id["p-en"]["reason"])
            finally:
                store.stop()

    def test_v067_rate_limit_retry_failed_dirs_and_grouped_library_pagination(self):
        from types import SimpleNamespace

        tree = {
            "/影视资源": [
                SimpleNamespace(type="dir", path="/影视资源/电视剧/", name="电视剧", fileid="10"),
                SimpleNamespace(type="dir", path="/影视资源/动漫/", name="动漫", fileid="20"),
                SimpleNamespace(type="dir", path="/影视资源/故障目录/", name="故障目录", fileid="30"),
            ],
            "/影视资源/电视剧": [
                SimpleNamespace(type="file", path="/影视资源/电视剧/Gamma.S01E01.2160p.WEB-DL.CHS.HEVC.mkv", name="Gamma.S01E01.2160p.WEB-DL.CHS.HEVC.mkv", fileid="11", size=3000),
                SimpleNamespace(type="file", path="/影视资源/电视剧/Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv", name="Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv", fileid="12", size=3000),
            ],
            "/影视资源/动漫": [
                SimpleNamespace(type="file", path="/影视资源/动漫/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv", name="Alpha.2024.1080p.WEB-DL.CHS.H265.mkv", fileid="21", size=4000),
            ],
        }
        attempts = {"/影视资源/电视剧": 0}
        sleeps = []

        def fake_get_item(sid, p):
            key = str(p).rstrip("/") or "/"
            return SimpleNamespace(type="dir", path=key, name=Path(key).name, fileid=f"id-{key}") if key in tree else None

        def fake_list_files(item):
            key = str(item.path).rstrip("/") or "/"
            if key == "/影视资源/故障目录":
                raise RuntimeError("115 rate limit 429")
            if key == "/影视资源/电视剧":
                attempts[key] += 1
                if attempts[key] <= 2:
                    raise RuntimeError("115 transient 429")
            return list(tree.get(key, []))

        videos, stats = core_ledger.scan_115_roots_live(
            "storage-test",
            ["/影视资源"],
            throttle_seconds=0.0,
            max_retries=2,
            retry_backoff_seconds=0.5,
            get_item_fn=fake_get_item,
            list_files_fn=fake_list_files,
            sleep_fn=sleeps.append,
        )
        # /影视资源/电视剧 经 2 次退避重试后完整扫出；/影视资源/故障目录 记入 failed_dirs 不静默丢失
        self.assertEqual(len(videos), 3)
        self.assertGreaterEqual(stats["retried_calls"], 4)
        self.assertIn("/影视资源/故障目录", stats["failed_dirs"])
        self.assertIn(0.5, sleeps)
        self.assertIn(1.0, sleeps)

        # 资源库清单：剧集按作品折叠汇总 + 分页
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(VPS_EQUIVALENT_CORE_CONFIG)

                def _rec(path: str):
                    name = Path(path).name
                    if "S01E01" in name:
                        return {"media_type": "tv", "tmdb_id": "2001", "title": "Gamma", "year": 2025, "season": 1, "episode": 1}
                    if "S01E02" in name:
                        return {"media_type": "tv", "tmdb_id": "2001", "title": "Gamma", "year": 2025, "season": 1, "episode": 2}
                    if "Alpha" in name:
                        return {"media_type": "movie", "tmdb_id": "1001", "title": "Alpha", "year": 2024}
                    return None

                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=_rec,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(name, rule_group),
                )
                core_ledger.sync_library_ledger(store, videos, cfg, adapter, now=100)
                page1 = core_ledger.list_library_ledger(store, grouped=True, page=1, page_size=1)
                self.assertEqual(page1["total"], 2)
                self.assertEqual(page1["total_works"], 2)
                self.assertEqual(page1["total_movies"], 1)
                self.assertEqual(page1["total_episodes"], 2)
                self.assertEqual(page1["total_pages"], 2)
                all_grouped = core_ledger.list_library_ledger(store, grouped=True, page=1, page_size=10)
                tv_row = next(r for r in all_grouped["items"] if r["media_type"] == "tv")
                self.assertTrue(tv_row["is_series_group"])
                self.assertEqual(tv_row["episode_count"], 2)
                self.assertEqual(len(tv_row["episodes"]), 2)
            finally:
                store.stop()

    def test_v067_fallback_recognition_and_iso_exclusion(self):
        cands = core_mp_adapter.build_fallback_recognize_candidates(
            "/大包/（7.2）[DIY简繁][40.38GB] The.Dark.Knight.2008.2160p.REMUX.mkv"
        )
        self.assertTrue(any("The Dark Knight (2008)" in c for c in cands), cands)

        # 首次识别失败（带评分前缀与方括号），二次兜底识别命中
        def _strict_rec(path_or_title: str):
            if "（7.2）" in path_or_title or "[DIY" in path_or_title:
                return None
            if "The Dark Knight (2008)" in path_or_title:
                return {"media_type": "movie", "tmdb_id": "155", "title": "蝙蝠侠：黑暗骑士", "year": 2008, "category": "电影/外语电影"}
            return None

        adapter = core_mp_adapter.MPNativeAdapter(
            rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
            recognize_fn=_strict_rec,
            priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(name, rule_group),
        )
        rec = adapter.recognize("/大包/（7.2）[DIY简繁][40.38GB] The.Dark.Knight.2008.2160p.REMUX.CHS.HEVC.mkv")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["tmdb_id"], "155")

        # .iso 蓝光原盘直接标明已排除，而非影视身份未确认
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(VPS_EQUIVALENT_CORE_CONFIG)
                screened = core_ledger.screen_package_files(
                    store,
                    [
                        {"id": "iso-1", "provider_id": "iso-1", "kind": "file", "path": "/大包/Avatar.2009.BluRay.iso", "size": 50000},
                        {"id": "fb-1", "provider_id": "fb-1", "kind": "file", "path": "/大包/（7.2）[DIY简繁][40.38GB] The.Dark.Knight.2008.2160p.REMUX.CHS.HEVC.mkv", "size": 40000},
                    ],
                    cfg,
                    adapter,
                )
                by_id = {row["object_id"]: row for row in screened["items"]}
                self.assertEqual(by_id["iso-1"]["decision"], "KEEP_IN_PACKAGE")
                self.assertIn("蓝光原盘", by_id["iso-1"]["reason"])
                self.assertNotIn("身份未确认", by_id["iso-1"]["reason"])
                self.assertEqual(by_id["fb-1"]["decision"], "ADD")
                self.assertEqual(by_id["fb-1"]["tmdb_id"], "155")
            finally:
                store.stop()

    def test_v068_media_top_folder_and_strm_mirror_alignment(self):
        mp_dirs = [
            {"library_path": "/影视资源/电影", "media_type": "电影", "media_category": ""},
            {"library_path": "/影视资源/电视剧", "media_type": "电视剧", "media_category": ""},
            {"library_path": "/影视资源/动漫", "media_type": "电视剧", "media_category": "动漫"},
            {"library_path": "/影视资源/综艺", "media_type": "电视剧", "media_category": "综艺"},
        ]
        # 电影 + 华语电影 -> 电影/华语电影，且本地 STRM 严格镜像
        sub_movie = core_mp_adapter.resolve_media_subpath("movie", "华语电影", "/影视资源", mp_dirs=mp_dirs)
        self.assertEqual(sub_movie, "电影/华语电影")
        target = f"/影视资源/{sub_movie}/李茶的姑妈 (2018)/李茶的姑妈 (2018).mp4"
        strm = core_ledger.compute_local_strm_path(target, ("/影视资源",), "/网盘/STRM")
        self.assertEqual(strm, "/网盘/STRM/电影/华语电影/李茶的姑妈 (2018)/李茶的姑妈 (2018).strm")

        # 动漫 / 综艺不重复叠加
        self.assertEqual(core_mp_adapter.resolve_media_subpath("tv", "动漫", "/影视资源", mp_dirs=mp_dirs), "动漫")
        self.assertEqual(core_mp_adapter.resolve_media_subpath("tv", "综艺", "/影视资源", mp_dirs=mp_dirs), "综艺")
        # 根目录已含 /电影 时不重复叠加
        self.assertEqual(core_mp_adapter.resolve_media_subpath("movie", "电影/华语电影", "/影视资源/电影", mp_dirs=[]), "华语电影")
        # 参考 115 现库结构兜底（含仅存在 /影视资源/电影/外语电影 或 /影视资源/电影 时，华语电影仍必须拼为 电影/华语电影）
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath(
                "movie", "华语电影", "/影视资源", mp_dirs=[],
                existing_paths=["/影视资源/电影/外语电影/盗梦空间 (2010)/盗梦空间 (2010).mkv"],
            ),
            "电影/华语电影",
        )
        # MP DirectoryHelper 返回 library_path=/影视资源（无子目录）且现库为空时，仍默认电影->电影/、剧集->电视剧/
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath(
                "movie", "华语电影", "/影视资源",
                mp_dirs=[{"library_path": "/影视资源", "media_type": "电影", "library_type_folder": False}],
                existing_paths=[],
            ),
            "电影/华语电影",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "国产剧", "/影视资源", mp_dirs=[], existing_paths=[]),
            "电视剧/国产剧",
        )

    def test_v068_async_execute_rollback_and_running_status_reconciliation(self):
        import time as _time
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = Path(directory)
            try:
                strm_dir = Path(directory) / "strm"
                strm_dir.mkdir()
                instance.write_core_config({
                    "u115_storage": "storage-test",
                    "u115_library_roots": ["/影视资源"],
                    "u115_package_roots": ["/测试大包"],
                    "local_strm_root": str(strm_dir),
                    "u115_staging_root": "/PT115洗版暂存",
                    "priority_rule_group": "通用影视洗版规则组",
                    "strm_helper_origin": "http://127.0.0.1:3000",
                    "strm_url_format": "pickcode",
                    "real_115_write_enabled": False,
                })
                fake_adapter = core_mp_adapter.MPNativeAdapter(
                    scrape_fn=lambda path, rec: {"scraped": True, "engine": "mock", "path": path},
                )

                def _wait_done(job_id):
                    deadline = _time.monotonic() + 5.0
                    while _time.monotonic() < deadline:
                        j = instance.read_core_job(job_id)
                        if j["status"] != "running":
                            return j
                        _time.sleep(0.02)
                    raise AssertionError(f"job {job_id} timed out")

                tasks = [{
                    "object_id": "pkg-1",
                    "provider_id": "pkg-1",
                    "work_key": "movie:1001",
                    "media_type": "movie",
                    "tmdb_id": "1001",
                    "title": "Alpha",
                    "year": 2024,
                    "decision": "ADD",
                    "pickcode": "pkalpha0001",
                    "sha1": "a" * 40,
                    "size": 5000,
                    "source_path": "/测试大包/Alpha.2024.mkv",
                    "target": {"target_path": "/影视资源/电影/外语电影/Alpha (2024)/Alpha (2024).mkv"},
                    "priority": {"rule_group": "通用影视洗版规则组", "rank": 1, "label": "P1", "pri_order": 100},
                }]
                with patch.object(core_mp_adapter, "MPNativeAdapter", return_value=fake_adapter):
                    t0 = _time.monotonic()
                    # 模拟前端误传非布尔对象（如 PointerEvent）或显式 dry_run=True 时，绝不触发 403 真实开关拦截
                    exec_job = instance.run_core_execute({"tasks": tasks, "live": {"isTrusted": True}, "dry_run": True})
                    self.assertLess(_time.monotonic() - t0, 1.0)
                    done_exec = _wait_done(exec_job["job_id"])
                    self.assertEqual(done_exec["status"], "done")
                    run_id = done_exec["result"]["run_id"]

                    runs = instance.read_core_executions()["items"]
                    self.assertEqual(runs[0]["run_id"], run_id)
                    self.assertEqual(runs[0]["mode"], "dry_run")
                    self.assertEqual(runs[0]["status"], "completed")
                    self.assertEqual(runs[0]["done_steps"], 1)

                    # 异步回滚
                    rb_job = instance.rollback_core_execution(run_id)
                    done_rb = _wait_done(rb_job["job_id"])
                    self.assertEqual(done_rb["status"], "done")
                    runs_after = instance.read_core_executions()["items"]
                    self.assertEqual(runs_after[0]["status"], "rolled_back")
                    self.assertEqual(runs_after[0]["done_steps"], 0)

                # 模拟历史卡在 running / done_steps=0 但 steps 已完成的脏记录，验证自动校正
                with instance._writable_store() as store, store.write() as db:
                    db.execute(
                        "UPDATE core_execution_runs SET status='running', done_steps=0 WHERE run_id=?",
                        (run_id,),
                    )
                    db.execute(
                        "UPDATE core_execution_steps SET status='done', error='' WHERE run_id=?",
                        (run_id,),
                    )
                healed = instance.read_core_executions()["items"][0]
                self.assertEqual(healed["status"], "completed")
                self.assertEqual(healed["done_steps"], 1)
            finally:
                instance.stop_service()

    def test_v080_transfer_history_restore_two_level_categories_and_manual_force_execute(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=True)
                )
                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                    scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock"},
                )

                # 1. 重命名后丢失编码/字幕标签的文件，通过 TransferHistory 索引还原原始名、二级分类与封面海报
                renamed_path = "/测试媒体库/电影/外语电影/Alpha (2024)/Alpha (2024).mkv"
                fake_transfer_index = {
                    "by_dest": {
                        renamed_path: {
                            "original_name": "Alpha.2024.2160p.REMUX.CHS.HEVC.mkv",
                            "category": "外语电影",
                            "poster_url": "https://image.tmdb.org/t/p/w500/alpha.jpg",
                        },
                    },
                    "by_work": {},
                    "by_series": {},
                }
                core_ledger.sync_library_ledger(
                    store,
                    [{
                        "id": "lib-1", "provider_id": "lib-1", "kind": "file",
                        "path": renamed_path, "size": 15_000_000_000, "sha1": "a" * 40, "pickcode": "pkalpha1",
                    }],
                    cfg, adapter, now=100, transfer_index=fake_transfer_index,
                )

                # 2. 两级分类筛选 + 总体积 + 原名/海报持久化
                lib_all = core_ledger.list_library_ledger(store, grouped=True)
                self.assertEqual(lib_all["categories_by_type"]["movie"], ["外语电影"])
                row = lib_all["items"][0]
                self.assertEqual(row["priority_label"], "P1")
                self.assertEqual(row["category"], "外语电影")
                self.assertEqual(row["poster_url"], "https://image.tmdb.org/t/p/w500/alpha.jpg")
                self.assertEqual(row["original_name"], "Alpha.2024.2160p.REMUX.CHS.HEVC.mkv")
                self.assertEqual(row["total_size"], 15_000_000_000)

                filtered_hit = core_ledger.list_library_ledger(store, media_type="movie", category="外语电影", grouped=True)
                self.assertEqual(filtered_hit["total"], 1)
                filtered_miss = core_ledger.list_library_ledger(store, media_type="movie", category="华语电影", grouped=True)
                self.assertEqual(filtered_miss["total"], 0)

                # 3. 细分留在原大包 4 个子原因码 + 已识别未命中规则项支持手动勾选强行迁移并永久保存原大包文件名
                pkg_files = [
                    # 库内缺失但未命中规则（缺少 4K/1080p/CHS 标签）-> MISSING_NO_RULE, manual_eligible=True
                    {"id": "p-miss", "provider_id": "p-miss", "kind": "file", "path": "/测试待处理/Beta.2023.720p.mkv", "size": 2_000_000_000, "pickcode": "pkbeta720"},
                    # 原盘排除 -> UNRECOGNIZED_OR_ISO, manual_eligible=False
                    {"id": "p-iso", "provider_id": "p-iso", "kind": "file", "path": "/测试待处理/Disc.2024.iso", "size": 40_000_000_000},
                ]
                screened = core_ledger.screen_package_files(store, pkg_files, cfg, adapter)
                by_id = {r["object_id"]: r for r in screened["items"]}
                self.assertEqual(by_id["p-miss"]["keep_reason_code"], "missing_unmatched")
                self.assertTrue(by_id["p-miss"]["manual_eligible"])
                self.assertIsNotNone(by_id["p-miss"]["manual_target"])
                self.assertEqual(by_id["p-iso"]["keep_reason_code"], "unrecognized_or_excluded")
                self.assertFalse(by_id["p-iso"]["manual_eligible"])

                # 手动勾选强行迁移 p-miss -> 真实执行后落盘并在账本中永久保存 original_name
                class FakeLiveStorage(plugin.core_executor.SandboxCloudStorage):
                    is_real_storage = True

                live_storage = FakeLiveStorage({"/测试待处理/Beta.2023.720p.mkv": {"path": "/测试待处理/Beta.2023.720p.mkv", "pickcode": "pkbeta720"}})
                force_task = {**by_id["p-miss"], "force_execute": True, "target": by_id["p-miss"]["manual_target"]}
                exec_res = plugin.core_executor.execute_core_tasks(
                    store, [force_task], cfg, adapter, storage=live_storage, dry_run=False, now=200,
                )
                self.assertEqual(exec_res["status"], "completed")
                ledger_after = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
                self.assertEqual(ledger_after["movie:1002"]["original_name"], "Beta.2023.720p.mkv")
            finally:
                store.stop()

    def test_v081_incremental_sync_real_directory_categories_and_keep_fallback(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(
                        VPS_EQUIVALENT_CORE_CONFIG,
                        u115_library_roots=["/影视资源"],
                    )
                )
                recognize_calls: list[str] = []

                def counting_recognize(path: str):
                    recognize_calls.append(path)
                    if "哈哈哈哈哈" in path:
                        return {"media_type": "tv", "tmdb_id": "9001", "title": "哈哈哈哈哈", "year": 2020, "season": 1, "episode": 1}
                    if "进击的巨人" in path:
                        return {"media_type": "tv", "tmdb_id": "9002", "title": "进击的巨人", "year": 2013, "season": 1, "episode": 1}
                    if "流浪地球2" in path:
                        return {"media_type": "movie", "tmdb_id": "9003", "title": "流浪地球2", "year": 2023}
                    if "狂飙" in path:
                        return {"media_type": "tv", "tmdb_id": "9004", "title": "狂飙", "year": 2023, "season": 1, "episode": 1}
                    return fake_recognize(path)

                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=counting_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                )

                initial_files = [
                    {"id": "f1", "provider_id": "f1", "kind": "file", "path": "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.2160p.CHS.mkv", "size": 20_000, "sha1": "1" * 40},
                    {"id": "f2", "provider_id": "f2", "kind": "file", "path": "/影视资源/动漫/日番/进击的巨人 (2013)/Season 1/S01E01.mkv", "size": 3_000, "sha1": "2" * 40},
                    {"id": "f3", "provider_id": "f3", "kind": "file", "path": "/影视资源/综艺/哈哈哈哈哈 (2020)/Season 1/S01E01.mkv", "size": 4_000, "sha1": "3" * 40},
                ]
                res1 = core_ledger.sync_library_ledger(
                    store, initial_files, cfg, adapter, now=100, transfer_index={}, incremental=True, prune_missing=True,
                )
                self.assertEqual(res1["indexed"], 3)
                self.assertEqual(res1["newly_recognized"], 3)
                self.assertEqual(res1["skipped_unchanged"], 0)
                self.assertEqual(len(recognize_calls), 3)

                # 1. 验证真实目录层级一二级分类（严禁把 哈哈哈哈哈 (2020) 当二级分类）
                lib = core_ledger.list_library_ledger(store, grouped=True, library_roots=cfg.u115_library_roots)
                self.assertEqual(lib["top_categories"], ["电影", "动漫", "综艺"])
                self.assertEqual(lib["categories_by_top"]["电影"], ["华语电影"])
                self.assertEqual(lib["categories_by_top"]["动漫"], ["日番"])
                self.assertEqual(lib["categories_by_top"]["综艺"], [])

                # 按一级目录「综艺」筛选应只返回哈哈哈哈哈，且二级分类为空
                lib_variety = core_ledger.list_library_ledger(store, top_category="综艺", grouped=True, library_roots=cfg.u115_library_roots)
                self.assertEqual(lib_variety["total"], 1)
                self.assertEqual(lib_variety["items"][0]["title"], "哈哈哈哈哈")
                self.assertEqual(lib_variety["items"][0]["category"], "")

                # 2. 增量同步：保留 f1/f2 未变，删除 f3，新增 f4 -> 仅识别 f4，跳过 f1/f2，清理 f3
                recognize_calls.clear()
                second_files = [
                    initial_files[0],
                    initial_files[1],
                    {"id": "f4", "provider_id": "f4", "kind": "file", "path": "/影视资源/电视剧/国产剧/狂飙 (2023)/Season 1/S01E01.mkv", "size": 5_000, "sha1": "4" * 40},
                ]
                res2 = core_ledger.sync_library_ledger(
                    store, second_files, cfg, adapter, now=200, transfer_index={}, incremental=True, prune_missing=True,
                )
                self.assertEqual(res2["indexed"], 3)
                self.assertEqual(res2["skipped_unchanged"], 2)
                self.assertEqual(res2["newly_recognized"], 1)
                self.assertEqual(res2["pruned"], 1)
                self.assertEqual(len(recognize_calls), 1)

                # 全量重扫：incremental=False 必须重新识别全部 3 个文件
                recognize_calls.clear()
                res3 = core_ledger.sync_library_ledger(
                    store, second_files, cfg, adapter, now=300, transfer_index={}, incremental=False, prune_missing=True,
                )
                self.assertEqual(res3["skipped_unchanged"], 0)
                self.assertEqual(res3["newly_recognized"], 3)
                self.assertEqual(len(recognize_calls), 3)

                # 3. 验证旧缓存筛选记录（缺失 keep_reason_code）精准兜底归入 4 类，不再全部归入不优于现库
                legacy_cached = {
                    "schema": "core-screening:v1",
                    "summary": {"total": 4, "add": 0, "upgrade": 0, "keep_in_package": 4},
                    "items": [
                        {"object_id": "old-1", "decision": "KEEP_IN_PACKAGE", "work_key": "movie:500", "existing": None, "reason": "未命中优先级规则组「通用」，留在原大包"},
                        {"object_id": "old-2", "decision": "KEEP_IN_PACKAGE", "work_key": "movie:501", "replaced_by": "Best.mkv", "reason": "大包内同作品存在更优版本，已被「Best.mkv」替代，留在原大包"},
                        {"object_id": "old-3", "decision": "KEEP_IN_PACKAGE", "name": "Movie.iso", "work_key": None, "reason": "蓝光原盘 (.iso) 已排除，留在原大包"},
                        {"object_id": "old-4", "decision": "KEEP_IN_PACKAGE", "work_key": "movie:502", "existing": {"work_key": "movie:502"}, "reason": "新版本不优于现库，留在原大包"},
                    ],
                }
                enriched = plugin.core_executor.enrich_screening_with_executions(store, legacy_cached)
                emap = {r["object_id"]: r for r in enriched["items"]}
                self.assertEqual(emap["old-1"]["keep_reason_code"], "missing_unmatched")
                self.assertTrue(emap["old-1"]["manual_eligible"])
                self.assertEqual(emap["old-2"]["keep_reason_code"], "duplicate_in_package")
                self.assertEqual(emap["old-3"]["keep_reason_code"], "unrecognized_or_excluded")
                self.assertFalse(emap["old-3"]["manual_eligible"])
                self.assertEqual(emap["old-4"]["keep_reason_code"], "not_better_than_library")
                self.assertEqual(enriched["summary"]["keep_missing_no_rule"], 1)
                self.assertEqual(enriched["summary"]["keep_intra_dup"], 1)
                self.assertEqual(enriched["summary"]["keep_unrecognized_or_iso"], 1)
                self.assertEqual(enriched["summary"]["keep_not_better"], 1)
            finally:
                store.stop()

    def test_v082_existing_movie_reclassified_and_tv_transfer_history_incremental_recalc(self):
        from types import SimpleNamespace

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, u115_library_roots=["/影视资源"])
                )

                def tv_recognize(path: str):
                    if "妖铃铃" in path:
                        return {"media_type": "movie", "tmdb_id": "491001", "title": "妖铃铃", "year": 2017, "original_language": "zh"}
                    if "难哄" in path and "S01E01" in path:
                        return {"media_type": "tv", "tmdb_id": "255001", "title": "难哄", "year": 2025, "season": 1, "episode": 1, "original_language": "zh"}
                    if "难哄" in path and "S01E02" in path:
                        return {"media_type": "tv", "tmdb_id": "255001", "title": "难哄", "year": 2025, "season": 1, "episode": 2, "original_language": "zh"}
                    return fake_recognize(path)

                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=tv_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                )

                # 1. 初始入库：暂无 TransferHistory 索引时，重命名后的国产剧「难哄」两集均显示「未命中」
                lib_files = [
                    {"id": "m1", "provider_id": "m1", "kind": "file", "path": "/影视资源/电影/华语电影/妖铃铃 (2017)/妖铃铃.2017.2160p.WEB-DL.H265.mkv", "size": 9_000, "sha1": "a" * 40},
                    {"id": "t1", "provider_id": "t1", "kind": "file", "path": "/影视资源/电视剧/国产剧/难哄 (2025)/Season 1/难哄 - S01E01 - 第 1 集.mkv", "size": 3_000, "sha1": "b" * 40},
                    {"id": "t2", "provider_id": "t2", "kind": "file", "path": "/影视资源/电视剧/国产剧/难哄 (2025)/Season 1/难哄 - S01E02 - 第 2 集.mkv", "size": 3_100, "sha1": "c" * 40},
                ]
                core_ledger.sync_library_ledger(
                    store, lib_files, cfg, adapter, now=100, transfer_index={}, incremental=True,
                )
                before_tv = core_ledger.list_library_ledger(store, top_category="电视剧", grouped=True, library_roots=cfg.u115_library_roots)
                self.assertEqual(before_tv["items"][0]["priority_label"], "未命中")

                # 2. 模拟 MP V3 TransferHistoryOper（dest 为 /media/link/电视剧/...，与 /影视资源/电视剧/国产剧/... 路径前缀不同）
                class FakeV3TransferOper:
                    def list_by_title(self, query="", page=1, count=500):
                        return [
                            SimpleNamespace(
                                status=True,
                                src="/downloads/难哄.The.First.Frost.S01E01.2160p.WEB-DL.H265-PT.mkv",
                                dest="/media/link/电视剧/国产剧/难哄 (2025)/Season 1/难哄 - S01E01 - 第 1 集.mkv",
                                type="电视剧",
                                category="国产剧",
                                media_id="255001",
                                seasons="S01",
                                episodes="E01",
                                image="/poster_nanhong.jpg",
                            ),
                            SimpleNamespace(
                                status=True,
                                src="/downloads/难哄.The.First.Frost.S01E02.1080p.WEB-DL.H265-PT.mkv",
                                dest="/media/link/电视剧/国产剧/难哄 (2025)/Season 1/难哄 - S01E02 - 第 2 集.mkv",
                                type="电视剧",
                                category="国产剧",
                                media_id="255001",
                                seasons="S01",
                                episodes="E02",
                                image="/poster_nanhong.jpg",
                            ),
                        ] if page == 1 else []

                t_index = core_mp_adapter.load_mp_transfer_history_index(oper=FakeV3TransferOper())
                self.assertIn("tv:255001:S01E01", t_index["by_work"])
                self.assertIn("tv:255001:S01E02", t_index["by_work"])

                # 3. 增量同步（incremental=True）：路径/大小/SHA1未变，但当前为「未命中」的记录必须自动重算档位！
                #    E01 为 2160p WEB-DL（国产剧自动补中字 -> P3），E02 为 1080p WEB-DL（更低档位）
                #    剧集折叠视图应汇总展示子集命中的最高优先级档位 P3！
                inc_res = core_ledger.sync_library_ledger(
                    store, lib_files, cfg, adapter, now=200, transfer_index=t_index, incremental=True,
                )
                self.assertEqual(inc_res["skipped_unchanged"], 3)
                after_tv = core_ledger.list_library_ledger(store, top_category="电视剧", grouped=True, library_roots=cfg.u115_library_roots)
                self.assertEqual(after_tv["items"][0]["priority_label"], "P3")
                ep_labels = {ep["episode"]: ep["priority_label"] for ep in after_tv["items"][0]["episodes"]}
                self.assertEqual(ep_labels[1], "P3")
                self.assertNotEqual(ep_labels[2], "未命中")

                # 4. Bug 1 验证：旧缓存里「妖铃铃」另一未命中版本曾标为 missing_unmatched，加载时动态对照账本后必须归为 not_better_than_library
                stale_screen = {
                    "schema": "core-screening:v1",
                    "summary": {"total": 1, "add": 0, "upgrade": 0, "keep_in_package": 1, "keep_missing_no_rule": 1},
                    "items": [
                        {
                            "object_id": "pkg-yll-720p",
                            "decision": "KEEP_IN_PACKAGE",
                            "keep_reason_code": "missing_unmatched",
                            "work_key": "movie:491001",
                            "existing": None,
                            "reason": "未命中优先级规则组「通用」，留在原大包",
                        },
                    ],
                }
                refreshed = plugin.core_executor.enrich_screening_with_executions(store, stale_screen)
                item = refreshed["items"][0]
                self.assertEqual(item["keep_reason_code"], "not_better_than_library")
                self.assertIn("库内已有该作品", item["reason"])
                self.assertIsNotNone(item["existing"])
                self.assertEqual(refreshed["summary"]["keep_missing_no_rule"], 0)
                self.assertEqual(refreshed["summary"]["keep_not_better"], 1)
            finally:
                store.stop()

    def test_v083_upgrade_cleans_old_strm_resolution_enhancements_and_manual_probe(self):
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(
                        VPS_EQUIVALENT_CORE_CONFIG,
                        u115_library_roots=["/影视资源"],
                        local_strm_root=str(strm_root),
                        real_115_write_enabled=True,
                    )
                )

                # 1. 第一层非标文件名容错 + 第二层 115 vdi 兜底 + 4K.HEVC 单文件防 BLU 误排除
                self.assertEqual(core_ledger.extract_resolution("新龙门客栈.1992.BD1080.国粤双语.中字.mp4"), 1080)
                self.assertEqual(core_ledger.extract_resolution("电影.2024.HD1080.mp4"), 1080)
                self.assertEqual(core_ledger.extract_resolution("电影.2024.UHD.mkv"), 2160)
                self.assertEqual(core_ledger.extract_resolution("电影.2024.2160.mkv"), 2160)
                self.assertEqual(core_ledger.resolve_file_resolution("无分辨率标注影片.2024.mkv", vdi=4), 2160)
                self.assertEqual(core_ledger.resolve_file_resolution("无分辨率标注影片.2024.mkv", vdi=3), 1080)

                norm_licha = core_ledger.normalize_release_name_for_priority("李茶的姑妈 2018 4K.HEVC.mp4", resolved_res=2160)
                self.assertIn("x265", norm_licha)
                norm_bd1080 = core_ledger.normalize_release_name_for_priority("新龙门客栈.1992.BD1080.mp4", resolved_res=1080)
                self.assertIn("1080p", norm_bd1080)

                # 2. 真实 UPGRADE 同步清理本地旧版 .strm 与同名前缀 .nfo，并在 rollback 时恢复旧 .strm
                old_cloud = "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.1080p.mkv"
                new_src = "/测试待处理/流浪地球2.2023.2160p.REMUX.CHS.mkv"
                new_dst = "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.2160p.REMUX.mkv"
                old_strm = strm_root / "电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.1080p.strm"
                old_nfo = strm_root / "电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.1080p.nfo"
                old_strm.parent.mkdir(parents=True, exist_ok=True)
                old_strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pkold1080", encoding="utf-8")
                old_nfo.write_text("<movie><title>old</title></movie>", encoding="utf-8")

                class FakeLiveStorage(plugin.core_executor.SandboxCloudStorage):
                    is_real_storage = True

                live_storage = FakeLiveStorage({
                    old_cloud: {"path": old_cloud, "pickcode": "pkold1080"},
                    new_src: {"path": new_src, "pickcode": "pknew4k"},
                })
                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                    scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock"},
                )
                upgrade_task = {
                    "object_id": "upg-1",
                    "provider_id": "upg-1",
                    "pickcode": "pknew4k",
                    "work_key": "movie:1001",
                    "media_type": "movie",
                    "tmdb_id": "1001",
                    "title": "流浪地球2",
                    "year": 2023,
                    "decision": "UPGRADE",
                    "source_path": new_src,
                    "existing": {"cloud_path": old_cloud, "pickcode": "pkold1080"},
                    "target": {"target_path": new_dst},
                    "priority": {"rank": 1, "pri_order": 100, "label": "P1"},
                }
                exec_res = plugin.core_executor.execute_core_tasks(
                    store, [upgrade_task], cfg, adapter, storage=live_storage, dry_run=False, now=100,
                )
                self.assertEqual(exec_res["status"], "completed")
                new_strm = strm_root / "电影/华语电影/流浪地球2 (2023)/流浪地球2.2023.2160p.REMUX.strm"
                self.assertTrue(new_strm.is_file())
                self.assertFalse(old_strm.exists())
                self.assertFalse(old_nfo.exists())

                # 回滚后新 .strm 删除，旧 .strm 完整恢复
                rb = plugin.core_executor.rollback_execution_run(
                    store, exec_res["run_id"], storage=live_storage, config=cfg, now=200,
                )
                self.assertEqual(rb["reverted_work_keys"], ["movie:1001"])
                self.assertFalse(new_strm.exists())
                self.assertTrue(old_strm.is_file())
                self.assertIn("pkold1080", old_strm.read_text(encoding="utf-8"))

                # 3. 第三层按需手动媒体探测（限速直链 + ffprobe JSON -> 重算优先级并升级为 ADD）
                unmatched_item = {
                    "object_id": "probe-1",
                    "provider_id": "probe-1",
                    "pickcode": "pkprobe1",
                    "work_key": "movie:2002",
                    "media_type": "movie",
                    "tmdb_id": "2002",
                    "title": "神秘影片",
                    "year": 2024,
                    "name": "神秘影片.2024.WEB-DL.mkv",
                    "source_path": "/测试待处理/神秘影片.2024.WEB-DL.mkv",
                    "size": 12_000_000_000,
                    "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "missing_unmatched",
                    "priority": None,
                    "existing": None,
                }
                fake_hdr_payload = {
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
                            "tags": {"language": "chi", "title": "简体中文"},
                        },
                    ],
                }
                probe_res = plugin.core_probe.probe_single_package_item(
                    store,
                    unmatched_item,
                    cfg,
                    adapter,
                    stream_url_fn=lambda sid, path, pc: ("http://127.0.0.1/fake.mkv", {"User-Agent": "test"}),
                    ffprobe_fn=lambda url, hdrs: fake_hdr_payload,
                    min_interval=0.0,
                )
                self.assertEqual(probe_res["probe"]["resolution"], 2160)
                self.assertTrue(probe_res["probe"]["hdr"])
                self.assertTrue(probe_res["probe"]["has_chinese_sub"])
                self.assertEqual(probe_res["item"]["decision"], "ADD")
                self.assertEqual(probe_res["item"]["priority"]["label"], "P3")

                # 探测出杜比视界时准确识别 dolby_vision=True 并受 !DV 规则组约束
                fake_dv_payload = {
                    "streams": [{
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "width": 3840,
                        "height": 2160,
                        "side_data_list": [{"side_data_type": "DOVI configuration record"}],
                    }],
                }
                dv_parsed = plugin.core_probe.parse_ffprobe_json(fake_dv_payload)
                self.assertTrue(dv_parsed["dolby_vision"])
                self.assertIn("DV", dv_parsed["synthesized_tags"])

                # 未安装 ffprobe 时给出明确中文提示
                with patch("shutil.which", return_value=None):
                    with self.assertRaisesRegex(RuntimeError, "未安装 ffprobe"):
                        plugin.core_probe.check_ffprobe_available()

                # v0.8.4 验证：默认优先走 P115StrmHelper 302 链接（支持容器内本机回环兜底），失败再回退 U115Pan 直链
                probed_urls: list[str] = []

                def fake_ffprobe_302(url: str, hdrs: dict):
                    probed_urls.append(url)
                    self.assertIn("User-Agent", hdrs)
                    if "127.0.0.1:3001" in url:
                        return fake_hdr_payload
                    raise RuntimeError("lan_unreachable")

                cfg_lan = core_config.CoreLoopConfig.load(
                    dict(
                        VPS_EQUIVALENT_CORE_CONFIG,
                        u115_library_roots=["/影视资源"],
                        strm_helper_origin="http://192.168.88.9:3000",
                    )
                )
                res_302 = plugin.core_probe.probe_single_package_item(
                    store,
                    unmatched_item,
                    cfg_lan,
                    adapter,
                    ffprobe_fn=fake_ffprobe_302,
                    min_interval=0.0,
                    use_cache=False,
                )
                self.assertEqual(res_302["item"]["decision"], "ADD")
                self.assertIn("192.168.88.9:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pkprobe1", probed_urls[0])
                self.assertIn("127.0.0.1:3001/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pkprobe1", probed_urls[1])
                self.assertIn("302", res_302["probe"]["source"])

                # 全部 302 不可达时自动回退至 U115Pan.get_stream_url 直链
                with patch.object(
                    plugin.core_probe,
                    "resolve_115_stream_url",
                    return_value=("https://cdn115.example/direct.mkv", {"User-Agent": "u115"}),
                ):
                    res_fb = plugin.core_probe.probe_single_package_item(
                        store,
                        unmatched_item,
                        cfg_lan,
                        adapter,
                        ffprobe_fn=lambda url, hdrs: fake_hdr_payload if "cdn115.example" in url else (_ for _ in ()).throw(RuntimeError("302_down")),
                        min_interval=0.0,
                        use_cache=False,
                    )
                    self.assertEqual(res_fb["item"]["decision"], "ADD")
                    self.assertEqual(res_fb["probe"]["source"], "U115Pan 直链")
            finally:
                store.stop()

    def test_v085_unified_target_category_and_metainfo_pix_encode_enrichment(self):
        from types import SimpleNamespace

        # 1. MetaInfo 分辨率与编码规范化回填（4K->2160p、HEVC->H265、AVC->H264、BD1080->1080p）
        meta_licha = SimpleNamespace(resource_pix="4K", video_encode="HEVC")
        pix1, enc1 = core_mp_adapter.enrich_meta_media_fields(
            meta_licha, "/测试大包/李茶的姑妈 2018 4K.HEVC.mp4",
        )
        self.assertEqual((pix1, enc1), ("2160p", "H265"))
        self.assertEqual(meta_licha.resource_pix, "2160p")
        self.assertEqual(meta_licha.video_encode, "H265")

        meta_xiuxiu = SimpleNamespace(resource_pix="", video_encode="")
        pix2, enc2 = core_mp_adapter.enrich_meta_media_fields(
            meta_xiuxiu,
            "/测试大包/羞羞的铁拳 (2017).MKV",
            probe_info={"resolution": 2160, "codec": "hevc"},
        )
        self.assertEqual((pix2, enc2), ("2160p", "H265"))
        self.assertEqual(meta_xiuxiu.resource_pix, "2160p")
        self.assertEqual(meta_xiuxiu.video_encode, "H265")

        meta_avc = SimpleNamespace(resource_pix="", video_encode="")
        pix3, enc3 = core_mp_adapter.enrich_meta_media_fields(
            meta_avc, "/测试大包/新龙门客栈.1992.BD1080.AVC.mp4",
        )
        self.assertEqual((pix3, enc3), ("1080p", "H264"))
        self.assertEqual(meta_avc.resource_pix, "1080p")
        self.assertEqual(meta_avc.video_encode, "H264")

        # 2. 探测后重算 & 手动强制迁移均统一调用 adapter.recommend_target（绝不沿用缺二级分类的旧 manual_target）
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(
                        VPS_EQUIVALENT_CORE_CONFIG,
                        u115_library_roots=["/影视资源"],
                        local_strm_root=str(strm_root),
                        real_115_write_enabled=True,
                    )
                )
                target_calls: list[dict] = []

                def fake_unified_target(cloud_path, rec, *, library_root, existing_paths=None, probe_info=None, vdi=None):
                    pix, enc = core_mp_adapter.enrich_meta_media_fields(None, cloud_path, probe_info=probe_info, vdi=vdi)
                    tag = ".".join(p for p in (pix, enc) if p)
                    title = rec.get("title") or "羞羞的铁拳"
                    year = rec.get("year") or 2017
                    ext = Path(cloud_path).suffix
                    fname = f"{title} ({year}) - {tag}{ext}" if tag else f"{title} ({year}){ext}"
                    out = {
                        "category": "电影/华语电影",
                        "relative_path": f"电影/华语电影/{title} ({year})/{fname}",
                        "target_path": f"{library_root.rstrip('/')}/电影/华语电影/{title} ({year})/{fname}",
                        "filename": fname,
                        "resource_pix": pix,
                        "video_encode": enc,
                    }
                    target_calls.append(out)
                    return out

                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                    target_fn=fake_unified_target,
                    scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock"},
                )

                # 2a. 即使旧条目里带着缺少 /华语电影 的 manual_target，探测后也必须重新计算为带 /华语电影 和 2160p.H265 的新路径
                stale_item = {
                    "object_id": "xx-1",
                    "provider_id": "xx-1",
                    "pickcode": "pkxx2017",
                    "work_key": "movie:471001",
                    "media_type": "movie",
                    "tmdb_id": "471001",
                    "title": "羞羞的铁拳",
                    "year": 2017,
                    "name": "羞羞的铁拳 (2017).MKV",
                    "source_path": "/测试大包/羞羞的铁拳 (2017).MKV",
                    "size": 10_000_000_000,
                    "decision": "KEEP_IN_PACKAGE",
                    "keep_reason_code": "missing_unmatched",
                    "manual_target": {"target_path": "/影视资源/电影/羞羞的铁拳 (2017)/羞羞的铁拳 (2017).MKV"},
                    "existing": None,
                }
                fake_hdr = {
                    "streams": [
                        {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160},
                        {"codec_type": "subtitle", "tags": {"language": "chi"}},
                    ]
                }
                probed = plugin.core_probe.probe_single_package_item(
                    store,
                    stale_item,
                    cfg,
                    adapter,
                    stream_url_fn=lambda sid, p, pc: ("http://127.0.0.1/xx.mkv", {}),
                    ffprobe_fn=lambda u, h: fake_hdr,
                    min_interval=0.0,
                )
                self.assertEqual(
                    probed["item"]["target"]["target_path"],
                    "/影视资源/电影/华语电影/羞羞的铁拳 (2017)/羞羞的铁拳 (2017) - 2160p.H265.MKV",
                )

                # 2b. 手动勾选强行迁移时，若传入的 target 缺少二级分类（仅 3 层），执行引擎自动走统一计算补全 /华语电影
                class FakeLiveStorage(plugin.core_executor.SandboxCloudStorage):
                    is_real_storage = True

                live_storage = FakeLiveStorage({
                    "/测试大包/李茶的姑妈 2018 4K.HEVC.mp4": {"path": "/测试大包/李茶的姑妈 2018 4K.HEVC.mp4", "pickcode": "pklc2018"},
                })
                force_task = {
                    "object_id": "lc-1",
                    "provider_id": "lc-1",
                    "pickcode": "pklc2018",
                    "work_key": "movie:551001",
                    "media_type": "movie",
                    "tmdb_id": "551001",
                    "title": "李茶的姑妈",
                    "year": 2018,
                    "decision": "KEEP_IN_PACKAGE",
                    "force_execute": True,
                    "source_path": "/测试大包/李茶的姑妈 2018 4K.HEVC.mp4",
                    "target": {"target_path": "/影视资源/电影/李茶的姑妈 (2018)/李茶的姑妈 (2018).mp4"},
                    "existing": None,
                }
                exec_res = plugin.core_executor.execute_core_tasks(
                    store, [force_task], cfg, adapter, storage=live_storage, dry_run=False, now=300,
                )
                self.assertEqual(exec_res["status"], "completed")
                self.assertEqual(
                    exec_res["steps"][0]["target_path"],
                    "/影视资源/电影/华语电影/李茶的姑妈 (2018)/李茶的姑妈 (2018) - 2160p.H265.mp4",
                )
            finally:
                store.stop()

    def test_v086_probed_rename_preserves_pix_encode_and_rollback_unlocks_screen_cache(self):
        # 1. 无画质标签的「羞羞的铁拳 (2017).MKV」探测 (2160p, x264) 后经 _default_recommend_target 准确输出「羞羞的铁拳 (2017) - 2160p.H264.MKV」
        target_xiuxiu = core_mp_adapter._default_recommend_target(
            "/测试大包/羞羞的铁拳 (2017).MKV",
            {"media_type": "movie", "tmdb_id": "471001", "title": "羞羞的铁拳", "year": 2017, "category": "华语电影"},
            library_root="/影视资源",
            probe_info={"resolution": 2160, "codec": "h264", "codec_tag": "x264"},
        )
        self.assertEqual(target_xiuxiu["resource_pix"], "2160p")
        self.assertEqual(target_xiuxiu["video_encode"], "H264")
        self.assertEqual(target_xiuxiu["filename"], "羞羞的铁拳 (2017) - 2160p.H264.mkv")
        self.assertEqual(
            target_xiuxiu["target_path"],
            "/影视资源/电影/华语电影/羞羞的铁拳 (2017)/羞羞的铁拳 (2017) - 2160p.H264.mkv",
        )

        # 同理「龙虾刑警.mkv」探测 (1080p, x264) -> 1080p.H264
        target_lobster = core_mp_adapter._default_recommend_target(
            "/测试大包/龙虾刑警.mkv",
            {"media_type": "movie", "tmdb_id": "520111", "title": "龙虾刑警", "year": 2018, "category": "华语电影"},
            library_root="/影视资源",
            probe_info={"resolution": 1080, "codec": "h264", "codec_tag": "x264"},
        )
        self.assertEqual(target_lobster["filename"], "龙虾刑警 (2018) - 1080p.H264.mkv")

        # 2. 回滚联动筛选缓存：rollback_execution_run 成功后自动解除最新大包筛选缓存中的「已执行」锁定
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(
                        VPS_EQUIVALENT_CORE_CONFIG,
                        u115_library_roots=["/影视资源"],
                        local_strm_root=str(strm_root),
                        real_115_write_enabled=True,
                    )
                )

                class FakeLiveStorage(plugin.core_executor.SandboxCloudStorage):
                    is_real_storage = True

                src_path = "/测试大包/羞羞的铁拳 (2017).MKV"
                dst_path = target_xiuxiu["target_path"]
                live_storage = FakeLiveStorage({src_path: {"path": src_path, "pickcode": "pkxx2017"}})
                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                    scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock"},
                )

                # 先写入一条最新已完成的 package_screen 缓存任务
                screen_item = {
                    "object_id": "xx-rb-1",
                    "provider_id": "xx-rb-1",
                    "pickcode": "pkxx2017",
                    "work_key": "movie:471001",
                    "media_type": "movie",
                    "tmdb_id": "471001",
                    "title": "羞羞的铁拳",
                    "year": 2017,
                    "name": "羞羞的铁拳 (2017).MKV",
                    "source_path": src_path,
                    "decision": "ADD",
                    "target": target_xiuxiu,
                    "existing": None,
                    "executed": False,
                }
                created_job = plugin.core_jobs.create_job(store, "package_screen", now=10)
                plugin.core_jobs.finish_job(
                    store,
                    created_job["job_id"],
                    status="done",
                    phase="done",
                    progress={},
                    result={
                        "schema": "core-screening:v1",
                        "summary": {"total": 1, "add": 1, "upgrade": 0, "keep_in_package": 0, "executed": 0},
                        "items": [screen_item],
                    },
                    now=20,
                )

                # 真实执行后，刷新缓存应标记为 executed=True
                exec_res = plugin.core_executor.execute_core_tasks(
                    store, [screen_item], cfg, adapter, storage=live_storage, dry_run=False, now=100,
                )
                self.assertEqual(exec_res["status"], "completed")
                done_job = plugin.core_jobs.get_latest_done_job(store, kind="package_screen")
                synced_after_exec = plugin.core_executor.enrich_screening_with_executions(store, done_job["result"])
                plugin.core_jobs.update_job_result(store, done_job["job_id"], synced_after_exec)
                self.assertTrue(synced_after_exec["items"][0]["executed"])

                # 执行回滚：无需重扫大包，最新筛选缓存自动解除 executed 锁定并恢复可勾选 ADD 状态
                rb = plugin.core_executor.rollback_execution_run(
                    store, exec_res["run_id"], storage=live_storage, config=cfg, now=200,
                )
                self.assertEqual(rb["unlocked_object_ids"], ["xx-rb-1"])
                cached_after_rb = plugin.core_jobs.get_latest_done_job(store, kind="package_screen")
                self.assertFalse(cached_after_rb["result"]["items"][0]["executed"])
                self.assertEqual(cached_after_rb["result"]["summary"]["executed"], 0)
                self.assertEqual(cached_after_rb["result"]["summary"]["add"], 1)
            finally:
                store.stop()

    def test_v087_lowercase_extension_and_move_verify_retry_case_insensitive(self):
        from pathlib import PurePosixPath
        from types import SimpleNamespace

        self.assertEqual(core_mp_adapter.normalize_lower_ext("/影视资源/电影/片名.MKV"), "/影视资源/电影/片名.mkv")
        self.assertEqual(core_mp_adapter.normalize_lower_ext("/影视资源/电影/片名.MP4"), "/影视资源/电影/片名.mp4")

        # 模拟 115 云端前两次严格路径查询返回 None（同步延迟），第 3 次通过目录大小写不敏感匹配成功核验
        calls = {"strict": 0, "list": 0, "sleeps": []}

        class DelayedCaseClient:
            def get_item_strict(self, path):
                calls["strict"] += 1
                return None

            def list(self, dir_item):
                calls["list"] += 1
                if calls["list"] < 3:
                    return []
                return [SimpleNamespace(fileid="987654", name="羞羞的铁拳 (2017) - 2160p.H264.MKV", pickcode="pkxx", size=1000)]

        adapter = plugin.core_executor.MPStorageAdapter("u115-test", min_interval_seconds=0.0)
        verified = adapter._verify_moved_target(
            DelayedCaseClient(),
            SimpleNamespace(fileid="dir1"),
            PurePosixPath("/影视资源/电影/华语电影/羞羞的铁拳 (2017)/羞羞的铁拳 (2017) - 2160p.H264.mkv"),
            "987654",
            retries=3,
            retry_delay=1.5,
            sleep_fn=lambda s: calls["sleeps"].append(s),
        )
        self.assertIsNotNone(verified)
        self.assertEqual(verified.fileid, "987654")
        self.assertEqual(calls["strict"], 3)
        self.assertEqual(calls["sleeps"], [1.5, 1.5])

    def test_v088_dv_blu_explicit_exclusion_and_safe_batch_probe_cache_and_circuit_breaker(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, u115_library_roots=["/影视资源"])
                )
                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                )

                # 1. 杜比视界与蓝光原盘在 !DOLBY / !BLU 规则组下直接归入 unrecognized_or_excluded（不混入 missing_unmatched）
                pkg_files = [
                    {"id": "dv-1", "provider_id": "dv-1", "kind": "file", "path": "/测试待处理/Alpha.2024.2160p.WEB-DL.DV.CHS.mkv", "size": 12_000, "sha1": "d" * 40, "pickcode": "pkdv1"},
                    {"id": "bd-1", "provider_id": "bd-1", "kind": "file", "path": "/测试待处理/Alpha.2024.BDMV.CHS.m2ts", "size": 40_000, "sha1": "b" * 40, "pickcode": "pkbd1"},
                    {"id": "unm-1", "provider_id": "unm-1", "kind": "file", "path": "/测试待处理/Beta.2023.WEB-DL.mkv", "size": 8_000, "sha1": "e" * 40, "pickcode": "pkunm1"},
                    {"id": "unm-2", "provider_id": "unm-2", "kind": "file", "path": "/测试待处理/Gamma.2024.WEB-DL.mkv", "size": 9_000, "sha1": "f" * 40, "pickcode": "pkunm2"},
                ]
                screened = core_ledger.screen_package_files(store, pkg_files, cfg, adapter)
                by_id = {r["object_id"]: r for r in screened["items"]}
                self.assertEqual(by_id["dv-1"]["keep_reason_code"], "unrecognized_or_excluded")
                self.assertIn("!DOLBY", by_id["dv-1"]["reason"])
                self.assertEqual(by_id["bd-1"]["keep_reason_code"], "unrecognized_or_excluded")
                self.assertIn("!BLU", by_id["bd-1"]["reason"])
                self.assertEqual(by_id["unm-1"]["keep_reason_code"], "missing_unmatched")
                self.assertEqual(by_id["unm-2"]["keep_reason_code"], "missing_unmatched")

                # 写入最新 package_screen 缓存供批量安全探测使用
                job = plugin.core_jobs.create_job(store, "package_screen", now=10)
                plugin.core_jobs.finish_job(
                    store, job["job_id"], status="done", phase="done", progress={}, result=screened, now=20,
                )

                # 2. 批量安全探测：unm-1 探出 2160p+HEVC+CHS -> 升为 ADD；unm-2 探出 DV -> 自动移入 unrecognized_or_excluded
                probe_calls = {"count": 0}

                def fake_probe_runner(url, hdrs):
                    probe_calls["count"] += 1
                    if "pkunm1" in url:
                        return {
                            "streams": [
                                {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160, "color_transfer": "smpte2084"},
                                {"codec_type": "subtitle", "tags": {"language": "chi"}},
                            ]
                        }
                    return {
                        "streams": [
                            {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160, "side_data_list": [{"side_data_type": "DOVI configuration record"}]},
                        ]
                    }

                batch_res = plugin.core_probe.run_safe_batch_probe(
                    store,
                    cfg,
                    adapter,
                    interval_seconds=0.0,
                    stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                    ffprobe_fn=fake_probe_runner,
                )
                self.assertEqual(batch_res["total_candidates"], 2)
                self.assertEqual(batch_res["probed"], 2)
                self.assertEqual(batch_res["promoted_add"], 1)
                self.assertEqual(batch_res["moved_excluded"], 1)
                self.assertFalse(batch_res["circuit_broken"])
                self.assertEqual(probe_calls["count"], 2)

                # 永久缓存命中验证：再次探测 unm-1 时 0 次 ffprobe 调用
                cached_res = plugin.core_probe.probe_single_package_item(
                    store,
                    by_id["unm-1"],
                    cfg,
                    adapter,
                    stream_url_fn=lambda sid, path, pc: (_ for _ in ()).throw(AssertionError("不应触发网络请求")),
                    ffprobe_fn=lambda u, h: (_ for _ in ()).throw(AssertionError("不应触发 ffprobe")),
                    min_interval=0.0,
                )
                self.assertTrue(cached_res["probe"]["cached"])
                self.assertEqual(cached_res["item"]["decision"], "ADD")

                # 3. 遇 115 限流 / 403 立即自动熔断停止，不再继续请求剩余条目
                job2 = plugin.core_jobs.create_job(store, "package_screen", now=30)
                fresh_items = [
                    {**by_id["unm-1"], "object_id": "cb-1", "sha1": "1" * 40, "pickcode": "pkcb1"},
                    {**by_id["unm-2"], "object_id": "cb-2", "sha1": "2" * 40, "pickcode": "pkcb2"},
                ]
                plugin.core_jobs.finish_job(
                    store, job2["job_id"], status="done", phase="done", progress={},
                    result={"schema": "core-screening:v1", "summary": {"total": 2, "keep_in_package": 2}, "items": fresh_items},
                    now=40,
                )
                cb_calls = {"n": 0}

                def rate_limit_probe(url, hdrs):
                    cb_calls["n"] += 1
                    raise RuntimeError("HTTP 403 Forbidden: 115 限流")

                cb_res = plugin.core_probe.run_safe_batch_probe(
                    store,
                    cfg,
                    adapter,
                    interval_seconds=0.0,
                    stream_url_fn=lambda sid, path, pc: (f"http://127.0.0.1/{pc}.mkv", {}),
                    ffprobe_fn=rate_limit_probe,
                )
                self.assertTrue(cb_res["circuit_broken"])
                self.assertEqual(cb_calls["n"], 1)
            finally:
                store.stop()

    def test_v089_documentary_variety_kids_anime_target_path_never_prefixed_with_tv(self):
        mp_dirs = [
            {"library_path": "/media/link/电影", "media_type": "电影", "media_category": "", "library_type_folder": False, "library_category_folder": True},
            {"library_path": "/media/link/电视剧", "media_type": "电视剧", "media_category": "", "library_type_folder": False, "library_category_folder": True},
            {"library_path": "/media/link/纪录片", "media_type": "电视剧", "media_category": "纪录片", "library_type_folder": False, "library_category_folder": False},
            {"library_path": "/media/link/综艺", "media_type": "电视剧", "media_category": "综艺", "library_type_folder": False, "library_category_folder": False},
            {"library_path": "/media/link/儿童", "media_type": "电视剧", "media_category": "儿童", "library_type_folder": False, "library_category_folder": False},
            {"library_path": "/media/link/动漫/国漫", "media_type": "电视剧", "media_category": "国漫", "library_type_folder": False, "library_category_folder": False},
        ]
        existing = [
            "/影视资源/电影/华语电影/流浪地球2 (2023)/流浪地球2.mkv",
            "/影视资源/电视剧/国产剧/难哄 (2025)/Season 1/S01E01.mkv",
        ]
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "纪录片", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "纪录片",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "综艺", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "综艺",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "儿童", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "儿童",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "国漫", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "动漫/国漫",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "国产剧", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "电视剧/国产剧",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("movie", "华语电影", "/影视资源", mp_dirs=mp_dirs, existing_paths=existing),
            "电影/华语电影",
        )
        # 即使 MP 目录配置为空，纪录片/综艺/儿童也不得被强行前置 /电视剧/
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "纪录片", "/影视资源", mp_dirs=[], existing_paths=existing),
            "纪录片",
        )
        self.assertEqual(
            core_mp_adapter.resolve_media_subpath("tv", "儿童", "/影视资源", mp_dirs=[], existing_paths=existing),
            "儿童",
        )

    def test_v0810_recompute_single_work_and_all_without_115_scan(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                cfg = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, u115_library_roots=["/影视资源"])
                )
                adapter = core_mp_adapter.MPNativeAdapter(
                    rule_groups_fn=lambda: VPS_EQUIVALENT_RULE_GROUPS,
                    recognize_fn=fake_recognize,
                    priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                )

                # 先写入一条含旧路径的筛选缓存（模拟规则/路径修复前的历史缓存）
                job = plugin.core_jobs.create_job(store, "package_screen", now=10)
                cached_items = [
                    {
                        "object_id": "rc-1", "provider_id": "rc-1", "pickcode": "pkrc1", "sha1": "1" * 40,
                        "size": 10_000, "name": "Alpha.2024.2160p.REMUX.CHS.mkv",
                        "source_path": "/测试待处理/Alpha.2024.2160p.REMUX.CHS.mkv",
                        "work_key": "movie:1001", "media_type": "movie", "tmdb_id": "1001",
                        "title": "Alpha", "year": 2024, "decision": "ADD",
                        "target": {"target_path": "/旧错误路径/Alpha.mkv"}, "existing": None,
                    },
                    {
                        "object_id": "rc-2", "provider_id": "rc-2", "pickcode": "pkrc2", "sha1": "2" * 40,
                        "size": 8_000, "name": "Beta.2023.WEB-DL.mkv",
                        "source_path": "/测试待处理/Beta.2023.WEB-DL.mkv",
                        "work_key": "movie:1002", "media_type": "movie", "tmdb_id": "1002",
                        "title": "Beta", "year": 2023, "decision": "KEEP_IN_PACKAGE",
                        "keep_reason_code": "missing_unmatched", "target": None, "existing": None,
                    },
                ]
                plugin.core_jobs.finish_job(
                    store, job["job_id"], status="done", phase="done", progress={},
                    result={"schema": "core-screening:v1", "scan": {"scanned_dirs": 5, "video_files": 2}, "summary": {"total": 2, "add": 1, "keep_in_package": 1}, "items": cached_items},
                    now=20,
                )
                # 为 rc-2 预置永久探测缓存（2160p + HEVC + 内封中字）
                plugin.core_probe.save_cached_probe(
                    store, sha1="2" * 40, pickcode="pkrc2",
                    source_path="/测试待处理/Beta.2023.WEB-DL.mkv",
                    probe={
                        "width": 3840, "height": 2160, "resolution": 2160, "resolution_label": "4K/2160p",
                        "codec": "hevc", "codec_tag": "x265", "dolby_vision": False, "hdr": True,
                        "has_chinese_sub": True, "subtitle_langs": ["chi"],
                        "synthesized_tags": "2160p x265 HDR 中字 CHS",
                    },
                )

                # 1. 单作品极速重算 rc-2：仅重算 rc-2（自动应用永久探测缓存升为 ADD），rc-1 保持原样未动
                part = plugin.core_probe.recompute_cached_screening(
                    store, cfg, adapter, source_paths=["/测试待处理/Beta.2023.WEB-DL.mkv"], recompute_all=False,
                )
                self.assertEqual(part["mode"], "partial")
                self.assertEqual(part["recomputed"], 1)
                part_map = {r["object_id"]: r for r in part["result"]["items"]}
                self.assertEqual(part_map["rc-2"]["decision"], "ADD")
                self.assertEqual(part_map["rc-1"]["target"]["target_path"], "/旧错误路径/Alpha.mkv")

                # 2. 免扫 115 全局重算 all=True：rc-1 与 rc-2 均刷新为最新目标路径，且保留 scan 统计与探测缓存
                full = plugin.core_probe.recompute_cached_screening(
                    store, cfg, adapter, recompute_all=True,
                )
                self.assertEqual(full["mode"], "all")
                self.assertEqual(full["recomputed"], 2)
                full_map = {r["object_id"]: r for r in full["result"]["items"]}
                self.assertIn("/影视资源/电影/", full_map["rc-1"]["target"]["target_path"])
                self.assertEqual(full_map["rc-2"]["decision"], "ADD")
                self.assertEqual(full["result"]["scan"]["scanned_dirs"], 5)
            finally:
                store.stop()
