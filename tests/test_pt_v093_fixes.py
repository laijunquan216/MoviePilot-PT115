import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
pt_cleanup = plugin.pt_cleanup
core_config = plugin.core_config
core_ledger = plugin.core_ledger
qb = plugin.qb
moviepilot = plugin.moviepilot


class PtV093FixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_old_torrent_log_rotation_fallback_to_ledger_and_strm(self):
        strm_root = self.root / "strm"
        strm_file = strm_root / "电影/华语电影/老片 (2019)/Old.Movie.2019.mkv".replace(".mkv", ".strm")
        strm_file.parent.mkdir(parents=True, exist_ok=True)
        strm_file.write_text("http://mp/redirect_url?pickcode=pcold\n", encoding="utf-8")
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })
        core_ledger.persist_library_ledger_entries(
            self.store,
            {
                "movie:700": {
                    "work_key": "movie:700", "media_type": "movie", "tmdb_id": "700",
                    "title": "老片", "year": "2019", "season": None, "episode": None,
                    "object_id": "o700", "provider_id": "o700", "pickcode": "pcold",
                    "sha1": "", "size": 5000, "cloud_path": "/影视资源/电影/华语电影/老片 (2019)/Old.Movie.2019.mkv",
                    "rule_group": "", "priority_rank": 1, "priority_label": "P1", "pri_order": 1,
                    "strm_path": str(strm_file), "strm_status": "valid", "original_name": "Old.Movie.2019.mkv",
                    "updated_at": 1796864410000,
                }
            },
            unrecognized=0, rule_group="",
        )
        now = 1796864410000
        ih = "1" * 40
        with self.store.write() as db:
            moviepilot.record(db, "dl:old", {
                "kind": "download", "history_id": 700, "observed_at": now, "occurred_at": now,
                "downloader": "qb-main", "info_hash": ih, "media_type": "movie", "media_id": "700",
                "title": "老片", "year": "2019", "site_name": "tracker.hdsky.me",
            }, "event")
            qb.observe(db, "qb-main", ih, {
                "name": "Old.Movie.2019.mkv", "state": "uploading",
                "total_size": 5000, "size": 5000, "completed": 5000, "amount_left": 0,
                "downloaded": 5000, "uploaded": 10000, "ratio": 2.0, "seeding_time": 100000,
                "tracker": "https://tracker.hdsky.me/announce?passkey=HIDDEN",
            }, (qb.TorrentFile("id:0", "Old.Movie.2019.mkv", "/dl/Old.Movie.2019.mkv", 5000, True, True),), now)

        # 没有任何 upload_attempts（模拟日志轮转），仍自动识别为 UPLOADED
        pt_pipeline.sync_pipeline_state(self.store, now=now)
        tasks = pt_pipeline.list_pipeline_tasks(self.store)["items"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["state"], "UPLOADED")
        self.assertEqual(tasks[0]["site_name"], "天空")

    def test_2_verifier_succeeds_when_cloud_sha1_unavailable(self):
        strm_root = self.root / "strm2"
        strm_file = strm_root / "电影/test.strm"
        strm_file.parent.mkdir(parents=True, exist_ok=True)
        strm_file.write_text("http://mp/redirect_url?pickcode=pc2\n", encoding="utf-8")
        (strm_file.parent / "test.nfo").write_text("<movie/>", encoding="utf-8")
        (strm_file.parent / "poster.jpg").write_bytes(b"JPG")
        local_vid = self.root / "test.mkv"
        local_vid.write_bytes(b"1234567890")
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })
        now = 1796864410000
        ih = "2" * 40
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": "test.mkv", "state": "uploading",
                "total_size": 10, "size": 10, "completed": 10, "amount_left": 0,
            }, (qb.TorrentFile("id:0", "test.mkv", str(local_vid), 10, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    torrent_task_id, site_name, state, created_at, updated_at
                ) VALUES (?, 'movie:2', 'movie', '2', '无SHA1片', 'qb-main', ?, ?, '天空', 'UPLOADED', ?, ?)
                """,
                (pid, ih, tid, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, size,
                    upload_status, verify_status, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/影视资源/电影/test.mkv', 10, 'SUCCESS', 'PENDING', 'UPLOADED', ?)
                """,
                (pid, tid, str(local_vid), now),
            )

        # v0.9.75 19A（R13）：云端未返回 sha1 但 exists+size+pickcode+STRM 精确匹配走 pickcode_size 强证据通过
        res = pt_verifier.verify_pipeline_task(
            self.store, pid,
            cloud_lookup=lambda p: {"exists": True, "file_id": "f2", "pickcode": "pc2", "size": 10, "sha1": "", "path": p},
            ffprobe_runner=lambda _u: {"ok": True, "parsed": {"resolution": "1080p"}},
            throttle_seconds=0,
            now=now,
        )
        self.assertEqual(res["state"], "VERIFIED")
        self.assertEqual(res["verified_files"], 1)

    def test_3_hide_cloud_index_nav_and_purge_dev_artifacts(self):
        instance = plugin.PT115Orchestrator()
        nav_keys = [item["nav_key"] for item in instance.get_sidebar_nav()]
        self.assertNotIn("cloud-index", nav_keys)

        now = 1796864410000
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    save_path, state, created_at, updated_at
                ) VALUES ('pt:test:1', '', 'movie', '', '自动化清理测试片', 'qb', 'aaa', '/自动化清理测试', 'FAILED', ?, ?)
                """,
                (now, now),
            )
            db.execute("INSERT INTO cloud_scopes(storage) VALUES ('u115')")
            sid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                """
                INSERT INTO cloud_roots(scope_id, provider_id, path, role)
                VALUES (?, 'r1', '/pt115-index-fixture-01', 'library')
                """,
                (sid,),
            )
        removed = pt_pipeline.purge_dev_test_artifacts(self.store)
        self.assertEqual(removed["pt_pipeline_tasks"], 1)
        self.assertEqual(removed["cloud_roots"], 1)

    def test_4_single_stage_full_cleanup_timing_policy_and_dismiss(self):
        now = 1796860000000
        src = self.root / "seed_full.mkv"
        dest = self.root / "mp_hardlink.mkv"
        src.write_bytes(b"Z" * 8192)
        os.link(src, dest)
        ih = "4" * 40
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "uploading",
                "total_size": 8192, "size": 8192, "completed": 8192, "amount_left": 0,
                "downloaded": 8192, "uploaded": 0, "ratio": 0.0, "seeding_time": 60,
            }, (qb.TorrentFile("id:0", src.name, str(src), 8192, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            moviepilot.record(db, "tr:full", {
                "kind": "transfer", "history_id": 400, "observed_at": now, "occurred_at": now,
                "downloader": "qb-main", "info_hash": ih, "src": str(src), "dest": str(dest),
                "success": True, "transfer_mode": "link",
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    torrent_task_id, site_name, state, seeding_time_sec, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:4', 'movie', '4', '单阶段清理片', 'qb-main', ?, ?, '天空', 'VERIFIED', 60, ?, ?, ?)
                """,
                (pid, ih, tid, now, now, now),
            )
            detail = {"evidence_version": 2, "cloud_exists": True, "size_ok": True, "sha1_ok": True, "evidence_ok": True, "strm": {"readable": True}, "ffprobe": {"checked": True, "ok": True}, "metadata": {"ok": True}}
            strm_full = self.root / "seed_full.strm"
            strm_full.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc400", encoding="utf-8")
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, strm_path, size, local_sha1, cloud_sha1, cloud_size, upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, ?, '/影视资源/电影/a.mkv', 'pc400', ?, 8192, ?, ?, 8192, 'SUCCESS', 'VERIFIED', ?, 1, 1, 1, 'VERIFIED', ?)
                """,
                (
                    pid, tid, str(src), str(dest), str(strm_full),
                    hashlib.sha1(b"Z" * 8192).hexdigest(),
                    hashlib.sha1(b"Z" * 8192).hexdigest(),
                    json.dumps(detail), now,
                ),
            )

        # 策略设为 after_verified（全流程核验就绪即删）+ 显式开启自动清理，完整云端证据齐全后单阶段释放 8192B
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_enabled": True, "auto_cleanup_enabled": True, "cleanup_dry_run": False, "cleanup_timing_policy": "after_verified",
        })
        deleted_qb = []
        def _fake_del_v093(d, h, df):
            deleted_qb.append((d, h, df))
            if src.exists():
                src.unlink()
            return True

        res = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, allow_auto=True, intent="auto",
            qb_deleter=_fake_del_v093,
            now=now + 4_000_000,
        )
        self.assertEqual(res["cleaned_count"], 1)
        self.assertEqual(res["freed_bytes"], 8192)
        self.assertFalse(dest.exists())
        self.assertEqual(len(deleted_qb), 1)

        # 手动忽略异常任务
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, state, last_error, created_at, updated_at
                ) VALUES ('pt:qb:err1', '', 'movie', '', '旧报错', 'qb', '5555', '天空', 'FAILED', 'missingFiles', ?, ?)
                """,
                (now, now),
            )
        dis = pt_pipeline.dismiss_pipeline_task(self.store, "pt:qb:err1", now=now + 1000)
        self.assertTrue(dis["dismissed"])
        self.assertEqual(dis["task"]["state"], "TORRENT_CLEANED")

    def test_5_site_mapping_and_unknown_promo_never_counted_as_free(self):
        now = 1796864410000
        ih_unknown = "6" * 40
        ih_free = "7" * 40
        with self.store.write() as db:
            # 1. 无促销记录的种子（downloaded=10GB, est=0）：绝不可计为确认免费！
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, tracker_host, state, total_bytes, downloaded_bytes, uploaded_bytes,
                    estimated_pt_bytes, created_at, updated_at
                ) VALUES ('pt:qb:u', '', 'movie', '', '无促销记录片', 'qb', ?, 'tracker.ptchdbits.co', 'tracker.ptchdbits.co',
                          'SEEDING', 10000, 10000, 2000, 0, ?, ?)
                """,
                (ih_unknown, now, now),
            )
            # 2. 有明确 0x 免费记录的种子（downloaded=5GB）
            moviepilot.record(db, "dl:free", {
                "kind": "download", "history_id": 801, "observed_at": now, "occurred_at": now,
                "downloader": "qb", "info_hash": ih_free, "multiplier_ppm": 0, "raw_volume_factor": 0.0,
                "site_name": "彩虹岛",
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, tracker_host, state, total_bytes, downloaded_bytes, uploaded_bytes,
                    estimated_pt_bytes, created_at, updated_at
                ) VALUES ('pt:qb:f', '', 'movie', '', '确认免费片', 'qb', ?, '彩虹岛', 'tracker.ptchdbits.co',
                          'SEEDING', 5000, 5000, 1000, 0, ?, ?)
                """,
                (ih_free, now, now),
            )

        stats = pt_pipeline.get_site_contribution_stats(self.store)
        # tracker.ptchdbits.co 与 彩虹岛 自动合并为 1 个站点「彩虹岛」
        self.assertEqual(len(stats["sites"]), 1)
        site = stats["sites"][0]
        self.assertEqual(site["site_name"], "彩虹岛")
        self.assertEqual(site["downloaded_bytes"], 15000)
        self.assertEqual(site["confirmed_free_bytes"], 5000)
        self.assertEqual(site["unknown_promo_bytes"], 10000)
        self.assertNotEqual(site["ratio_risk"], "high")


if __name__ == "__main__":
    unittest.main()
