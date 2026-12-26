from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core_loop_fixture import VPS_EQUIVALENT_CORE_CONFIG, evaluate_fixture_rule_group
from support import load_plugin

plugin, _ = load_plugin()
core_config = plugin.core_config
core_mp_adapter = plugin.core_mp_adapter
core_ledger = plugin.core_ledger
core_executor = plugin.core_executor


def fake_recognize(path: str) -> dict | None:
    name = Path(path).name
    if "Alpha" in name:
        return {"media_type": "movie", "tmdb_id": "1001", "title": "Alpha", "year": 2024, "category": "电影/外语电影"}
    if "Gamma" in name:
        return {"media_type": "tv", "tmdb_id": "2001", "title": "Gamma", "year": 2025, "season": 1, "episode": 2, "category": "电视剧/国产剧"}
    return None


class M3CoreExecutorTests(unittest.TestCase):
    def test_p115_strm_url_formats_match_p115strmhelper(self):
        u1 = core_executor.build_p115_strm_url("http://127.0.0.1:3000/", "abc12345678901234", "Movie (2024).mkv", url_format="pickcode")
        self.assertEqual(u1, "http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=abc12345678901234")
        u2 = core_executor.build_p115_strm_url("http://127.0.0.1:3000", "abc12345678901234", "电影 2024.mkv", url_format="pickname")
        self.assertIn("?pickcode=abc12345678901234&file_name=", u2)
        self.assertNotIn(" ", u2)

    def test_full_add_upgrade_scrape_ledger_and_reverse_rollback_across_restart(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            cfg = core_config.CoreLoopConfig.load(dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root)))
            scraped_calls: list[str] = []

            adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=fake_recognize,
                priority_fn=lambda name, rule_group, size=0, mediainfo=None: evaluate_fixture_rule_group(name, rule_group),
                scrape_fn=lambda p, rec: (scraped_calls.append(p) or {"scraped": True, "path": p}),
            )

            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                old_alpha_path = "/测试媒体库/电影/Alpha (2024)/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv"
                pkg_alpha_path = "/测试待处理/大包01/Alpha.2024.2160p.REMUX.CHS.HEVC.mkv"
                pkg_gamma_path = "/测试待处理/大包01/Gamma.S01E02.2160p.WEB-DL.CHS.HEVC.mkv"

                # 1. 初始化账本（Alpha P7 在库）
                core_ledger.sync_library_ledger(
                    store,
                    [{
                        "id": "lib-1", "provider_id": "plib1", "kind": "file",
                        "path": old_alpha_path, "size": 5000, "sha1": "a" * 40, "pickcode": "pkoldalpha0000001",
                    }],
                    cfg,
                    adapter,
                    now=100,
                )

                # 2. 筛选大包：Alpha -> UPGRADE (P7 -> P1)，Gamma -> ADD (P3)
                screened = core_ledger.screen_package_files(
                    store,
                    [
                        {"id": "pkg-1", "provider_id": "ppkg1", "kind": "file", "path": pkg_alpha_path, "size": 15000, "sha1": "1" * 40, "pickcode": "pknewalpha0000001"},
                        {"id": "pkg-2", "provider_id": "ppkg2", "kind": "file", "path": pkg_gamma_path, "size": 4000, "sha1": "2" * 40, "pickcode": "pknewgamma0000002"},
                    ],
                    cfg,
                    adapter,
                )
                tasks = [t for t in screened["items"] if t["decision"] in ("ADD", "UPGRADE")]
                self.assertEqual(len(tasks), 2)

                # 3. 拒绝未开启开关时的真实写入请求（硬安全门禁）
                with self.assertRaises(PermissionError):
                    core_executor.execute_core_tasks(store, tasks, cfg, adapter, dry_run=False)

                # 4. 沙箱模拟（dry_run=True）严格零磁盘写入、零真实刮削、不污染真实账本
                sandbox_dry = core_executor.SandboxCloudStorage({
                    old_alpha_path: {"path": old_alpha_path, "pickcode": "pkoldalpha0000001"},
                    pkg_alpha_path: {"path": pkg_alpha_path, "pickcode": "pknewalpha0000001"},
                    pkg_gamma_path: {"path": pkg_gamma_path, "pickcode": "pknewgamma0000002"},
                })
                dry_res = core_executor.execute_core_tasks(store, tasks, cfg, adapter, storage=sandbox_dry, dry_run=True, now=190)
                self.assertEqual(dry_res["status"], "completed")
                self.assertEqual(dry_res["mode"], "dry_run")
                self.assertEqual(dry_res["real_115_writes"], 0)
                self.assertEqual(len(scraped_calls), 0)
                self.assertEqual(list(strm_root.rglob("*")), [])
                ledger_after_dry = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
                self.assertEqual(ledger_after_dry["movie:1001"]["priority_label"], "P7")
                self.assertNotIn("tv:2001:S01E02", ledger_after_dry)

                # 5. 开启真实写入开关后执行完整闭环（移动 + 暂存 + STRM + 刮削 + 账本）
                cfg_live = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=True)
                )

                class FakeLiveStorage(core_executor.SandboxCloudStorage):
                    is_real_storage = True

                sandbox = FakeLiveStorage({
                    old_alpha_path: {"path": old_alpha_path, "pickcode": "pkoldalpha0000001"},
                    pkg_alpha_path: {"path": pkg_alpha_path, "pickcode": "pknewalpha0000001"},
                    pkg_gamma_path: {"path": pkg_gamma_path, "pickcode": "pknewgamma0000002"},
                })
                res = core_executor.execute_core_tasks(store, tasks, cfg_live, adapter, storage=sandbox, dry_run=False, now=200)
                self.assertEqual(res["status"], "completed")
                self.assertEqual(res["mode"], "live")
                self.assertEqual(res["counts"]["done"], 2)
                self.assertEqual(len(scraped_calls), 2)

                # 验证洗版旧文件移入暂存区（未硬删）、新文件到位、本地 .strm 内容兼容 P115StrmHelper
                alpha_step = next(s for s in res["steps"] if s["work_key"] == "movie:1001")
                self.assertTrue(sandbox.exists(alpha_step["staging_path"]))
                self.assertFalse(sandbox.exists(old_alpha_path))
                self.assertTrue(sandbox.exists(alpha_step["target_path"]))
                alpha_strm = Path(alpha_step["strm_path"])
                self.assertTrue(alpha_strm.is_file())
                self.assertIn("redirect_url?pickcode=pknewalpha0000001", alpha_strm.read_text(encoding="utf-8"))

                # 模拟 MP 刮削生成的 .nfo / poster.jpg / .actors 残留文件
                alpha_nfo = alpha_strm.with_suffix(".nfo")
                alpha_nfo.write_text("<movie/>", encoding="utf-8")
                (alpha_strm.parent / "poster.jpg").write_bytes(b"jpg")
                actors_dir = alpha_strm.parent / ".actors"
                actors_dir.mkdir()
                (actors_dir / "actor.jpg").write_bytes(b"jpg")

                # 账本已更新为 Alpha P1 + Gamma P3
                ledger = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
                self.assertEqual(ledger["movie:1001"]["priority_label"], "P1")
                self.assertEqual(ledger["tv:2001:S01E02"]["priority_label"], "P3")

                # 6. 重启 SQLite 后执行一键逆序回滚，确认云端还原 + 本地 .strm/刮削残留/空目录全部清理
                store.stop()
                store = plugin.Store(db_path)
                store.start()

                runs = core_executor.list_execution_runs(store)
                self.assertEqual(len(runs), 2)
                rb = core_executor.rollback_execution_run(store, res["run_id"], storage=sandbox, config=cfg_live, now=300)
                self.assertEqual(rb["status"], "rolled_back")
                self.assertTrue(sandbox.exists(old_alpha_path))
                self.assertTrue(sandbox.exists(pkg_alpha_path))
                self.assertTrue(sandbox.exists(pkg_gamma_path))
                self.assertFalse(alpha_strm.exists())
                self.assertFalse(alpha_nfo.exists())
                self.assertFalse((alpha_strm.parent / "poster.jpg").exists())
                self.assertFalse(actors_dir.exists())
                self.assertFalse(alpha_strm.parent.exists())
                self.assertTrue(strm_root.exists())

                ledger_after = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
                self.assertEqual(ledger_after["movie:1001"]["priority_label"], "P7")
                self.assertNotIn("tv:2001:S01E02", ledger_after)
            finally:
                store.stop()

    def test_mid_step_scrape_failure_auto_rolls_back_atomically(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            cfg = core_config.CoreLoopConfig.load(dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root)))
            adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=fake_recognize,
                priority_fn=lambda name, rule_group, size=0, mediainfo=None: evaluate_fixture_rule_group(name, rule_group),
                scrape_fn=lambda p, rec: {"scraped": False, "error": "simulated_scrape_error"},
            )
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                old_alpha = "/测试媒体库/电影/Alpha (2024)/Alpha.2024.1080p.WEB-DL.CHS.H265.mkv"
                pkg_alpha = "/测试待处理/大包01/Alpha.2024.2160p.REMUX.CHS.HEVC.mkv"
                core_ledger.sync_library_ledger(
                    store,
                    [{"id": "lib-1", "provider_id": "plib1", "kind": "file", "path": old_alpha, "size": 5000, "sha1": "a" * 40, "pickcode": "pkoldalpha0000001"}],
                    cfg, adapter, now=100,
                )
                tasks = core_ledger.screen_package_files(
                    store,
                    [{"id": "pkg-1", "provider_id": "ppkg1", "kind": "file", "path": pkg_alpha, "size": 15000, "sha1": "1" * 40, "pickcode": "pknewalpha0000001"}],
                    cfg, adapter,
                )["items"]
                cfg_live = core_config.CoreLoopConfig.load(
                    dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=True)
                )

                class FakeLiveStorage(core_executor.SandboxCloudStorage):
                    is_real_storage = True

                sandbox = FakeLiveStorage({
                    old_alpha: {"path": old_alpha, "pickcode": "pkoldalpha0000001"},
                    pkg_alpha: {"path": pkg_alpha, "pickcode": "pknewalpha0000001"},
                })
                # v0.9.64 起 scrape_failed 降级保留 STRM 不回滚整项；此处用 STRM 写入异常验证原子逆序回滚不变量
                orig_write_strm = core_executor.write_local_strm

                def _fail_write_strm(*_a, **_kw):
                    raise OSError("simulated_strm_write_error")

                core_executor.write_local_strm = _fail_write_strm
                try:
                    res = core_executor.execute_core_tasks(store, tasks, cfg_live, adapter, storage=sandbox, dry_run=False, now=200)
                finally:
                    core_executor.write_local_strm = orig_write_strm
                self.assertEqual(res["status"], "rolled_back")
                self.assertEqual(res["counts"]["rolled_back"], 1)
                self.assertTrue(sandbox.exists(old_alpha))
                self.assertTrue(sandbox.exists(pkg_alpha))
                self.assertEqual(list(strm_root.rglob("*.strm")), [])
                ledger = {r["work_key"]: r for r in core_ledger.list_library_ledger(store)["items"]}
                self.assertEqual(ledger["movie:1001"]["priority_label"], "P7")
            finally:
                store.stop()

    def test_real_write_toggle_and_mp_storage_adapter_paced_move(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            cfg_off = core_config.CoreLoopConfig.load(dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=False))
            cfg_on = core_config.CoreLoopConfig.load(dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=True))
            seen_descriptions = []

            def priority_fn(name, rule_group, size=0, mediainfo=None, description=""):
                seen_descriptions.append(description)
                return evaluate_fixture_rule_group(f"{name} {description}", rule_group)

            adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=fake_recognize,
                priority_fn=priority_fn,
                scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock_scraping_chain"},
            )
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                src_path = "/测试待处理/大包01/Gamma.S01E02.2160p.WEB-DL.CHS.H265/Gamma.S01E02.mkv"
                screened = core_ledger.screen_package_files(
                    store,
                    [{"id": "pkg-g", "provider_id": "pg", "kind": "file", "path": src_path, "size": 4000, "sha1": "3" * 40, "pickcode": "pkgamma0000000002"}],
                    cfg_on, adapter,
                )["items"]
                self.assertEqual(screened[0]["decision"], "ADD")
                self.assertIn("Gamma.S01E02.2160p.WEB-DL.CHS.H265", seen_descriptions)

                class FakeLiveStorage(core_executor.SandboxCloudStorage):
                    is_real_storage = True

                live_storage = FakeLiveStorage({src_path: {"path": src_path, "pickcode": "pkgamma0000000002"}})
                with self.assertRaises(PermissionError):
                    core_executor.execute_core_tasks(store, screened, cfg_off, adapter, storage=live_storage, dry_run=False, now=100)

                res = core_executor.execute_core_tasks(store, screened, cfg_on, adapter, storage=live_storage, dry_run=False, now=200)
                self.assertEqual(res["mode"], "live")
                self.assertEqual(res["status"], "completed")
                self.assertEqual(res["real_115_writes"], 1)

                rb = core_executor.rollback_execution_run(store, res["run_id"], storage=live_storage, config=cfg_on, now=300)
                self.assertEqual(rb["status"], "rolled_back")
                self.assertEqual(rb["real_115_writes"], 1)
                self.assertTrue(live_storage.exists(src_path))
            finally:
                store.stop()

    def test_mp_storage_adapter_splits_u115_move_and_caches_dirs(self):
        class FakeItem:
            def __init__(self, fileid, path, name, kind="file", pickcode="pk1", size=123):
                self.fileid = str(fileid)
                self.path = str(path)
                self.name = name
                self.type = kind
                self.pickcode = pickcode
                self.size = size

        class FakeU115Client:
            def __init__(self):
                self.calls = []
                self.items = {
                    "/pkg/a.mkv": FakeItem(101, "/pkg/a.mkv", "a.mkv"),
                    "/lib": FakeItem(10, "/lib", "lib", kind="dir"),
                }

            def get_item_strict(self, path):
                p = str(path)
                self.calls.append(("get_item_strict", p))
                return self.items.get(p)

            def create_folder(self, parent, name):
                p = f"{parent.path.rstrip('/')}/{name}"
                self.calls.append(("create_folder", p))
                item = FakeItem(len(self.items) + 10, p, name, kind="dir")
                self.items[p] = item
                return item

            def _request_api(self, method, endpoint, retry_limit=0, data=None):
                self.calls.append((method, endpoint, data))
                src_item = self.items.pop("/pkg/a.mkv")
                self.items["/lib/movie/a.mkv"] = FakeItem(src_item.fileid, "/lib/movie/a.mkv", "a.mkv", size=src_item.size)
                return {"state": True}

            def rename(self, fileitem, new_name):
                self.calls.append(("rename", fileitem.fileid, new_name))
                moved = self.items.pop("/lib/movie/a.mkv")
                self.items[f"/lib/movie/{new_name}"] = FakeItem(moved.fileid, f"/lib/movie/{new_name}", new_name, size=moved.size)
                return True

        fake = FakeU115Client()
        storage = core_executor.MPStorageAdapter("u115-test", client=fake, min_interval_seconds=0.0)
        res = storage.move_and_rename("/pkg/a.mkv", "/lib/movie/Movie (2024).mkv")
        self.assertEqual(res["fileid"], "101")
        self.assertEqual(res["path"], "/lib/movie/Movie (2024).mkv")
        self.assertIn(("POST", "/open/ufile/move", {"file_ids": 101, "to_cid": 12}), fake.calls)
        self.assertIn(("rename", "101", "Movie (2024).mkv"), fake.calls)

    def test_v070_live_execution_writeback_and_duplicate_guard(self):
        with TemporaryDirectory() as directory:
            strm_root = Path(directory) / "strm"
            strm_root.mkdir()
            cfg_live = core_config.CoreLoopConfig.load(
                dict(VPS_EQUIVALENT_CORE_CONFIG, local_strm_root=str(strm_root), real_115_write_enabled=True)
            )
            adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=fake_recognize,
                priority_fn=lambda name, rule_group, size=0, mediainfo=None, description="": evaluate_fixture_rule_group(f"{name} {description}", rule_group),
                scrape_fn=lambda p, rec: {"scraped": True, "engine": "mock"},
            )
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                src_path = "/测试待处理/大包01/Alpha.2024.2160p.REMUX.CHS.HEVC.mkv"
                screened = core_ledger.screen_package_files(
                    store,
                    [{"id": "pkg-a", "provider_id": "pa", "kind": "file", "path": src_path, "size": 9000, "sha1": "1" * 40, "pickcode": "pkalpha0001"}],
                    cfg_live, adapter,
                )

                class FakeLiveStorage(core_executor.SandboxCloudStorage):
                    is_real_storage = True

                live_storage = FakeLiveStorage({src_path: {"path": src_path, "pickcode": "pkalpha0001"}})
                res = core_executor.execute_core_tasks(store, screened["items"], cfg_live, adapter, storage=live_storage, dry_run=False, now=100)
                self.assertEqual(res["status"], "completed")

                # 回写筛选结果：已执行条目标记 executed=True，summary.executed=1, summary.add=0
                enriched = core_executor.enrich_screening_with_executions(store, screened)
                self.assertEqual(enriched["summary"]["executed"], 1)
                self.assertEqual(enriched["summary"]["add"], 0)
                self.assertTrue(enriched["items"][0]["executed"])
                self.assertEqual(enriched["items"][0]["executed_run_id"], res["run_id"])

                # 回滚后自动恢复为未执行，允许重新勾选执行
                core_executor.rollback_execution_run(store, res["run_id"], storage=live_storage, config=cfg_live, now=200)
                enriched_after_rb = core_executor.enrich_screening_with_executions(store, screened)
                self.assertEqual(enriched_after_rb["summary"]["executed"], 0)
                self.assertEqual(enriched_after_rb["summary"]["add"], 1)
                self.assertFalse(enriched_after_rb["items"][0]["executed"])
            finally:
                store.stop()
