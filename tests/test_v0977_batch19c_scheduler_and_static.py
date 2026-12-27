"""v0.9.77 第19批收尾回归测试：T11/T22/T24、R08/R14、正例全链不重删、站点白名单与 DirectoryHelper。"""
from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_scheduler = plugin.pt_scheduler
pt_verifier = plugin.pt_verifier
qb = plugin.qb


class Batch19CSchedulerAndStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)

    def test_1_t11_inflight_subscribe_reservation_and_release(self) -> None:
        """T11: 提交订阅预留占用在途额度；关联下载或超 24h 到期后自动释放。"""
        pt_pipeline.save_pt_config(self.store, {
            "schedule_enabled": True,
            "schedule_paused": False,
            "max_inflight_tasks": 1,
            "max_concurrent_downloads": 1,
            "batch_submit_size": 5,
            "min_free_disk_gb": 0,
        })
        check = lambda *_a: False
        pt_scheduler.import_batch_items(
            self.store,
            items=[{"title": f"Film{i}", "tmdb_id": str(i), "media_type": "movie"} for i in (11, 12, 13)],
            subscribe_checker=check,
            now=self.now,
        )
        tick = lambda t: pt_scheduler.run_scheduler_tick(
            self.store,
            now=t,
            disk_free_fn=lambda: 1000.0,
            subscribe_checker=check,
            subscribe_adder=lambda x: (int(x["tmdb_id"]), "ok"),
        )
        r1 = tick(self.now)
        self.assertEqual(r1["submitted"], 1)
        self.assertEqual(r1["backpressure"]["reserved_subscribes"], 1)
        self.assertEqual(r1["backpressure"]["inflight_tasks"], 1)

        # 61 秒后再次调度：仍在预留期内，不得超额提交
        r2 = tick(self.now + 61_000)
        self.assertEqual(r2["submitted"], 0)
        self.assertTrue(r2["blocked"])
        self.assertEqual(r2["backpressure"]["inflight_tasks"], 1)

        # 超过 24 小时预留期后自动释放，可提交下一条
        r3 = tick(self.now + 25 * 3600 * 1000)
        self.assertEqual(r3["submitted"], 1)
        self.assertEqual(r3["backpressure"]["reserved_subscribes"], 1)

    def test_2_t22_seeding_hours_compared_by_exact_seconds(self) -> None:
        """T22: 保种时长按秒精确比较，168h 差 10 秒不得因四舍五入进位被提前放行。"""
        src = self.root / "seed.mkv"
        src.write_bytes(b"S" * 128)
        strm = self.root / "seed.strm"
        strm.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc22", encoding="utf-8")
        ih = "2" * 40
        pid = f"pt:qb:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb", ih, {
                "name": "seed.mkv", "state": "stalledUP", "size": 128, "completed": 128, "amount_left": 0,
                "seeding_time": 168 * 3600 - 10, "ratio": 2.0,
            }, (qb.TorrentFile("id:0", "seed.mkv", str(src), 128, True, True),), self.now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type,
                    state, total_bytes, seeding_time_sec, ratio, verified_at, created_at, updated_at
                ) VALUES (?, ?, 'qb', ?, 'SeedMovie', 'movie', 'VERIFIED', 128, ?, 2.0, ?, ?, ?)
                """,
                (pid, tid, ih, 168 * 3600 - 10, self.now - 3600_000, self.now - 7200_000, self.now),
            )
            detail = json.dumps({
                "mode": "strict", "cloud_exists": True, "size_ok": True,
                "sha1_mode": "pickcode_size", "sha1_ok": True,
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
                "ffprobe": {"checked": True, "ok": True}, "metadata": {"ok": True},
            })
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, cloud_pickcode,
                    strm_path, size, cloud_size, upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/lib/seed.mkv', 'pc22', ?, 128, 128,
                          'SUCCESS', 'VERIFIED', ?, 1, 1, 1, 'VERIFIED', ?)
                """,
                (pid, tid, str(src), str(strm), detail, self.now),
            )
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "after_seed",
            "min_seed_hours": 168.0,
            "min_ratio": 0.0,
            "delay_cleanup_minutes": 0,
            "require_ffprobe_for_cleanup": False,
            "require_metadata_for_cleanup": False,
        })
        ev_short = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=self.now)
        self.assertFalse(ev_short["eligible"])
        self.assertLess(ev_short["seeding_hours"], 168.0)

        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_tasks SET seeding_time_sec=? WHERE pipeline_id=?", (168 * 3600, pid))
        ev_exact = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=self.now)
        self.assertTrue(ev_exact["eligible"], ev_exact["blocked_reasons"])

    def test_3_t24_budget_uses_download_samples_and_separates_unknown_multiplier(self) -> None:
        """T24: 月度预算按近 30 天下载采样增量统计，未知倍率单列，超过 30 天的旧样本不计入。"""
        pt_pipeline.save_pt_config(self.store, {"pt_monthly_budget_gb": 5.0})
        gb = 1024 ** 3
        with self.store.write() as db:
            db.execute(
                "INSERT INTO torrent_tasks(downloader, info_hash, generation, title, status, added_at, last_seen) VALUES ('qb', ?, 1, 'T', 'COMPLETE', ?, ?)",
                ("a" * 40, self.now - 40 * 86400 * 1000, self.now),
            )
            tid = db.execute("SELECT id FROM torrent_tasks").fetchone()[0]
            # 1) 40 天前旧样本：2GB（不应计入）
            db.execute(
                "INSERT INTO download_samples(task_id, observed_at, revision, status, downloaded_bytes) VALUES (?, ?, 1, 'COMPLETE', ?)",
                (tid, self.now - 40 * 86400 * 1000, 2 * gb),
            )
            s_old = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes, estimated_remainder, attribution) VALUES (?, 'S', ?, 1000000, ?, 0, 'known')",
                (s_old, 2 * gb, 2 * gb),
            )
            # 2) 5 天前已知倍率样本：3GB
            db.execute(
                "INSERT INTO download_samples(task_id, observed_at, revision, status, downloaded_bytes) VALUES (?, ?, 2, 'COMPLETE', ?)",
                (tid, self.now - 5 * 86400 * 1000, 3 * gb),
            )
            s_known = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes, estimated_remainder, attribution) VALUES (?, 'S', ?, 1000000, ?, 0, 'known')",
                (s_known, 3 * gb, 3 * gb),
            )
            # 3) 2 天前未知倍率样本：4GB（单列 unknown_monthly_pt_gb，不混入已知预算）
            db.execute(
                "INSERT INTO download_samples(task_id, observed_at, revision, status, downloaded_bytes) VALUES (?, ?, 3, 'COMPLETE', ?)",
                (tid, self.now - 2 * 86400 * 1000, 4 * gb),
            )
            s_unk = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes, estimated_remainder, attribution) VALUES (?, 'S', ?, NULL, 0, 0, 'unknown')",
                (s_unk, 4 * gb),
            )

        bp = pt_scheduler.get_backpressure_status(self.store, disk_free_fn=lambda: 500.0, now=self.now)
        self.assertEqual(bp["monthly_pt_usage_gb"], 3.0)
        self.assertEqual(bp["unknown_monthly_pt_gb"], 4.0)
        self.assertTrue(bp["budget_ok"])

    def test_4_site_whitelist_enforced_and_directory_helper_prefers_application_module(self) -> None:
        """第 12 项静态项：站点白名单提交前解析并传入 SubscribeChain.add(sites=...)；空匹配时阻断；DirectoryHelper 优先 app.application.directory。"""
        fake_add_calls = []

        class FakeSubscribeChain:
            def add(self, **kwargs):
                fake_add_calls.append(kwargs)
                return 99, "ok"

        class FakeSiteOper:
            def list(self):
                return [SimpleNamespace(id=7, name="观众", domain="audiences.me")]

        fake_app = types.ModuleType("app")
        fake_chain = types.ModuleType("app.chain")
        fake_sub = types.ModuleType("app.chain.subscribe")
        fake_sub.SubscribeChain = FakeSubscribeChain
        fake_schemas = types.ModuleType("app.schemas")
        fake_types = types.ModuleType("app.schemas.types")
        fake_types.MediaType = SimpleNamespace(MOVIE="movie", TV="tv")
        fake_types.MediaSource = SimpleNamespace(TMDB="tmdb", Douban="douban")
        fake_db = types.ModuleType("app.db")
        fake_site_oper = types.ModuleType("app.db.site_oper")
        fake_site_oper.SiteOper = FakeSiteOper

        mods = {
            "app": fake_app,
            "app.chain": fake_chain,
            "app.chain.subscribe": fake_sub,
            "app.schemas": fake_schemas,
            "app.schemas.types": fake_types,
            "app.db": fake_db,
            "app.db.site_oper": fake_site_oper,
        }
        with patch.dict(sys.modules, mods):
            # 1) 命中白名单：传入 sites=[7]
            sid, _msg = pt_scheduler._default_subscribe_adder({
                "title": "Test", "year": 2025, "media_type": "movie", "tmdb_id": "12345",
                "site_whitelist": ["观众"],
            })
            self.assertEqual(sid, 99)
            self.assertEqual(fake_add_calls[-1]["sites"], [7])

            # 2) 白名单未匹配任何有效站点：阻断提交
            sid2, msg2 = pt_scheduler._default_subscribe_adder({
                "title": "Test2", "year": 2025, "media_type": "movie", "tmdb_id": "12346",
                "site_whitelist": ["不存在的站点"],
            })
            self.assertIsNone(sid2)
            self.assertIn("未匹配到任何有效站点", msg2)

        # 3) DirectoryHelper 导入路径优先 app.application.directory
        src_text = Path(pt_scheduler.__file__).read_text(encoding="utf-8")
        self.assertIn("from app.application.directory import DirectoryHelper", src_text)

    def test_5_positive_end_to_end_unverified_to_cloud_verify_to_auto_cleanup_once(self) -> None:
        """正例全链：无核验记录任务 -> 云端查询(无SHA1, pickcode+大小一致) -> 核验 -> 自动清理只删指定任务一次，重跑不重复删。"""
        src = self.root / "e2e_movie.mkv"
        src.write_bytes(b"M" * 2048)
        strm = self.root / "e2e_movie.strm"
        strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pce2e", encoding="utf-8")
        ih = "e" * 40
        pid = f"pt:qb:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb", ih, {
                "name": "e2e_movie.mkv", "state": "stalledUP", "size": 2048, "completed": 2048, "amount_left": 0,
            }, (qb.TorrentFile("id:0", "e2e_movie.mkv", str(src), 2048, True, True),), self.now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, ?, 'qb', ?, 'E2E Movie', 'movie', 'UPLOADED', 2048, 0, ?, ?)
                """,
                (pid, tid, ih, self.now - 10_000, self.now - 10_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, strm_path,
                    size, upload_status, verify_status, verify_detail_json, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/lib/e2e_movie.mkv', ?, 2048,
                          'SUCCESS', 'PENDING', '{}', 'UPLOADED', ?)
                """,
                (pid, tid, str(src), str(strm), self.now - 10_000),
            )

        pt_pipeline.save_pt_config(self.store, {
            "auto_cleanup_enabled": True,
            "cleanup_dry_run": False,
            "cleanup_timing_policy": "after_verified",
            "delay_cleanup_minutes": 0,
            "require_ffprobe_for_cleanup": False,
            "require_metadata_for_cleanup": False,
        })

        # 1) 严格核验：云端无 SHA1，但 exists + size=2048 + pickcode=pce2e 与 STRM 一致
        vr = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False, sync_ledger=False,
            cloud_lookup=lambda _p: {"exists": True, "file_id": "f_e2e", "pickcode": "pce2e", "size": 2048, "sha1": ""},
            throttle_seconds=0, now=self.now,
        )
        self.assertEqual(vr["state"], "VERIFIED")
        self.assertEqual(vr["cloud_verified_files"], 1)

        # 2) 自动清理执行一次
        deleted_hashes = []

        def fake_del(_dl, h, df):
            deleted_hashes.append((h, df))
            src.unlink(missing_ok=True)
            return True

        r1 = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, allow_auto=True,
            pipeline_ids=[pid], qb_deleter=fake_del, qb_checker=lambda *_: False, now=self.now + 1000,
        )
        self.assertEqual(r1["cleaned_count"], 1)
        self.assertEqual(deleted_hashes, [(ih, True)])
        self.assertFalse(src.exists())

        # 3) 重跑自动清理：绝不重复删
        r2 = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, allow_auto=True,
            qb_deleter=fake_del, qb_checker=lambda *_: False, now=self.now + 2000,
        )
        self.assertEqual(r2["cleaned_count"], 0)
        self.assertEqual(len(deleted_hashes), 1)


if __name__ == "__main__":
    unittest.main()
