import hashlib
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from support import load_plugin


plugin, _ = load_plugin()
qb = plugin.qb
pt_verifier = plugin.pt_verifier
core_config = plugin.core_config
core_ledger = plugin.core_ledger
core_jobs = plugin.core_jobs


class PtV091HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_tracker_host_strips_passkey_token_and_userinfo(self):
        cases = [
            ("https://tracker.m-team.cc/announce.php?passkey=SECRET123&token=XYZ", "tracker.m-team.cc"),
            ("http://user:supersecret@hdsky.me:8080/announce?passkey=ABC#frag", "hdsky.me"),
            ("udp://tracker.opentrackr.org:1337/announce?auth=999", "tracker.opentrackr.org"),
            ("https://[2001:db8::1]:443/announce?passkey=IPV6KEY", "2001:db8::1"),
            ("", None),
            ("   ", None),
        ]
        for raw, expected in cases:
            got = qb._tracker_host(raw)
            self.assertEqual(got, expected, raw)
            if got:
                for forbidden in ("SECRET", "supersecret", "passkey", "token", "?", "#", "@"):
                    self.assertNotIn(forbidden, got)

    def test_sqlite_busy_timeout_and_v30_to_v31_lossless_upgrade(self):
        db_path = self.root / "upgrade.sqlite3"
        # 先构造 v0.8.10 风格 V30 数据库并写入 core_library_ledger 与 core_config
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA foreign_keys=ON")
        for idx, stmts in enumerate(plugin.store.MIGRATIONS[:30], start=1):
            for s in stmts:
                conn.execute(s)
            conn.execute(f"PRAGMA user_version={idx}")
        core_ledger.ensure_ledger_schema(conn)
        conn.execute(
            """
            INSERT INTO core_library_ledger(
                work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                pickcode, sha1, size, cloud_path, rule_group, priority_rank,
                priority_label, pri_order, strm_path, strm_status, top_category,
                category, poster_url, original_name, updated_at
            ) VALUES ('movie:999', 'movie', '999', '老库影片', '2020', 'o1', 'o1',
                      'pc1', 'a', 12345, '/影视资源/电影/华语电影/老库影片 (2020)/a.mkv',
                      '默认规则', 1, 'P1', 1, '/strm/a.strm', 'valid', '电影',
                      '华语电影', 'https://img/p.jpg', 'Old.Movie.2160p.mkv', 1700000000000)
            """
        )
        conn.commit()
        conn.close()

        # 使用 Store 启动自动平滑升级至 V31
        store = plugin.Store(db_path)
        store.start()
        self.addCleanup(store.stop)
        with store.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(plugin.store.MIGRATIONS))
            self.assertGreaterEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            row = db.execute("SELECT * FROM core_library_ledger WHERE work_key='movie:999'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["title"], "老库影片")
            self.assertEqual(row["top_category"], "电影")
            self.assertEqual(row["category"], "华语电影")
            self.assertEqual(row["original_name"], "Old.Movie.2160p.mkv")
        with store.write() as db:
            self.assertGreaterEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

    def test_p2_serial_throttle_circuit_breaker_and_ledger_category(self):
        store = plugin.Store(self.root / "p2.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        strm_root = self.root / "strm"
        strm_root.mkdir(parents=True, exist_ok=True)
        core_config.save_core_config(store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })

        # 验证目录推导不会把带年份的作品目录误当二级分类
        self.assertEqual(
            pt_verifier._derive_categories_from_cloud_path(
                "/影视资源/电影/华语电影/测试片 (2024)/测试片 (2024).mkv", ["/影视资源"], "测试片"
            ),
            ("电影", "华语电影"),
        )
        self.assertEqual(
            pt_verifier._derive_categories_from_cloud_path(
                "/影视资源/综艺/哈哈哈哈哈 (2020)/S01E01.mkv", ["/影视资源"], "哈哈哈哈哈"
            ),
            ("综艺", ""),
        )

        # 构造 3 个文件验证串行节流 + 第 2 个文件触发 403 立即熔断不查第 3 个文件
        now = 1796864410000
        ih = "c" * 40
        pid = f"qb-main:{ih}"
        f1 = self.root / "ep1.mkv"
        f1.write_bytes(b"EP1")
        sha1_1 = hashlib.sha1(b"EP1").hexdigest().lower()
        (strm_root / "电视剧/国产剧/测试剧 (2025)").mkdir(parents=True, exist_ok=True)
        (strm_root / "电视剧/国产剧/测试剧 (2025)/ep1.strm").write_text("http://mp/redirect_url?pickcode=pc1\n", encoding="utf-8")

        with store.write() as db:
            qb.observe(db, "qb-main", ih, {"name": "测试剧", "state": "uploading", "size": 9, "downloaded": 9}, (), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, state,
                    total_bytes, downloaded_bytes, created_at, updated_at
                ) VALUES (?, 'tv:888', 'tv', '888', '测试剧', '2025', 'qb-main', ?, ?, 'M-Team', 'UPLOADED', 9, 9, ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            for i in range(3):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                        cloud_path, size, upload_status, verify_status, state, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 3, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                    """,
                    (pid, tid, f"id:{i}", str(f1), str(f1),
                     f"/影视资源/电视剧/国产剧/测试剧 (2025)/ep{i + 1}.mkv", now),
                )

        sleeps = []
        looked_up = []

        def fake_cloud(path):
            looked_up.append(path)
            if "ep2.mkv" in path:
                raise RuntimeError("HTTP 403 Forbidden: 115 触发风控限流")
            return {"exists": True, "file_id": "1", "pickcode": "pc1", "size": 3, "sha1": sha1_1, "path": path}

        res = pt_verifier.verify_pipeline_task(
            store, pid,
            cloud_lookup=fake_cloud,
            ffprobe_runner=lambda _u: {"ok": True},
            throttle_seconds=2.5,
            sleep_fn=lambda s: sleeps.append(s),
            now=now,
        )
        self.assertTrue(res["circuit_broken"])
        self.assertEqual(len(looked_up), 2)  # 第 3 个文件被熔断跳过，绝不继续打 115
        self.assertEqual(sleeps, [2.5])      # 文件间强制串行节流 2.5s

    def test_async_pt_jobs_return_immediately_and_complete(self):
        ep_dir = self.root / "async_ep"
        ep_dir.mkdir(parents=True, exist_ok=True)
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = ep_dir
        self.addCleanup(instance.stop_service)

        # 触发后台异步 Dry-Run 清理任务，立即返回 job_id
        started = instance.run_pt_cleanup({"phase": "local_temp", "dry_run": True, "async_mode": True})
        self.assertIn("job_id", started)
        self.assertEqual(started["kind"], "pt_cleanup")

        # 轮询直至完成
        deadline = time.time() + 5.0
        final = None
        while time.time() < deadline:
            final = instance.read_core_job(started["job_id"])
            if final["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["result"]["mode"], "dry_run")


if __name__ == "__main__":
    unittest.main()
