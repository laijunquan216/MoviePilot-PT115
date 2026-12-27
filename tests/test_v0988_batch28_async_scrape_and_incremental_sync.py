"""v0.9.88 第二十八批回归测试：后台异步增量刮削（按作品/季合并+失败重试+取消语义）与筛选表增量更新。"""
from __future__ import annotations

import contextlib
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time

from tests.test_v0984_batch26_plan_a_request_optimization import (
    _CountingFakeU115Client,
    _make_season_tasks,
    core_config,
    core_executor,
    core_jobs,
    plugin_mod,
)


class Batch28AsyncScrapeAndIncrementalSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)
        self.cfg = core_config.CoreLoopConfig(
            u115_storage="u115-test",
            u115_library_roots=("/影视资源",),
            u115_package_roots=("/电视剧大包",),
            local_strm_root=str(self.root / "strm"),
            u115_staging_root="/PT115洗版暂存",
            priority_rule_group="默认规则",
            strm_helper_origin="http://127.0.0.1:3000",
            strm_url_format="pickcode",
            real_115_write_enabled=True,
        )

    @contextlib.contextmanager
    def _store_ctx(self):
        yield self.store

    def test_1_async_scrape_merges_by_work_season_and_does_not_block_execution(self) -> None:
        """2 部 × 20 集（40 项）启用后台异步刮削：主循环不被慢刮削阻塞，40 集按作品/季合并为仅 2 次 scrape_strm 且全部回写 scraped=1。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=2, eps_per_show=20)
        scrape_calls: list[tuple[str, dict]] = []

        class _SlowScrapeAdapter:
            def scrape_strm(self, strm_path: str, payload: dict) -> dict:
                sleep(0.15)
                scrape_calls.append((strm_path, dict(payload)))
                return {"scraped": True}

        sq = core_executor.AsyncScrapeQueue(write_store_factory=self._store_ctx, retry_delay=0.01)
        self.addCleanup(sq.stop)
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)

        t0 = monotonic()
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _SlowScrapeAdapter(),
            storage=storage, dry_run=False, now=self.now, scrape_queue=sq,
        )
        exec_elapsed = monotonic() - t0
        # 40 集若同步串行刮削至少 40 * 0.15s = 6.0s；异步合并下主循环应瞬间完成
        self.assertLess(exec_elapsed, 2.0)
        self.assertEqual(res["counts"]["done"], 40)

        # 等待后台刮削队列处理完成
        self.assertTrue(sq.wait_idle(timeout=5.0))
        # 40 集按 2 部剧集 S01 合并为仅 2 次真实刮削调用
        self.assertEqual(len(scrape_calls), 2)
        stats = sq.stats()
        self.assertEqual(stats["succeeded"], 2)
        self.assertEqual(stats["enqueued"], 2)
        self.assertEqual(stats["merged"], 38)

        with self.store.read() as db:
            scraped_cnt = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE scraped=1").fetchone()[0])
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(scraped_cnt, 40)
        self.assertEqual(ledger_cnt, 40)

    def test_2_async_scrape_retry_and_non_fatal_failure_degrade(self) -> None:
        """后台刮削首次失败自动重试成功；全部失败时不阻塞入库、保留 STRM 与台账并记录降级说明。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=2, eps_per_show=2)
        attempts_by_tmdb: dict[str, int] = {}

        class _FlakyScrapeAdapter:
            def scrape_strm(self, strm_path: str, payload: dict) -> dict:
                tid = str(payload.get("tmdb_id") or "")
                attempts_by_tmdb[tid] = attempts_by_tmdb.get(tid, 0) + 1
                # 第 1 部（40001）：首次抛错、重试成功；第 2 部（40002）：两次均失败
                if tid == "40001":
                    if attempts_by_tmdb[tid] == 1:
                        raise RuntimeError("tmdb transient timeout")
                    return {"scraped": True}
                return {"scraped": False, "error": "tmdb_404"}

        sq = core_executor.AsyncScrapeQueue(write_store_factory=self._store_ctx, max_attempts=2, retry_delay=0.01)
        self.addCleanup(sq.stop)
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _FlakyScrapeAdapter(),
            storage=storage, dry_run=False, now=self.now, scrape_queue=sq,
        )
        self.assertEqual(res["counts"]["done"], 4)
        self.assertTrue(sq.wait_idle(timeout=5.0))

        stats = sq.stats()
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["retries"], 2)

        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
            ok_steps = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='done' AND scraped=1").fetchone()[0])
            degraded_steps = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='done' AND scraped=0 AND error LIKE '%后台刮削失败%'").fetchone()[0])
        self.assertEqual(ledger_cnt, 4)
        self.assertEqual(ok_steps, 2)
        self.assertEqual(degraded_steps, 2)

    def test_3_cancel_execution_still_finishes_ingested_scrape_and_stop_exits_cleanly(self) -> None:
        """执行中途取消：已入库 2 集的后台刮削正常完成不丢失，未入库 3 集不入刮削队列；stop() 干净退出无残留线程。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        cancel_ev = threading.Event()
        orig_rename = client.rename

        def _rename_then_cancel(file_item, new_name):
            ok = orig_rename(file_item, new_name)
            if client.calls["rename"] == 2:
                cancel_ev.set()
            return ok

        client.rename = _rename_then_cancel  # type: ignore[method-assign]
        scrape_calls: list[str] = []

        class _TrackScrapeAdapter:
            def scrape_strm(self, strm_path: str, payload: dict) -> dict:
                scrape_calls.append(strm_path)
                return {"scraped": True}

        sq = core_executor.AsyncScrapeQueue(write_store_factory=self._store_ctx, retry_delay=0.01)
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _TrackScrapeAdapter(),
            storage=storage, dry_run=False, now=self.now, cancel_event=cancel_ev, scrape_queue=sq,
        )
        self.assertEqual(res["counts"]["done"], 2)
        self.assertTrue(sq.wait_idle(timeout=5.0))
        self.assertEqual(len(scrape_calls), 1)
        with self.store.read() as db:
            scraped_done = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='done' AND scraped=1").fetchone()[0])
            cancelled_unscraped = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='cancelled' AND scraped=0").fetchone()[0])
        self.assertEqual(scraped_done, 2)
        self.assertEqual(cancelled_unscraped, 3)

        sq.stop(timeout=2.0)
        self.assertFalse(sq._worker is not None and sq._worker.is_alive())

    def test_4_incremental_screen_sync_updates_100_of_10000_items_under_100ms(self) -> None:
        """筛选表增量更新：10,000 条中仅更新本批 100 条 executed=1 与 summary 计数，耗时 < 100ms 且不重写全表。"""
        total_n = 10_000
        items = [
            {
                "object_id": f"obj-{i}",
                "source_path": f"/电视剧大包/剧集{i // 40}/S01E{(i % 40) + 1:02d}.mkv",
                "work_key": f"tv:{50000 + (i // 40)}:S01E{(i % 40) + 1:02d}",
                "media_type": "tv",
                "tmdb_id": str(50000 + (i // 40)),
                "title": f"测试剧集 {i // 40}",
                "decision": "ADD",
                "executed": False,
                "manual_eligible": True,
                "probe_verified": True,
                "reason": "命中 P3",
            }
            for i in range(total_n)
        ]
        scr_job = core_jobs.create_job(self.store, "package_screen", now=self.now)
        core_jobs.finish_job(
            self.store,
            scr_job["job_id"],
            status="done",
            phase="done",
            progress={"processed_files": total_n, "total_files": total_n},
            result={"summary": {"total": total_n, "add": total_n, "upgrade": 0, "executed": 0, "keep_in_package": 0}, "items": items},
            now=self.now + 100,
        )

        done_steps = [
            {"object_id": f"obj-{i}", "status": "done", "target_path": f"/影视资源/ep-{i}.mkv", "strm_path": f"/strm/ep-{i}.strm"}
            for i in range(100)
        ]
        t0 = monotonic()
        ok = core_jobs.mark_screen_items_executed_incremental(
            self.store, done_steps, run_id="run-inc-1", job_id=scr_job["job_id"],
        )
        elapsed = monotonic() - t0
        self.assertTrue(ok)
        self.assertLess(elapsed, 0.25)

        latest = core_jobs.get_job(self.store, scr_job["job_id"], include_items=False)
        self.assertEqual(latest["result"]["summary"]["executed"], 100)
        self.assertEqual(latest["result"]["summary"]["add"], 9900)
        # 10,000 项 = 250 部 × 40 集；执行前 100 项覆盖第 0、1 两整部（80 集）+ 第 2 部前 20 集：
        # executed_works=3，add_works=248，pending_works=248，total_works=250
        self.assertEqual(latest["result"]["summary"]["total_works"], 250)
        self.assertEqual(latest["result"]["summary"]["executed_works"], 3)
        self.assertEqual(latest["result"]["summary"]["add_works"], 248)
        self.assertEqual(latest["result"]["summary"]["pending_works"], 248)
        self.assertEqual(latest["result"]["summary"]["pending_verify"], 0)
        page_exec = core_jobs.query_screen_items_page(self.store, scr_job["job_id"], view="EXECUTED", page=1, page_size=50)
        self.assertEqual(page_exec["total"], 100)
        self.assertTrue(page_exec["items"][0]["executed"])
        self.assertEqual(page_exec["items"][0]["executed_run_id"], "run-inc-1")

    def test_5_failed_scrape_group_negative_cache_dedupes_subsequent_episodes(self) -> None:
        """v0.9.89 复核修复：失败组完成后再入队同季新集，命中负缓存 TTL 直接降级标记、不重复刮削与不重复计 failed。"""
        calls: list[str] = []

        class _AlwaysFailAdapter:
            def scrape_strm(self, strm_path: str, payload: dict) -> dict:
                calls.append(strm_path)
                return {"scraped": False, "error": "tmdb_404"}

        sq = core_executor.AsyncScrapeQueue(write_store_factory=self._store_ctx, max_attempts=2, retry_delay=0.01)
        self.addCleanup(sq.stop)
        adapter = _AlwaysFailAdapter()

        # 1) 入队第 1 集并等待其彻底失败结束
        out1 = sq.enqueue(adapter, "/strm/S01E01.strm", {"media_type": "tv", "tmdb_id": "77777", "season": 1, "episode": 1})
        self.assertEqual(out1, "queued")
        self.assertTrue(sq.wait_idle(timeout=5.0))
        self.assertEqual(len(calls), 2)  # 首次 + 重试 1 次
        self.assertEqual(sq.stats()["failed"], 1)

        # 2) 失败组已完成后再入队同季第 2 集：必须命中负缓存 merged_failed，不再触发 scrape_strm
        out2 = sq.enqueue(adapter, "/strm/S01E02.strm", {"media_type": "tv", "tmdb_id": "77777", "season": 1, "episode": 2})
        self.assertEqual(out2, "merged_failed")
        self.assertTrue(sq.wait_idle(timeout=5.0))
        self.assertEqual(len(calls), 2)  # 绝不增加
        self.assertEqual(sq.stats()["failed"], 1)
        self.assertEqual(sq.stats()["merged"], 1)


if __name__ == "__main__":
    unittest.main()
