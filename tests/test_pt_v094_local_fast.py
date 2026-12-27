from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_verifier = plugin.pt_verifier
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
core_config = plugin.core_config
qb = plugin.qb
moviepilot = plugin.moviepilot


class PtV094LocalFastTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_local_fast_movie_requires_cloud_evidence_before_cleanup(self):
        strm_root = self.root / "strm"
        # 模拟大包洗版替换后的新版 .strm（文件名与原种子完全不同，体积也不同）
        upgraded_strm = strm_root / "电影/华语电影/流浪地球 (2019)/流浪地球 (2019) - 2160p.H265.strm"
        upgraded_strm.parent.mkdir(parents=True, exist_ok=True)
        upgraded_strm.write_text("http://mp/redirect_url?pickcode=upgraded4k\n", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })
        now = 1796860000000
        ih = "a" * 40
        pid = f"qb-main:{ih}"
        src = self.root / "The.Wandering.Earth.2019.1080p.mkv"
        src.write_bytes(b"OLD1080P")
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "uploading",
                "total_size": 8, "size": 8, "completed": 8, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 8, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            moviepilot.record(db, "tr:we", {
                "kind": "transfer", "history_id": 901, "observed_at": now, "occurred_at": now,
                "downloader": "qb-main", "info_hash": ih, "src": str(src), "dest": "/media/we.mkv",
                "success": True, "transfer_mode": "link",
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year, downloader, info_hash,
                    torrent_task_id, site_name, state, created_at, updated_at
                ) VALUES (?, 'movie:535167', 'movie', '535167', '流浪地球', '2019', 'qb-main', ?, ?, '天空', 'DOWNLOADED', ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, size,
                    upload_status, verify_status, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, 8, 'PENDING', 'PENDING', 'DOWNLOADED', ?)
                """,
                (pid, tid, str(src), now),
            )

        t0 = time.monotonic()
        # 默认纯本地毫秒级核对（不传 cloud_lookup，enable_ffprobe 默认 False）
        res = pt_verifier.verify_pipeline_task(self.store, pid, sync_ledger=False, now=now)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(res["mode"], "local_fast")
        self.assertEqual(res["state"], "VERIFIED")
        self.assertEqual(res["local_matched_files"], 1)
        self.assertEqual(res["cloud_verified_files"], 0)
        self.assertEqual(res["total_files"], 1)

        # 真正缺少云端存在、大小和 STRM 匹配证据时不得进入完整清理。
        with self.store.write() as db:
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET upload_status='SUCCESS', verify_detail_json=?
                WHERE pipeline_id=?
                """,
                ('{"mode":"local_fast","cloud_exists":false,"size_ok":false,"sha1_ok":false,"sha1_mode":"local_fast_skipped","strm":{"exists":true,"readable":true,"matches_cloud":false}}', pid),
            )
        pt_pipeline.save_pt_config(self.store, {"cleanup_timing_policy": "after_verified"})
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=now + 4_000_000)
        self.assertFalse(ev["eligible"], ev["blocked_reasons"])
        blocked = {gate["key"] for gate in ev["gates"] if not gate["passed"]}
        self.assertIn("cloud_exists_and_size_match", blocked)

    def test_2_local_fast_tv_partial_episodes_blocks_cleanup_until_full(self):
        strm_root = self.root / "strm_tv"
        show_dir = strm_root / "电视剧/国产剧/庆余年 (2019)/Season 1"
        show_dir.mkdir(parents=True, exist_ok=True)
        # 仅写入 2 集 STRM（总共 3 集，缺第 3 集）
        (show_dir / "庆余年 - S01E01.strm").write_text("http://mp/pc1\n", encoding="utf-8")
        (show_dir / "庆余年 - S01E02.strm").write_text("http://mp/pc2\n", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })
        now = 1796860000000
        ih = "b" * 40
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": "庆余年", "state": "uploading",
                "total_size": 300, "size": 300, "completed": 300, "amount_left": 0,
            }, (
                qb.TorrentFile("id:0", "S01E01.mkv", "/dl/S01E01.mkv", 100, True, True),
                qb.TorrentFile("id:1", "S01E02.mkv", "/dl/S01E02.mkv", 100, True, True),
                qb.TorrentFile("id:2", "S01E03.mkv", "/dl/S01E03.mkv", 100, True, True),
            ), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year, downloader, info_hash,
                    torrent_task_id, site_name, state, created_at, updated_at
                ) VALUES (?, 'tv:95001', 'tv', '95001', '庆余年', '2019', 'qb-main', ?, ?, '天空', 'UPLOADED', ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            for idx in range(1, 4):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, size,
                        upload_status, verify_status, state, updated_at
                    ) VALUES (?, ?, ?, ?, 100, 'PENDING', 'PENDING', 'DOWNLOADED', ?)
                    """,
                    (pid, tid, f"id:{idx - 1}", f"/dl/QingYuNian.S01E0{idx}.mkv", now),
                )

        # 2/3 集就绪：绝不可判 VERIFIED，清晰报告「本地匹配 2/3 集（待云端核实）」且严格禁止清理
        res_partial = pt_verifier.verify_pipeline_task(self.store, pid, sync_ledger=False, now=now)
        self.assertNotEqual(res_partial["state"], "VERIFIED")
        self.assertEqual(res_partial["ready_summary"], "本地匹配 2/3 集（待云端核实）")
        ev_partial = pt_cleanup.evaluate_cleanup_gates(self.store, pid, phase="full", now=now + 4_000_000)
        self.assertFalse(ev_partial["eligible"])
        self.assertIn("2/3", ev_partial["summary_reason"])

        # 补齐第 3 集 STRM 后：3/3 全部就绪，自动流转 VERIFIED
        (show_dir / "庆余年 - S01E03.strm").write_text("http://mp/pc3\n", encoding="utf-8")
        res_full = pt_verifier.verify_pipeline_task(self.store, pid, sync_ledger=False, now=now + 1000)
        self.assertEqual(res_full["state"], "VERIFIED")
        self.assertEqual(res_full["ready_summary"], "本地匹配 3/3 集（待云端核实）")

    def test_3_dismiss_never_blocks_on_background_writable_store(self):
        ep_dir = self.root / "dismiss_ep"
        ep_dir.mkdir(parents=True, exist_ok=True)
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = ep_dir
        self.addCleanup(instance.stop_service)

        now = 1796860000000
        with instance._writable_store() as store:
            with store.write() as db:
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                        site_name, state, last_error, created_at, updated_at
                    ) VALUES ('pt:qb:locktest', '', 'movie', '', '锁测试异常', 'qb', 'deadbeef', '天空', 'FAILED', 'missingFiles', ?, ?)
                    """,
                    (now, now),
                )

        entered = threading.Event()
        release = threading.Event()

        def long_background_holder():
            with instance._writable_store():
                entered.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=long_background_holder, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0))
        try:
            t0 = time.monotonic()
            out = instance.dismiss_pt_task("pt:qb:locktest")
            dt = time.monotonic() - t0
            self.assertTrue(out["dismissed"])
            # 绝不等待后台长任务释放 _lifecycle 锁（<0.5s 立即返回，彻底消除 504）
            self.assertLess(dt, 0.5)
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_4_upload_attempt_is_projected_before_verification(self):
        now = 1796860000000
        ih = "c" * 40
        pid = f"qb-main:{ih}"
        src = self.root / "projection.mkv"
        src.write_bytes(b"projection")
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "uploading", "total_size": 10,
                "size": 10, "completed": 10, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 10, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader,
                    info_hash, torrent_task_id, state, created_at, updated_at
                ) VALUES (?, 'movie:projection', 'movie', '1', '投影测试', 'qb-main', ?, ?, 'UPLOADED', ?, ?)
                """, (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, size,
                    upload_status, verify_status, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, 10, 'PENDING', 'PENDING', 'DOWNLOADED', ?)
                """, (pid, tid, str(src), now),
            )
            revision = db.execute(
                "SELECT revision FROM task_files WHERE task_id=? AND file_key='id:0' ORDER BY revision DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            db.execute(
                """
                INSERT INTO upload_attempts(
                    source, src, dest, result, mode, ended_at, task_id, file_key, revision
                ) VALUES ('test', ?, '/影视资源/投影测试.mkv', 'SUCCESS', 'INSTANT', ?, ?, 'id:0', ?)
                """, (str(src), now, tid, revision),
            )

        self.assertEqual(pt_pipeline.sync_pipeline_upload_projection(self.store, pid, now=now + 1), 1)
        with self.store.read() as db:
            row = db.execute(
                "SELECT upload_status, cloud_path FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)
            ).fetchone()
        self.assertEqual(row["upload_status"], "SUCCESS")
        self.assertEqual(row["cloud_path"], "/影视资源/投影测试.mkv")

    def test_5_cloud_verify_mode_does_not_use_local_fast(self):
        now = 1796860000000
        ih = "d" * 40
        pid = f"qb-main:{ih}"
        src = self.root / "cloud_mode.mkv"
        src.write_bytes(b"cloud-mode")
        strm_root = self.root / "cloud_strm"
        strm = strm_root / "电影/云端模式.strm"
        strm.parent.mkdir(parents=True, exist_ok=True)
        strm.write_text("http://mp/redirect_url?pickcode=pc-cloud\n", encoding="utf-8")
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"], "local_strm_root": str(strm_root),
        })
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "uploading", "total_size": 10,
                "size": 10, "completed": 10, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 10, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader,
                    info_hash, torrent_task_id, state, created_at, updated_at
                ) VALUES (?, 'movie:cloud', 'movie', '2', '云端模式', 'qb-main', ?, ?, 'UPLOADED', ?, ?)
                """, (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                    upload_status, verify_status, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/影视资源/云端模式.mkv', 10, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                """, (pid, tid, str(src), now),
            )
        res = pt_verifier.verify_pipeline_task(
            self.store, pid, local_fast=False, enable_ffprobe=False, sync_ledger=False,
            cloud_lookup=lambda path: {
                "exists": True, "file_id": "cloud-id", "pickcode": "pc-cloud",
                "size": 10, "sha1": "", "path": path,
            }, now=now,
        )
        self.assertEqual(res["mode"], "strict")
        with self.store.read() as db:
            row = db.execute(
                "SELECT cloud_fileid, cloud_size, verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?",
                (pid,),
            ).fetchone()
        self.assertEqual(row["cloud_fileid"], "cloud-id")
        self.assertEqual(row["cloud_size"], 10)
        self.assertNotEqual(__import__("json").loads(row["verify_detail_json"]).get("mode"), "local_fast")


if __name__ == "__main__":
    unittest.main()
