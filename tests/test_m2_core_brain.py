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
                self.assertEqual(screened["summary"], {"total": 6, "add": 1, "upgrade": 1, "keep_in_package": 4})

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

                # 异常任务应持久化 failed 状态与明确错误原因
                with patch.object(core_ledger, "scan_115_roots_live", side_effect=RuntimeError("115 授权已过期")):
                    fail_job = instance.run_core_screen({})
                    done_fail = _wait_done(fail_job["job_id"])
                    self.assertEqual(done_fail["status"], "failed")
                    self.assertIn("115 授权已过期", done_fail["error"])

                with self.assertRaises(plugin.HTTPException) as ctx404:
                    instance.read_core_job("nonexistent-job-id")
                self.assertEqual(ctx404.exception.status_code, 404)
            finally:
                instance.stop_service()
