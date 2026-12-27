from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from time import time
from types import SimpleNamespace
import unittest

from support import load_plugin


plugin, _ = load_plugin()
core_config = plugin.core_config
core_executor = plugin.core_executor
core_jobs = plugin.core_jobs
core_ledger = plugin.core_ledger
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
qb = plugin.qb
NOW = 1797400000000


class PtV0931TighteningTests(unittest.TestCase):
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

    def test_1_checkpoint_seen_no_poison_ttl_corrupt_and_missing_roots_guard(self):
        # 1) 损坏 JSON 断点自动清理并降级
        with self.store.write() as db:
            db.execute(core_ledger._SCAN_CHECKPOINT_DDL)
            db.execute(
                "INSERT INTO core_scan_checkpoints(checkpoint_key, storage, roots_json, pending_dirs_json, seen_dirs_json, videos_json, stats_json, status, updated_at) VALUES ('bad', 'u115', '{bad', '[]', '[]', '[]', '{}', 'in_progress', ?)",
                (NOW,),
            )
        self.assertIsNone(core_ledger.load_scan_checkpoint(self.store, "bad", now=NOW))

        # 2) TTL 过期自动丢弃（超过 24 小时）
        core_ledger.save_scan_checkpoint(
            self.store, "expired",
            storage="u115", roots=["/影视资源"], pending_dirs=["/影视资源/A"],
            seen_dirs=set(), videos=[], stats={}, now=NOW - 25 * 3600 * 1000,
        )
        self.assertIsNone(core_ledger.load_scan_checkpoint(self.store, "expired", ttl_seconds=86400, now=NOW))

        # 3) save_scan_checkpoint 写库异常不杀主扫描
        class BrokenStore:
            def write(self):
                raise RuntimeError("disk full")

        core_ledger.save_scan_checkpoint(
            BrokenStore(), "k", storage="u115", roots=["/"], pending_dirs=[],
            seen_dirs=set(), videos=[], stats={}, now=NOW,
        )

        # 4) missing_roots 非空时严禁清空断点；失败目录不入 seen_dirs
        cur_now = int(time() * 1000)
        core_ledger.save_scan_checkpoint(
            self.store, "keep_on_missing",
            storage="u115", roots=["/不存在的根"], pending_dirs=["/不存在的根"],
            seen_dirs=set(), videos=[], stats={}, now=cur_now,
        )
        _v, st = core_ledger.scan_115_roots_live(
            "u115", ["/不存在的根"],
            throttle_seconds=0, max_retries=0, retry_backoff_seconds=0,
            get_item_fn=lambda _s, _p: None,
            list_files_fn=lambda _d: [],
            checkpoint_store=self.store,
            checkpoint_key="keep_on_missing",
            resume=True,
        )
        self.assertEqual(st["missing_roots"], ["/不存在的根"])
        self.assertIsNotNone(core_ledger.load_scan_checkpoint(self.store, "keep_on_missing", now=cur_now))

        # 5) resume=False 开头自动清理旧断点
        core_ledger.scan_115_roots_live(
            "u115", ["/不存在的根"],
            throttle_seconds=0, max_retries=0, retry_backoff_seconds=0,
            get_item_fn=lambda _s, _p: None,
            list_files_fn=lambda _d: [],
            checkpoint_store=self.store,
            checkpoint_key="keep_on_missing",
            resume=False,
        )
        self.assertIsNone(core_ledger.load_scan_checkpoint(self.store, "keep_on_missing", now=cur_now))

    def test_2_block_legacy_local_fast_bypass_enforce_verified_at_and_no_skip_refresh(self):
        ih = "8" * 40
        pid = f"pt:qb:{ih}"
        src = self.root / "Legacy.Fast.2024.mkv"
        src.write_bytes(b"L" * 64)
        strm = self.strm_root / "Legacy.Fast.2024.strm"
        strm.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc8888888888", encoding="utf-8")

        legacy_detail = {
            "mode": "local_fast",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "sha1_mode": "local_fast_skipped",
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
        }
        with self.store.write() as db:
            qb.observe(db, "qb", ih, {
                "name": src.name, "state": "uploading", "total_size": 64,
                "size": 64, "completed": 64, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 64, True, True),), NOW)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, state, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:801', 'movie', '801', 'Legacy Fast', '2024',
                          'qb', ?, ?, 'VERIFIED', 0, ?, ?)
                """, (pid, ih, tid, NOW, NOW),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, strm_path,
                    size, cloud_size, upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/影视资源/电影/Legacy.Fast.2024.mkv', ?,
                          64, 64, 'SUCCESS', 'VERIFIED', ?, 1, 1, 1, 'VERIFIED', ?)
                """, (pid, tid, str(src), str(strm), json.dumps(legacy_detail), NOW),
            )

        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_seed", "min_seed_hours": 0, "delay_cleanup_minutes": 30})
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=NOW)
        gates = {g["key"]: g["passed"] for g in ev["gates"]}
        # 存量 local_fast_skipped 必须被 g6 拦截，且 verified_at=0 必须被新鲜度和冷静期拦截
        self.assertFalse(gates["sha1_match"])
        self.assertFalse(gates["verify_freshness"])
        self.assertFalse(gates["cleanup_delay_elapsed"])
        self.assertFalse(ev["eligible"])

        # strict verify 不再跳过 local_fast_skipped，且 verify_pending 纳入 verified_at=0/超期 VERIFIED 任务
        src_sha1 = hashlib.sha1(src.read_bytes()).hexdigest()
        calls = []
        def cloud_lookup(p):
            calls.append(p)
            return {"exists": True, "file_id": "f801", "pickcode": "pc8888888888", "size": 64, "sha1": src_sha1}

        res_pending = pt_verifier.verify_pending_tasks(
            self.store, local_fast=False, enable_ffprobe=False,
            cloud_lookup=cloud_lookup, sync_ledger=False, now=NOW,
        )
        self.assertEqual(res_pending["checked"], 1)
        self.assertEqual(len(calls), 1)

        # 真实核验完成后 verified_at = NOW；随后在有效期内且无显式 cloud_lookup 时跳过且绝不刷新 verified_at
        res_skip = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False,
            cloud_lookup=None, sync_ledger=False, now=NOW + 3600 * 1000,
        )
        self.assertEqual(res_skip["skipped_files"], 1)
        with self.store.read() as db:
            v_at = db.execute("SELECT verified_at FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["verified_at"]
        self.assertEqual(v_at, NOW, "跳过复核路径绝不能刷新 verified_at")

        # cleanup_old_version_strm_and_nfo 空 root 拦截
        self.assertEqual(core_executor.cleanup_old_version_strm_and_nfo(str(strm), ""), [])
        self.assertTrue(strm.exists())

    def test_3_reconfig_skips_alive_job_and_empty_bool_keeps_default(self):
        # 1) _parse_bool 空串返回 default（绝不把 cleanup_dry_run=True / schedule_paused=True 变 False）
        cfg = pt_pipeline.PtAutomationConfig.from_dict({
            "cleanup_dry_run": "",
            "schedule_paused": "   ",
            "cleanup_enabled": "",
        })
        self.assertTrue(cfg.cleanup_dry_run)
        self.assertTrue(cfg.schedule_paused)
        self.assertFalse(cfg.cleanup_enabled)

        # 2) mark_stale_running_jobs_interrupted 跳过活跃 job_id
        @contextmanager
        def write_factory():
            yield self.store

        mgr = core_jobs.CoreJobManager(
            write_store_factory=write_factory,
            read_store_factory=lambda: self.store,
            progress_interval=0.05,
        )
        started = threading.Event()
        release = threading.Event()

        def runner(_r, cancel):
            started.set()
            while not release.is_set() and not cancel.is_set():
                cancel.wait(timeout=0.05)
            return {"ok": True}, {"message": "done"}

        live_job = mgr.submit("library_scan", runner)
        zombie_job = core_jobs.create_job(self.store, "core_execute", now=NOW)
        self.assertTrue(started.wait(timeout=2.0))
        try:
            marked = core_jobs.mark_stale_running_jobs_interrupted(
                self.store, exclude_job_ids=mgr.active_job_ids(), now=NOW + 100,
            )
            self.assertEqual(marked, 1)
            self.assertEqual(core_jobs.get_job(self.store, live_job["job_id"])["status"], "running")
            self.assertEqual(core_jobs.get_job(self.store, zombie_job["job_id"])["status"], "interrupted")
        finally:
            release.set()
            mgr.stop(timeout=2.0)

    def test_4_write_gate_exempts_config_and_cancel_and_batch_respects_cancel_event(self):
        ep_dir = self.root / "exempt_ep"
        ep_dir.mkdir(parents=True, exist_ok=True)
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = ep_dir
        self.addCleanup(instance.stop_service)
        instance.init_plugin({"enabled": False})
        self.assertFalse(instance.get_state())

        # 插件停用时，保存配置与 cancel 接口仍可放行（避免锁死管理操作）
        saved = instance.write_pt_config({"min_seed_hours": 72})
        self.assertTrue(saved["saved"])
        cancel_res = instance.cancel_core_job("non-existent")
        self.assertFalse(cancel_res["stopped"])

        # 非豁免写操作（如 sync_pt_tasks）依然被 403 拒绝
        with self.assertRaises(plugin.HTTPException) as ctx:
            instance.sync_pt_tasks()
        self.assertEqual(ctx.exception.status_code, 403)

        # execute_cleanup 循环内真实响应 cancel_event，立即中止剩余批次
        ev = threading.Event()
        ev.set()
        res = pt_cleanup.execute_cleanup(
            self.store, dry_run=True, pipeline_ids=["pt:qb:nonexistent"], cancel_event=ev, now=NOW,
        )
        self.assertEqual(res["eligible_count"], 0)
        self.assertEqual(res["blocked_count"], 0)


if __name__ == "__main__":
    unittest.main()
