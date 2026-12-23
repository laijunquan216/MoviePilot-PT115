from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import load_plugin


plugin, _ = load_plugin()
core_ledger = plugin.core_ledger
pt_pipeline = plugin.pt_pipeline
pt_scheduler = plugin.pt_scheduler
NOW = 1797300000000


class PtV0930CheckpointAndSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_scan_checkpoint_saves_on_failure_and_resumes_cleanly(self):
        tree = {
            "/影视资源": [
                SimpleNamespace(type="dir", path="/影视资源/电影", name="电影", fileid="d1"),
                SimpleNamespace(type="dir", path="/影视资源/剧集", name="剧集", fileid="d2"),
            ],
            "/影视资源/电影": [
                SimpleNamespace(type="file", path="/影视资源/电影/A (2024).mkv", name="A (2024).mkv", fileid="f1", size=100, sha1="aa", pickcode="pc1"),
            ],
            "/影视资源/剧集": [
                SimpleNamespace(type="file", path="/影视资源/剧集/B S01E01.mkv", name="B S01E01.mkv", fileid="f2", size=200, sha1="bb", pickcode="pc2"),
            ],
        }
        fail_tv = {"flag": True}
        listed_paths = []

        dir_ids = {"/影视资源": "root0", "/影视资源/电影": "d1", "/影视资源/剧集": "d2"}

        def fake_get_item(_sid, p):
            ps = str(p)
            if ps in tree:
                return SimpleNamespace(type="dir", path=ps, name=Path(ps).name or "/", fileid=dir_ids[ps])
            return None

        def fake_list_files(dir_item):
            ps = str(dir_item.path)
            listed_paths.append(ps)
            if ps == "/影视资源/剧集" and fail_tv["flag"]:
                raise RuntimeError("115 temp rate limit")
            return tree.get(ps, [])

        # 第一次扫描：/影视资源/剧集 失败，应落盘断点（含已发现的电影 A 与待补扫目录 /影视资源/剧集）
        v1, s1 = core_ledger.scan_115_roots_live(
            "u115",
            ["/影视资源"],
            throttle_seconds=0,
            max_retries=0,
            retry_backoff_seconds=0,
            get_item_fn=fake_get_item,
            list_files_fn=fake_list_files,
            checkpoint_store=self.store,
            checkpoint_key="library_scan",
            resume=True,
            checkpoint_every=1,
        )
        self.assertEqual(len(v1), 1)
        self.assertIn("/影视资源/剧集", s1["failed_dirs"])
        ckpt = core_ledger.load_scan_checkpoint(self.store, "library_scan")
        self.assertIsNotNone(ckpt)
        self.assertIn("/影视资源/剧集", ckpt["pending_dirs"])

        # 第二次扫描：恢复正常后从断点续扫，不再重扫 /影视资源/电影，合并得到全部 2 个视频并清理断点
        fail_tv["flag"] = False
        listed_paths.clear()
        v2, s2 = core_ledger.scan_115_roots_live(
            "u115",
            ["/影视资源"],
            throttle_seconds=0,
            max_retries=0,
            retry_backoff_seconds=0,
            get_item_fn=fake_get_item,
            list_files_fn=fake_list_files,
            checkpoint_store=self.store,
            checkpoint_key="library_scan",
            resume=True,
            checkpoint_every=1,
        )
        self.assertTrue(s2["resumed"])
        self.assertEqual(len(v2), 2)
        self.assertNotIn("/影视资源/电影", listed_paths)
        self.assertIn("/影视资源/剧集", listed_paths)
        self.assertIsNone(core_ledger.load_scan_checkpoint(self.store, "library_scan"))

    def test_2_scheduler_monthly_budget_decays_by_created_at_and_inflight_states_consistent(self):
        old_ts = NOW - 45 * 86400 * 1000
        recent_ts = NOW - 2 * 86400 * 1000
        one_gb = 1024 ** 3
        with self.store.write() as db:
            # 45 天前的老种子，即便保种把 updated_at 刷新到了今天，也不应计入近 30 天月度预算！
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    state, estimated_pt_bytes, seeding_time_sec, created_at, updated_at
                ) VALUES
                  ('pt:qb:old', 'movie:1', 'movie', '1', '老保种', 'qb', '1111', 'SEEDING', ?, 999999, ?, ?),
                  ('pt:qb:new', 'movie:2', 'movie', '2', '新下载', 'qb', '2222', 'VERIFYING', ?, 0, ?, ?),
                  ('pt:qb:sub', 'movie:3', 'movie', '3', '已订阅', 'qb', '3333', 'SUBSCRIBED', 0, 0, ?, ?),
                  ('pt:qb:done', 'movie:4', 'movie', '4', '已清理', 'qb', '4444', 'TORRENT_CLEANED', 0, 0, ?, ?)
                """,
                (500 * one_gb, old_ts, NOW, 10 * one_gb, recent_ts, NOW, recent_ts, NOW, recent_ts, NOW),
            )

        cfg = pt_pipeline.PtAutomationConfig.from_dict({
            "pt_monthly_budget_gb": 100.0,
            "min_free_disk_gb": 10.0,
        })
        bp = pt_scheduler.get_backpressure_status(
            self.store, cfg, disk_free_fn=lambda: 500.0, now=NOW,
        )
        # 老种子的 500GB 已过期衰减，仅统计近 30 天新增的 10GB
        self.assertEqual(bp["monthly_pt_usage_gb"], 10.0)
        self.assertTrue(bp["budget_ok"])
        # VERIFYING 与 SUBSCRIBED 计入在途，SEEDING 与 TORRENT_CLEANED 不计入在途
        self.assertEqual(bp["inflight_tasks"], 2)

    def test_3_subscribe_checker_fails_closed_when_unavailable(self):
        # 模拟 MoviePilot SubscribeOper 不可用或签名不兼容：必须抛出 SubscriptionCheckUnavailable 而非 fail-open 返回 False
        with self.assertRaises(pt_scheduler.SubscriptionCheckUnavailable):
            pt_scheduler.import_batch_items(
                self.store,
                source="manual",
                items=[{"media_type": "movie", "tmdb_id": "12345", "title": "测试片"}],
                subscribe_checker=lambda _mt, _id: (_ for _ in ()).throw(
                    pt_scheduler.SubscriptionCheckUnavailable("MP 不可用")
                ),
                now=NOW,
            )
        with self.store.read() as db:
            cnt = db.execute("SELECT COUNT(*) FROM pt_batch_queue").fetchone()[0]
        self.assertEqual(cnt, 0, "去重接口不可用时绝不能 fail-open 入队")


if __name__ == "__main__":
    unittest.main()
