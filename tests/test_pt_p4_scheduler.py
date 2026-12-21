from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
import time
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_scheduler = plugin.pt_scheduler
pt_pipeline = plugin.pt_pipeline
core_ledger = plugin.core_ledger


class PhaseP4SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = plugin.Store(Path(self.tmp.name) / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_import_dedup_backpressure_and_batch_submit(self):
        # 预置 1 条已在 115 账本的作品 (movie:100)
        core_ledger.persist_library_ledger_entries(
            self.store,
            {
                "movie:100": {
                    "work_key": "movie:100", "media_type": "movie", "tmdb_id": "100",
                    "title": "已在115电影", "year": "2020", "season": None, "episode": None,
                    "object_id": "obj1", "provider_id": "obj1", "pickcode": "pc1",
                    "sha1": "a" * 40, "size": 1000, "cloud_path": "/影视资源/电影/a.mkv",
                    "rule_group": "", "priority_rank": 1, "priority_label": "P1", "pri_order": 1,
                    "strm_path": "", "strm_status": "valid", "updated_at": 1796864410000,
                }
            },
            unrecognized=0,
            rule_group="",
        )

        # 导入 4 部电影：100 在库、200 已订阅、300/400 入队
        res = pt_scheduler.import_batch_items(
            self.store,
            source="douban_top250",
            items=[
                {"media_type": "movie", "tmdb_id": "100", "title": "已在115电影", "year": 2020, "rating": 9.1},
                {"media_type": "movie", "tmdb_id": "200", "title": "已订阅电影", "year": 2021, "rating": 8.9},
                {"media_type": "movie", "tmdb_id": "300", "title": "肖申克的救赎", "year": 1994, "rating": 9.7},
                {"media_type": "movie", "tmdb_id": "400", "title": "霸王别姬", "year": 1993, "rating": 9.6},
            ],
            subscribe_checker=lambda mtype, tid: tid == "200",
            now=1796864410000,
        )
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["skipped_in_library"], 1)
        self.assertEqual(res["skipped_subscribed"], 1)

        # 默认暂停：不提交任何订阅
        tick_paused = pt_scheduler.run_scheduler_tick(
            self.store,
            disk_free_fn=lambda: 500.0,
            subscribe_checker=lambda _m, _t: False,
            subscribe_adder=lambda _it: (99, "ok"),
        )
        self.assertTrue(tick_paused["blocked"])
        self.assertEqual(tick_paused["submitted"], 0)

        # 开启调度，但磁盘剩余 < 150GB：触发背压拦截与告警
        pt_scheduler.toggle_scheduler(self.store, enabled=True, paused=False)
        alerts = []
        tick_low_disk = pt_scheduler.run_scheduler_tick(
            self.store,
            disk_free_fn=lambda: 80.5,
            subscribe_checker=lambda _m, _t: False,
            subscribe_adder=lambda _it: (99, "ok"),
            alert_fn=lambda title, msg: alerts.append((title, msg)),
        )
        self.assertTrue(tick_low_disk["blocked"])
        self.assertEqual(tick_low_disk["submitted"], 0)
        self.assertEqual(len(alerts), 1)
        self.assertIn("80.5GB", alerts[0][1])

        # 磁盘充足：正常提交 2 部入队电影
        submitted_ids = []
        def fake_add(item):
            submitted_ids.append(item["tmdb_id"])
            return (1000 + len(submitted_ids), "created")

        tick_ok = pt_scheduler.run_scheduler_tick(
            self.store,
            disk_free_fn=lambda: 500.0,
            subscribe_checker=lambda _m, _t: False,
            subscribe_adder=fake_add,
        )
        self.assertFalse(tick_ok["blocked"])
        self.assertEqual(tick_ok["submitted"], 2)
        self.assertEqual(submitted_ids, ["300", "400"])

        q = pt_scheduler.list_batch_queue(self.store)
        self.assertEqual(q["status_counts"].get("SUBMITTED"), 2)
        self.assertEqual(q["status_counts"].get("SKIPPED"), 2)

        # 删除队列条目
        first_id = q["items"][0]["id"]
        rm = pt_scheduler.remove_batch_item(self.store, first_id)
        self.assertTrue(rm["removed"])

    def test_subscription_checker_error_blocks_without_submitting(self):
        pt_scheduler.toggle_scheduler(self.store, enabled=True, paused=False)
        pt_scheduler.import_batch_items(
            self.store,
            items=[{"media_type": "movie", "tmdb_id": "278", "title": "肖申克的救赎"}],
            subscribe_checker=lambda _m, _i: False,
        )
        added = []

        def broken_checker(_media_type, _media_id):
            raise RuntimeError("MoviePilot unavailable")

        result = pt_scheduler.run_scheduler_tick(
            self.store,
            disk_free_fn=lambda: 500.0,
            subscribe_checker=broken_checker,
            subscribe_adder=lambda item: added.append(item) or (1, "created"),
        )
        self.assertTrue(result["blocked"])
        self.assertEqual(added, [])
        queue = pt_scheduler.list_batch_queue(self.store)["items"]
        self.assertEqual(queue[0]["status"], "QUEUED")

    def test_media_identity_parser_accepts_only_supported_forms(self):
        self.assertEqual(pt_scheduler._parse_media_identity("278"), ("themoviedb", "278"))
        self.assertEqual(pt_scheduler._parse_media_identity("tmdb:278"), ("themoviedb", "278"))
        self.assertEqual(pt_scheduler._parse_media_identity("douban:12345"), ("douban", "12345"))
        self.assertIsNone(pt_scheduler._parse_media_identity("tmdb:abc"))
        self.assertIsNone(pt_scheduler._parse_media_identity("imdb:tt123"))
        self.assertIsNone(pt_scheduler._parse_media_identity(""))

    def test_concurrent_ticks_claim_one_queue_item(self):
        pt_scheduler.toggle_scheduler(self.store, enabled=True, paused=False)
        pt_scheduler.import_batch_items(
            self.store,
            items=[{"media_type": "movie", "tmdb_id": "999", "title": "并发测试"}],
            subscribe_checker=lambda _m, _i: False,
        )
        added = []
        added_lock = Lock()

        def checker(_media_type, _media_id):
            time.sleep(0.05)
            return False

        def adder(_item):
            with added_lock:
                added.append(1)
            time.sleep(0.05)
            return (100, "created")

        results = []
        errors = []

        def run():
            try:
                results.append(pt_scheduler.run_scheduler_tick(
                    self.store,
                    disk_free_fn=lambda: 500.0,
                    subscribe_checker=checker,
                    subscribe_adder=adder,
                ))
            except Exception as exc:  # pragma: no cover - diagnostic for a failed race test
                errors.append(exc)

        threads = [Thread(target=run), Thread(target=run)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(added), 1)
        self.assertEqual(sum(r["submitted"] for r in results), 1)


if __name__ == "__main__":
    unittest.main()
