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
