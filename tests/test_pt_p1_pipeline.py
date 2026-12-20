import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb
moviepilot = plugin.moviepilot


class FakeQbReader:
    def __init__(self, torrents, files_map=None):
        self._torrents = torrents
        self._files_map = files_map or {}

    def torrents(self, hashes):
        return [self._torrents[h] for h in hashes if h in self._torrents]

    def all_torrents(self):
        return list(self._torrents.values())

    def files(self, info_hash):
        return self._files_map.get(info_hash, [])


class PhaseP1PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = plugin.Store(Path(self.tmp.name) / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_schema_v31_and_default_config(self):
        with self.store.read() as db:
            ver = db.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, len(plugin.store.MIGRATIONS))
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            for expected in (
                "pt_pipeline_config",
                "pt_pipeline_tasks",
                "pt_pipeline_files",
                "pt_cleanup_runs",
                "pt_batch_queue",
            ):
                self.assertIn(expected, tables)

        cfg = pt_pipeline.load_pt_config(self.store)
        self.assertFalse(cfg.cleanup_enabled)
        self.assertTrue(cfg.cleanup_dry_run)
        self.assertFalse(cfg.schedule_enabled)
        self.assertTrue(cfg.schedule_paused)
        self.assertEqual(cfg.min_seed_hours, 168.0)
        self.assertEqual(cfg.seed_buffer_hours, 0.0)
        self.assertEqual(cfg.min_free_disk_gb, 150.0)
        self.assertEqual(cfg.max_concurrent_downloads, 5)
        self.assertEqual(cfg.max_inflight_tasks, 10)

        saved = pt_pipeline.save_pt_config(self.store, {
            "min_seed_hours": 120,
            "site_seed_rules": {"M-Team": {"min_seed_hours": 168, "min_ratio": 1.2}},
        })
        self.assertEqual(saved.min_seed_hours, 120.0)
        self.assertEqual(saved.site_seed_rules["M-Team"]["min_ratio"], 1.2)
        self.assertEqual(pt_pipeline.load_pt_config(self.store).min_seed_hours, 120.0)

    def test_qb_extended_metrics_and_full_seeding_poll(self):
        h1 = "1" * 40
        h2 = "2" * 40
        torrents = {
            h1: {
                "hash": h1,
                "name": "Movie.A.2024.2160p.mkv",
                "state": "uploading",
                "size": 10_000_000_000,
                "downloaded": 10_000_000_000,
                "uploaded": 25_000_000_000,
                "ratio": 2.5,
                "seeding_time": 720000,
                "time_active": 725000,
                "tracker": "https://tracker.m-team.cc/announce.php?passkey=SECRET_DO_NOT_STORE",
                "tags": "PT,4K",
                "category": "movies",
                "save_path": "/downloads/movies",
                "content_path": "/downloads/movies/Movie.A.2024.2160p.mkv",
            },
            h2: {
                "hash": h2,
                "name": "Movie.B.2024.1080p.mkv",
                "state": "stalledUP",
                "size": 5_000_000_000,
                "downloaded": 5_000_000_000,
                "uploaded": 2_500_000_000,
                "ratio": 0.5,
                "seeding_time": 36000,
                "time_active": 37000,
                "tracker": "https://hdsky.me/announce.php?passkey=HIDDEN",
                "tags": "PT",
                "category": "movies",
                "save_path": "/downloads/movies",
                "content_path": "/downloads/movies/Movie.B.2024.1080p.mkv",
            },
        }
        files_map = {
            h1: [{"index": 0, "name": "Movie.A.2024.2160p.mkv", "size": 10_000_000_000, "priority": 1, "progress": 1}],
            h2: [{"index": 0, "name": "Movie.B.2024.1080p.mkv", "size": 5_000_000_000, "priority": 1, "progress": 1}],
        }
        reader = FakeQbReader(torrents, files_map)
        qb.poll(
            self.store,
            "qb-main",
            plugin.Settings(),
            1796864410000,
            Event(),
            reader_factory=lambda _name: reader,
            include_all_torrents=True,
        )
        with self.store.read() as db:
            rows = {
                r["info_hash"]: dict(r)
                for r in db.execute("SELECT * FROM torrent_tasks")
            }
        self.assertEqual(set(rows), {h1, h2})
        self.assertEqual(rows[h1]["uploaded_bytes"], 25_000_000_000)
        self.assertAlmostEqual(rows[h1]["ratio"], 2.5)
        self.assertEqual(rows[h1]["seeding_time_sec"], 720000)
        # 确保不包含 passkey
        self.assertEqual(rows[h1]["tracker_host"], "tracker.m-team.cc")
        self.assertNotIn("SECRET", rows[h1]["tracker_host"])
        self.assertEqual(rows[h1]["tags"], "PT,4K")
        self.assertEqual(rows[h1]["category"], "movies")

    def test_pipeline_sync_site_stats_and_retry(self):
        h_ok = "a" * 40
        h_fail = "b" * 40
        now = 1796864410000
        with self.store.write() as db:
            # 普通种 downloadvolumefactor=1 保留 raw_volume_factor=1.0
            moviepilot.record(db, "download:101", {
                "kind": "download", "history_id": 101, "observed_at": now - 50000,
                "occurred_at": now - 50000, "downloader": "qb-main", "info_hash": h_ok,
                "site_name": "M-Team", "title": "测试电影A", "year": "2024",
                "tmdb_id": 10001, "media_type": "movie",
                "raw_volume_factor": 1.0,
                "src": "/downloads/MovieA.mkv",
            }, "event")
            moviepilot.record(db, "transfer:201", {
                "kind": "transfer", "history_id": 201, "observed_at": now - 30000,
                "occurred_at": now - 30000, "downloader": "qb-main", "info_hash": h_ok,
                "src": "/downloads/MovieA.mkv", "dest": "/media/电影/测试电影A.mkv",
                "success": True, "transfer_mode": "link",
            }, "event")
            qb.observe(db, "qb-main", h_ok, {
                "name": "MovieA.mkv", "state": "uploading",
                "size": 10_000_000_000, "downloaded": 10_000_000_000,
                "uploaded": 20_000_000_000, "ratio": 2.0,
                "seeding_time": 612000, "tracker": "https://tracker.m-team.cc/announce",
            }, (
                qb.TorrentFile("id:0", "MovieA.mkv", "/downloads/MovieA.mkv", 10_000_000_000, True, True),
            ), now - 20000)

            # 失败任务
            moviepilot.record(db, "download:102", {
                "kind": "download", "history_id": 102, "observed_at": now - 40000,
                "occurred_at": now - 40000, "downloader": "qb-main", "info_hash": h_fail,
                "site_name": "HDSky", "title": "失败电影B", "year": "2025",
                "tmdb_id": 10002, "media_type": "movie",
                "multiplier_ppm": 0, "raw_volume_factor": 0.0,
                "src": "/downloads/MovieB.mkv",
            }, "event")
            moviepilot.record(db, "transfer:202", {
                "kind": "transfer", "history_id": 202, "observed_at": now - 25000,
                "occurred_at": now - 25000, "downloader": "qb-main", "info_hash": h_fail,
                "src": "/downloads/MovieB.mkv", "dest": "/media/电影/失败电影B.mkv",
                "success": False, "transfer_mode": "copy",
            }, "event")
            qb.observe(db, "qb-main", h_fail, {
                "name": "MovieB.mkv", "state": "stalledUP",
                "size": 4_000_000_000, "downloaded": 4_000_000_000,
                "uploaded": 4_000_000_000, "ratio": 1.0,
                "seeding_time": 7200, "tracker": "https://hdsky.me/announce",
            }, (
                qb.TorrentFile("id:0", "MovieB.mkv", "/downloads/MovieB.mkv", 4_000_000_000, True, True),
            ), now - 15000)

        res = pt_pipeline.sync_pipeline_state(self.store, now=now)
        self.assertEqual(res["synced_tasks"], 2)
        self.assertEqual(res["synced_files"], 2)

        tasks_page = pt_pipeline.list_pipeline_tasks(self.store)
        by_hash = {item["info_hash"]: item for item in tasks_page["items"]}
        self.assertEqual(by_hash[h_ok]["state"], "TRANSFERRED")
        self.assertEqual(by_hash[h_ok]["transfer_mode"], "link")
        self.assertEqual(by_hash[h_fail]["state"], "FAILED")

        stats = pt_pipeline.get_site_contribution_stats(self.store)
        self.assertEqual(stats["summary"]["site_count"], 2)
        self.assertEqual(stats["summary"]["task_count"], 2)
        # 普通种 1x 计入 10GB，Free 种计入 0
        self.assertEqual(stats["summary"]["estimated_pt_usage_bytes"], 10_000_000_000)
        self.assertEqual(stats["summary"]["free_download_bytes"], 4_000_000_000)
        self.assertEqual(stats["summary"]["uploaded_bytes"], 24_000_000_000)

        failed = pt_pipeline.list_failed_tasks(self.store)
        self.assertEqual(failed["total"], 1)
        self.assertEqual(failed["items"][0]["info_hash"], h_fail)

        retried = pt_pipeline.retry_pipeline_task(self.store, failed["items"][0]["pipeline_id"], now=now + 1000)
        self.assertEqual(retried["task"]["state"], "DOWNLOADED")
        self.assertEqual(retried["task"]["retry_count"], 1)
        self.assertEqual(pt_pipeline.list_failed_tasks(self.store)["total"], 0)

    def test_plugin_pt_endpoints(self):
        ep_dir = Path(self.tmp.name) / "ep"
        ep_dir.mkdir(parents=True, exist_ok=True)
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = ep_dir
        self.addCleanup(instance.stop_service)
        cfg_res = instance.read_pt_config()
        self.assertIn("config", cfg_res)
        saved = instance.write_pt_config({"min_seed_hours": 180})
        self.assertEqual(saved["config"]["min_seed_hours"], 180.0)
        sync_res = instance.sync_pt_tasks()
        self.assertTrue(sync_res["synced"])
        stats = instance.read_pt_site_stats()
        self.assertIn("summary", stats)
        self.assertIn("sites", stats)


if __name__ == "__main__":
    unittest.main()
