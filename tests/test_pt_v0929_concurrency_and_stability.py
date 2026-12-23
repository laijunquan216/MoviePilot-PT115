from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from support import load_plugin


plugin, _ = load_plugin()
core_config = plugin.core_config
core_executor = plugin.core_executor
core_jobs = plugin.core_jobs
core_ledger = plugin.core_ledger
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb
NOW = 1797200000000


class PtV0929ConcurrencyAndStabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_core_jobs_cross_kind_mutex_cancel_and_zombie_interrupted(self):
        @contextmanager
        def write_factory():
            yield self.store

        mgr = core_jobs.CoreJobManager(
            write_store_factory=write_factory,
            read_store_factory=lambda: self.store,
            progress_interval=0.01,
        )
        started = threading.Event()
        release = threading.Event()

        def long_runner(report, cancel):
            started.set()
            while not release.is_set() and not cancel.is_set():
                cancel.wait(timeout=0.05)
            return {"ok": True}, {"message": "done"}

        j1 = mgr.submit("library_scan", long_runner)
        self.assertTrue(started.wait(timeout=2.0))
        try:
            # 跨类型互斥写任务必须抛出 JobConflictError (409)
            with self.assertRaises(core_jobs.JobConflictError) as ctx:
                mgr.submit("core_execute", long_runner)
            self.assertEqual(ctx.exception.active_kind, "library_scan")
            self.assertEqual(ctx.exception.active_job_id, j1["job_id"])

            # 支持按 job_id 取消
            cancelled = mgr.cancel_job(j1["job_id"])
            self.assertTrue(cancelled["stopped"])
            self.assertEqual(cancelled["job_id"], j1["job_id"])
        finally:
            release.set()
            mgr.stop(timeout=2.0)

        # 启动时自动将遗留 running 僵尸任务标记为 interrupted
        zombie = core_jobs.create_job(self.store, "core_execute", now=NOW)
        marked = core_jobs.mark_stale_running_jobs_interrupted(self.store, now=NOW + 1000)
        self.assertGreaterEqual(marked, 1)
        loaded = core_jobs.get_job(self.store, zombie["job_id"])
        self.assertEqual(loaded["status"], "interrupted")

    def test_2_disabled_plugin_rejects_write_apis(self):
        ep_dir = self.root / "disabled_ep"
        ep_dir.mkdir(parents=True, exist_ok=True)
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = ep_dir
        self.addCleanup(instance.stop_service)
        instance.init_plugin({"enabled": False})
        self.assertFalse(instance.get_state())

        # API 级禁用校验 + 写入存储禁用校验均返回 403
        with self.assertRaises(plugin.HTTPException) as ctx1:
            instance._require_enabled_api()
        self.assertEqual(ctx1.exception.status_code, 403)
        with self.assertRaises(plugin.HTTPException) as ctx2:
            instance.write_pt_config({"min_seed_hours": 10})
        self.assertEqual(ctx2.exception.status_code, 403)

    def test_3_strict_config_bool_and_null_parsing(self):
        # 禁止 bool("false") == True，禁止 null 静默把 min_seed_hours 变 0
        cfg = pt_pipeline.PtAutomationConfig.from_dict({
            "cleanup_enabled": "false",
            "cleanup_dry_run": "true",
            "auto_cleanup_enabled": "false",
            "min_seed_hours": None,
            "max_concurrent_downloads": None,
            "delay_cleanup_minutes": "",
        })
        self.assertFalse(cfg.cleanup_enabled)
        self.assertTrue(cfg.cleanup_dry_run)
        self.assertFalse(cfg.auto_cleanup_enabled)
        self.assertEqual(cfg.min_seed_hours, 168.0)
        self.assertEqual(cfg.max_concurrent_downloads, 5)
        self.assertEqual(cfg.delay_cleanup_minutes, 30)

        with self.assertRaises(ValueError):
            core_config.CoreLoopConfig.load({"real_115_write_enabled": "false"})

    def test_4_sync_preserves_manual_dismiss_and_tmdb_failure_does_not_prune_ledger(self):
        # 1) 手工忽略任务不被 sync_pipeline_state 覆盖
        ih = "7" * 40
        pid = f"pt:qb:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb", ih, {
                "name": "Manual.mkv", "state": "downloading", "total_size": 100,
                "size": 100, "completed": 50, "amount_left": 50,
            }, (qb.TorrentFile("id:0", "Manual.mkv", "/dl/Manual.mkv", 100, True, False),), NOW)
        pt_pipeline.sync_pipeline_state(self.store, now=NOW)
        pt_pipeline.dismiss_pipeline_task(self.store, pid, now=NOW + 100)
        pt_pipeline.sync_pipeline_state(self.store, now=NOW + 200)
        with self.store.read() as db:
            st = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["state"]
        self.assertEqual(st, "TORRENT_CLEANED")

        # 2) TMDB 临时失败（unrecognized > 0）时严禁 prune_missing 误删已有账本记录
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                    size, cloud_path, strm_status, updated_at
                ) VALUES ('movie:777', 'movie', '777', '老片', 2020, 'o7', 'p7', 100, '/影视资源/电影/老片.mkv', 'present', ?)
                """, (NOW,),
            )
        core_ledger.persist_library_ledger_entries(
            self.store, {}, unrecognized=5, rule_group="", prune_missing=True,
        )
        with self.store.read() as db:
            cnt = db.execute("SELECT COUNT(*) FROM core_library_ledger WHERE work_key='movie:777'").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_5_cleanup_reentry_lock_and_global_115_rate_limiter(self):
        # 1) execute_cleanup 进程内锁防并发重入
        self.assertTrue(pt_cleanup._CLEANUP_EXEC_LOCK.acquire(blocking=False))
        try:
            with self.assertRaises(RuntimeError) as ctx:
                pt_cleanup.execute_cleanup(self.store, dry_run=True)
            self.assertIn("并发重入", str(ctx.exception))
        finally:
            pt_cleanup._CLEANUP_EXEC_LOCK.release()

        # 2) 统一 115 请求限流器
        limiter = core_executor.U115RateLimiter(min_interval_seconds=0.01)
        w1 = limiter.pace()
        w2 = limiter.pace()
        self.assertGreaterEqual(w1, 0.0)
        self.assertGreaterEqual(w2, 0.0)
        limiter.notify_rate_limited(0.01)
        w3 = limiter.pace()
        self.assertGreaterEqual(w3, 0.0)


if __name__ == "__main__":
    unittest.main()
