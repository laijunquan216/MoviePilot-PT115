from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
pt_cleanup = plugin.pt_cleanup
pt_scheduler = plugin.pt_scheduler
qb = plugin.qb


class PtV092UxAndFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_friendly_task_groups_4_steps_and_plain_qb_error_translation(self):
        now = 1796864410000
        missing_file = str(self.root / "already_deleted_movie.mkv")
        with self.store.write() as db:
            # 1. missingFiles 异常任务
            ih_err = "e" * 40
            qb.observe(db, "qb-main", ih_err, {"name": "已删文件电影", "state": "missingFiles", "size": 100, "downloaded": 100}, (), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih_err,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    torrent_task_id, site_name, state, last_error, created_at, updated_at
                ) VALUES (?, 'movie:1', 'movie', '1', '已删文件电影', 'qb-main', ?, ?, 'M-Team', 'FAILED', 'qBittorrent 任务状态异常 (ERROR)', ?, ?)
                """,
                (f"qb-main:{ih_err}", ih_err, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, 'FAILED', ?)
                """,
                (f"qb-main:{ih_err}", tid, missing_file, now),
            )
            # 2. 待核验任务
            ih_up = "d" * 40
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, state, created_at, updated_at
                ) VALUES (?, 'movie:2', 'movie', '2', '待核验电影', 'qb-main', ?, 'HDSky', 'UPLOADED', ?, ?)
                """,
                (f"qb-main:{ih_up}", ih_up, now, now),
            )

        res = pt_pipeline.list_pipeline_tasks(self.store)
        self.assertEqual(res["group_counts"]["all"], 2)
        self.assertEqual(res["group_counts"]["abnormal"], 1)
        self.assertEqual(res["group_counts"]["pending_verify"], 1)

        abnormal_only = pt_pipeline.list_pipeline_tasks(self.store, group="abnormal")
        self.assertEqual(abnormal_only["total"], 1)
        item = abnormal_only["items"][0]
        self.assertEqual(len(item["progress_steps"]), 4)
        self.assertIn("本地文件已不存在", item["friendly_error"])
        self.assertNotEqual(item["friendly_error"], "qBittorrent 任务状态异常 (ERROR)")

    def test_cleanup_plain_summary_and_quick_verify_action(self):
        now = 1796864410000
        ih = "f" * 40
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": "未核验片", "state": "uploading",
                "total_size": 100, "size": 100, "completed": 100, "amount_left": 0,
            }, (qb.TorrentFile("id:0", "a.mkv", "/dl/a.mkv", 100, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    torrent_task_id, site_name, state, seeding_time_sec, created_at, updated_at
                ) VALUES (?, 'movie:3', 'movie', '3', '未核验片', 'qb-main', ?, ?, 'M-Team', 'UPLOADED', 36000, ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                    upload_status, verify_status, state, updated_at
                ) VALUES (?, ?, 'id:0', '/dl/a.mkv', '/影视资源/电影/a.mkv', 100, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                """,
                (pid, tid, now),
            )
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="local_temp", now=now + 7_200_000)
        self.assertFalse(ev["eligible"])
        self.assertIn("云端存在性尚未确认", ev["summary_reason"])
        self.assertEqual(ev["quick_action"], "verify")

    def test_disk_path_detection_and_inflight_excludes_old_seeding_torrents(self):
        now = 1796864410000
        dl_dir = self.root / "real_downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)

        with self.store.write() as db:
            # 模拟 64 个历史保种老种子（seeding_time_sec=200000），状态仍停留在 DOWNLOADED/TRANSFERRED
            for i in range(64):
                ih = f"{i:040x}"
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                        site_name, save_path, state, seeding_time_sec, created_at, updated_at
                    ) VALUES (?, '', 'movie', '', ?, 'qb-main', ?, 'M-Team', ?, 'DOWNLOADED', 200000, ?, ?)
                    """,
                    (f"qb-main:{ih}", f"老保种-{i}", ih, str(dl_dir), now, now),
                )
            # 再加入 2 个真正活跃的下载/上传任务
            for idx, st in enumerate(("DOWNLOADING", "UPLOADING"), start=1):
                ih = f"ff{idx:038x}"
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                        site_name, save_path, state, seeding_time_sec, created_at, updated_at
                    ) VALUES (?, '', 'movie', '', ?, 'qb-main', ?, 'M-Team', ?, ?, 0, ?, ?)
                    """,
                    (f"qb-main:{ih}", f"活跃任务-{idx}", ih, str(dl_dir), st, now, now),
                )

        bp = pt_scheduler.get_backpressure_status(self.store, now=now)
        # 磁盘应检测 save_path 真实目录而非容器根分区 '/'
        self.assertEqual(bp["disk_monitor_path"], str(dl_dir))
        # 在途任务仅计 2 个活跃任务，绝不把 64 个老保种算进去！
        self.assertEqual(bp["active_downloads"], 1)
        self.assertEqual(bp["inflight_tasks"], 2)
        self.assertTrue(bp["inflight_ok"])


if __name__ == "__main__":
    unittest.main()
