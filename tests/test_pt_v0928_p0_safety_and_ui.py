import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
core_config = plugin.core_config
core_executor = plugin.core_executor
core_ledger = plugin.core_ledger
qb = plugin.qb
ROOT = Path(__file__).parents[1]
NOW = 1797100000000


class PtV0928P0SafetyAndUiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.strm_root = self.root / "strm"
        self.strm_root.mkdir(parents=True, exist_ok=True)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(self.strm_root),
            "strm_helper_origin": "http://127.0.0.1:3000",
        })

    def test_1_tv_replacement_requires_every_episode_matched(self):
        ih = "1" * 40
        pid = f"pt:qb:{ih}"
        s1_strm = self.strm_root / "剧集" / "测试剧 (2024)" / "Season 1" / "测试剧 - S01E01.strm"
        s1_strm.parent.mkdir(parents=True, exist_ok=True)
        s1_strm.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc1111111111", encoding="utf-8")
        f1 = self.root / "Show.S01E01.mkv"
        f2 = self.root / "Show.S01E02.mkv"
        f1.write_bytes(b"A" * 64)
        f2.write_bytes(b"B" * 64)
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            qb.observe(db, "qb", ih, {
                "name": "Show.S01", "state": "uploading", "total_size": 128,
                "size": 128, "completed": 128, "amount_left": 0,
            }, (
                qb.TorrentFile("id:0", f1.name, str(f1), 64, True, True),
                qb.TorrentFile("id:1", f2.name, str(f2), 64, True, True),
            ), NOW)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, created_at, updated_at
                ) VALUES (?, 'tv:88001', 'tv', '88001', '测试剧', '2024', 'qb', ?, ?, 'FAILED', ?, ?)
                """, (pid, ih, tid, NOW, NOW),
            )
            for idx, (fp, ep) in enumerate(((f1, 1), (f2, 2))):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                        upload_status, verify_status, verify_detail_json, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 64, 'PENDING', 'FAILED', '{}', 'FAILED', ?)
                    """,
                    (pid, tid, f"id:{idx}", str(fp), f"/影视资源/剧集/测试剧 (2024)/Season 1/S01E{ep:02d}.1080p.mkv", NOW),
                )
            # 仅 S01E01 有新版洗版记录，S01E02 没有
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, size, cloud_path, strm_path, strm_status, updated_at
                ) VALUES ('tv:88001:S01E01', 'tv', '88001', '测试剧', 2024, 1, 1,
                          'o1', 'p1', 'pc1111111111', 256,
                          '/影视资源/剧集/测试剧 (2024)/Season 1/测试剧 - S01E01.2160p.mkv', ?, 'present', ?)
                """, (str(s1_strm), NOW),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        self.assertFalse(ev["replacement_evidence"]["matched"])
        self.assertFalse(ev["eligible"])

    def test_2_local_fast_no_substring_match_and_no_forged_cloud_flags(self):
        # 构造干扰影片 "There Will Be Blood (2007)"，绝不能被短片名 "Her (2013)" 子串误匹配
        other = self.strm_root / "电影" / "There Will Be Blood (2007)" / "There Will Be Blood (2007).strm"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc2222222222", encoding="utf-8")

        task = {"media_type": "movie", "tmdb_id": "152601", "title": "Her", "year": "2013", "info_hash": "2" * 40}
        frow = {"local_src_path": "/dl/Her.2013.1080p.mkv", "upload_status": "PENDING", "size": 100}
        vr = pt_verifier.verify_pipeline_file_local_fast(
            self.store, task, frow, library_roots=["/影视资源"], strm_root=str(self.strm_root),
        )
        self.assertEqual(vr["strm_path"], "")
        self.assertFalse(vr["detail"]["cloud_exists"])
        self.assertFalse(vr["detail"]["size_ok"])
        self.assertFalse(vr["detail"]["sha1_ok"])

        # 即便上传日志 SUCCESS，local_fast 也不得伪造 cloud_exists/size_ok/sha1_ok
        frow2 = {"local_src_path": "/dl/Her.2013.1080p.mkv", "upload_status": "SUCCESS", "size": 100}
        vr2 = pt_verifier.verify_pipeline_file_local_fast(
            self.store, task, frow2, library_roots=["/影视资源"], strm_root=str(self.strm_root),
        )
        self.assertEqual(vr2["verify_status"], "VERIFIED")
        self.assertFalse(vr2["detail"]["cloud_exists"])
        self.assertFalse(vr2["detail"]["size_ok"])
        self.assertFalse(vr2["detail"]["sha1_ok"])

    def test_3_verify_freshness_and_cleanup_delay_shared_hardlink_qb_first(self):
        ih1 = "3" * 40
        ih2 = "4" * 40
        pid1 = f"pt:qb:{ih1}"
        src = self.root / "Shared.Movie.2024.mkv"
        src.write_bytes(b"S" * 128)
        unrelated = self.root / "unrelated_copy.mkv"
        unrelated.write_bytes(b"U" * 128)
        hl_dir = self.root / "link" / "Shared.Movie"
        hl_dir.mkdir(parents=True, exist_ok=True)
        hl = hl_dir / "Shared.Movie.2024.mkv"
        os.link(src, hl)

        # _discover_hardlink_targets 必须拒绝非硬链的 unrelated 文件
        discovered = pt_cleanup._discover_hardlink_targets(str(src), str(unrelated))
        self.assertNotIn(str(unrelated), discovered)
        discovered_hl = pt_cleanup._discover_hardlink_targets(str(src), str(hl))
        self.assertIn(str(hl), discovered_hl)

        detail = {
            "mode": "strict", "cloud_exists": True, "size_ok": True,
            "sha1_ok": True, "sha1_mode": "size_fallback",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
            "ffprobe": {"checked": False, "ok": False},
            "metadata": {"ok": False},
        }
        with self.store.write() as db:
            qb.observe(db, "qb", ih1, {
                "name": src.name, "state": "uploading", "total_size": 128,
                "size": 128, "completed": 128, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 128, True, True),), NOW)
            tid1 = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih1,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid1,))
            # 另一个未删除种子引用同一 local_src_path
            qb.observe(db, "qb", ih2, {
                "name": src.name, "state": "uploading", "total_size": 128,
                "size": 128, "completed": 128, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 128, True, True),), NOW)
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, seeding_time_sec,
                    verified_at, created_at, updated_at
                ) VALUES (?, 'movie:500', 'movie', '500', 'Shared Movie', '2024',
                          'qb', ?, ?, 'VERIFIED', 700000, ?, ?, ?)
                """, (pid1, ih1, tid1, NOW - 5 * 60 * 1000, NOW - 10 * 60 * 1000, NOW - 5 * 60 * 1000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, size, cloud_size, upload_status, verify_status,
                    verify_detail_json, strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, ?, '/影视资源/电影/Shared.mkv', 128, 128,
                          'SUCCESS', 'VERIFIED', ?, 1, 0, 0, 'VERIFIED', ?)
                """, (pid1, tid1, str(src), str(hl), json.dumps(detail), NOW - 10 * 86400 * 1000),
            )

        # 1) 跨种子共享 + 延迟清理 + 可选 ffprobe/metadata 门禁
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "after_seed",
            "min_seed_hours": 1,
            "delay_cleanup_minutes": 30,
            "require_ffprobe_for_cleanup": True,
            "require_metadata_for_cleanup": True,
        })
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid1, phase="full", now=NOW)
        gates = {g["key"]: g["passed"] for g in ev["gates"]}
        self.assertFalse(gates["no_cross_torrent_shared_files"])
        self.assertFalse(gates["cleanup_delay_elapsed"])
        self.assertFalse(gates["ffprobe_passed"])
        self.assertFalse(gates["metadata_saved"])

        # 2) 验证 verified_at 过期后不再终身跳过复核
        calls = []
        def fake_lookup(p):
            calls.append(p)
            return {"exists": True, "file_id": "f1", "pickcode": "pc1", "size": 128, "sha1": ""}

        pt_verifier.verify_pipeline_task(
            self.store, pid1, local_fast=False, enable_ffprobe=False,
            cloud_lookup=fake_lookup, sync_ledger=False,
            now=NOW + 10 * 86400 * 1000, max_verify_age_seconds=86400,
        )
        self.assertEqual(len(calls), 1)

        # 3) phase=full 必须先成功删种再删硬链：qB 删种失败时硬链完好无损
        strm_file = self.strm_root / "p0_test.strm"
        strm_file.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc1", encoding="utf-8")
        strict_detail = {**detail, "sha1_mode": "strict_sha1", "sha1_ok": True, "ffprobe": {"checked": True, "ok": True}}
        with self.store.write() as db:
            db.execute("DELETE FROM task_files WHERE task_id IN (SELECT id FROM torrent_tasks WHERE info_hash=?)", (ih2,))
            db.execute("UPDATE torrent_tasks SET status='MISSING' WHERE info_hash=?", (ih2,))
            db.execute("UPDATE pt_pipeline_files SET strm_path=?, cloud_pickcode='pc1', local_sha1='abc', cloud_sha1='abc', verify_status='VERIFIED', verify_detail_json=?, strm_ok=1, ffprobe_ok=1, meta_ok=1 WHERE pipeline_id=?", (str(strm_file), json.dumps(strict_detail), pid1))
            db.execute("UPDATE pt_pipeline_tasks SET verified_at=? WHERE pipeline_id=?", (NOW - 120 * 60 * 1000, pid1))
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "after_verified",
            "require_ffprobe_for_cleanup": False,
            "require_metadata_for_cleanup": False,
        })

        def failing_deleter(_dl, _ih, _df):
            raise RuntimeError("qb offline")

        with self.assertRaises(RuntimeError):
            pt_cleanup.execute_cleanup(
                self.store, phase="full", dry_run=False, confirmed=True,
                pipeline_ids=[pid1], qb_deleter=failing_deleter, now=NOW,
            )
        self.assertTrue(hl.exists(), "qB 删种失败时绝不能先删除整理目录硬链")

    def test_4_core_executor_strm_cleanup_safety_move_compensate_and_intent_log(self):
        # 1) cleanup_local_strm_artifacts 空 local_strm_root 直接拒绝；递归检查子目录防误删剧集根目录
        show_root = self.strm_root / "TV" / "MyShow"
        season1 = show_root / "Season 1"
        season1.mkdir(parents=True, exist_ok=True)
        root_strm = show_root / "temp.strm"
        root_strm.write_text("x", encoding="utf-8")
        tvshow_nfo = show_root / "tvshow.nfo"
        tvshow_nfo.write_text("<tvshow/>", encoding="utf-8")
        ep1 = season1 / "MyShow - S01E01.strm"
        ep1.write_text("y", encoding="utf-8")

        self.assertEqual(core_executor.cleanup_local_strm_artifacts(str(root_strm), ""), [])
        self.assertTrue(root_strm.exists())
        core_executor.cleanup_local_strm_artifacts(str(root_strm), str(self.strm_root))
        self.assertFalse(root_strm.exists())
        self.assertTrue(tvshow_nfo.exists(), "子目录仍有剧集 .strm 时不得删除剧集根目录 tvshow.nfo")

        # 2) move_and_rename 拆步重命名失败时触发补偿移回原父目录
        moves = []
        class FakeClient:
            def get_item_strict(self, path):
                p = str(path)
                if p == "/pkg/old.mkv":
                    return SimpleNamespace(fileid="100", name="old.mkv", pickcode="pc1", size=10)
                if p == "/pkg":
                    return SimpleNamespace(fileid="10", name="pkg")
                if p == "/lib/Movie":
                    return SimpleNamespace(fileid="20", name="Movie")
                return None

            def _request_api(self, method, endpoint, **kwargs):
                moves.append(kwargs.get("data"))
                return {"state": True}

            def rename(self, item, new_name):
                return False

        adapter = core_executor.MPStorageAdapter("u115")
        adapter._pace = lambda: None
        adapter._get_client = lambda probe_path="": FakeClient()
        adapter.ensure_dir = lambda p: SimpleNamespace(fileid="20", name="Movie")
        with self.assertRaises(RuntimeError) as ctx:
            adapter.move_and_rename("/pkg/old.mkv", "/lib/Movie/new.mkv")
        self.assertIn("intermediate=/lib/Movie/old.mkv", str(ctx.exception))
        self.assertIn("compensate=moved_back", str(ctx.exception))
        self.assertEqual(moves, [{"file_ids": 100, "to_cid": 20}, {"file_ids": 100, "to_cid": 10}])

        # 3) intent log：中断遗留的 pending_move 可被 list_interrupted_execution_steps 识别
        with self.store.write() as db:
            core_executor._ensure_tables(db)
            db.execute(
                """
                INSERT INTO core_execution_runs(
                    run_id, mode, status, total_steps, done_steps, failed_steps,
                    rolled_back_steps, real_115_writes, created_at, updated_at
                ) VALUES ('run-crash', 'live', 'running', 1, 0, 0, 0, 0, ?, ?)
                """, (NOW, NOW),
            )
            db.execute(
                """
                INSERT INTO core_execution_steps(
                    run_id, step_order, object_id, work_key, decision, status,
                    source_path, target_path, staging_path, old_cloud_path,
                    strm_path, scraped, error, old_ledger_json, new_ledger_json,
                    old_strm_path, old_strm_content, updated_at
                ) VALUES ('run-crash', 1, 'o1', 'movie:1', 'ADD', 'pending_move',
                          '/pkg/a.mkv', '/lib/a.mkv', '', '', '', 0, '', '', '', '', '', ?)
                """, (NOW,),
            )
        interrupted = core_executor.list_interrupted_execution_steps(self.store)
        self.assertEqual(len(interrupted), 1)
        self.assertEqual(interrupted[0]["run_id"], "run-crash")

    def test_5_frontend_d1_to_d5_contracts(self):
        fb = (ROOT / "plugins.v3/pt115orchestrator/src/Feedback.vue").read_text(encoding="utf-8")
        self.assertIn("type: String", fb)
        self.assertIn("text: String", fb)
        self.assertIn("error: String", fb)
        self.assertIn("notice: String", fb)

        cfg = (ROOT / "plugins.v3/pt115orchestrator/src/CoreConfigTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("import Feedback from './Feedback.vue'", cfg)
        self.assertIn("const loaded = ref(false)", cfg)
        self.assertIn(":disabled=\"saving || !loaded\"", cfg)

        scr = (ROOT / "plugins.v3/pt115orchestrator/src/CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("function stopScreenPolling()", scr)
        self.assertIn("function stopExecPolling()", scr)
        self.assertIn("function stopBatchProbePolling()", scr)
        self.assertIn("onUnmounted(stopAllPolling)", scr)

        sites = (ROOT / "plugins.v3/pt115orchestrator/src/PtSitesTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("{ ...cfg,", sites)

        clean = (ROOT / "plugins.v3/pt115orchestrator/src/PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("error.value = `「${item.title}」核验失败", clean)


if __name__ == "__main__":
    unittest.main()
