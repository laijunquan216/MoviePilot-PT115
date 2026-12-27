import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
pt_cleanup = plugin.pt_cleanup
core_config = plugin.core_config
qb = plugin.qb
moviepilot = plugin.moviepilot


class PtV095FixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_sync_never_fails_fk_with_deep_cloud_fixture_children(self):
        now = 1796864410000
        with self.store.write() as db:
            db.execute("INSERT INTO cloud_scopes(storage) VALUES ('u115')")
            sid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_roots(scope_id, provider_id, path, role) VALUES (?, 'r1', '/pt115-index-fixture-99', 'library')",
                (sid,),
            )
            rid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_objects(scope_id, provider_id, kind, original_path, first_seen, last_seen) VALUES (?, 'o1', 'file', '/pt115-index-fixture-99/a.mkv', ?, ?)",
                (sid, now, now),
            )
            oid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_revisions(object_id, fingerprint, size, observed_at) VALUES (?, 'fp1', 100, ?)",
                (oid, now),
            )
            rev_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_links(revision_id, kind, reference, status, checked_at) VALUES (?, 'strm', '/strm/a.strm', 'verified', ?)",
                (rev_id, now),
            )
            link_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_verifications(link_id, check_kind, outcome, reason, checked_at) VALUES (?, 'exists', 'pass', 'ok', ?)",
                (link_id, now),
            )
            db.execute("INSERT INTO cloud_memberships(root_id, object_id, last_seen) VALUES (?, ?, ?)", (rid, oid, now))

        # 绝不报 FOREIGN KEY constraint failed
        res = pt_pipeline.sync_pipeline_state(self.store, now=now)
        self.assertEqual(res["real_115_writes"], 0)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_roots WHERE path LIKE '%pt115-index-fixture-%'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects WHERE original_path LIKE '%pt115-index-fixture-%'").fetchone()[0], 0)

    def test_2_old_torrents_zhuyu_and_shattered_match_strm_in_subcategories(self):
        strm_root = self.root / "strm"
        zhuyu_strm = strm_root / "电视剧/国产剧/逐玉 (2025)/Season 1/逐玉 - S01E07 - 第7集.strm"
        zhuyu_strm.parent.mkdir(parents=True, exist_ok=True)
        zhuyu_strm.write_text("http://mp/redirect_url?pickcode=zhuyu07\n", encoding="utf-8")

        shattered_strm = strm_root / "电影/外语电影/支离破碎 (2022)/支离破碎 (2022) - 2160p.H265.strm"
        shattered_strm.parent.mkdir(parents=True, exist_ok=True)
        shattered_strm.write_text("http://mp/redirect_url?pickcode=shattered\n", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(strm_root),
        })
        now = 1796864410000

        # 种子1：《逐玉》S01E07（原始文件名英文，通过 mp_observations 关联中文标题）
        ih1 = "1" * 40
        pid1 = f"qb-main:{ih1}"
        with self.store.write() as db:
            moviepilot.record(db, "tr:zy", {
                "kind": "transfer", "history_id": 501, "observed_at": now, "occurred_at": now,
                "downloader": "qb-main", "info_hash": ih1, "title": "逐玉", "media_type": "tv",
                "src": "/dl/Zhu.Yu.S01E07.2025.2160p.mkv", "dest": "/media/link/逐玉/S01E07.mkv", "success": True,
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, state, created_at, updated_at
                ) VALUES (?, '', 'tv', '', 'Zhu.Yu.S01E07', 'qb-main', ?, '天空', 'DOWNLOADED', ?, ?)
                """,
                (pid1, ih1, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, file_key, local_src_path, size, upload_status, verify_status, state, updated_at
                ) VALUES (?, 'id:0', '/dl/Zhu.Yu.S01E07.2025.2160p.mkv', 1000, 'PENDING', 'PENDING', 'DOWNLOADED', ?)
                """,
                (pid1, now),
            )
        r1 = pt_verifier.verify_pipeline_task(self.store, pid1, sync_ledger=False, now=now)
        self.assertEqual(r1["state"], "VERIFIED")

        # 种子2：《支离破碎》（中文片名在二级分类 /电影/外语电影/ 下且洗版后改名）
        ih2 = "2" * 40
        pid2 = f"qb-main:{ih2}"
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, state, created_at, updated_at
                ) VALUES (?, '', 'movie', '', '支离破碎', 'qb-main', ?, '彩虹岛', 'DOWNLOADED', ?, ?)
                """,
                (pid2, ih2, now, now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, file_key, local_src_path, size, upload_status, verify_status, state, updated_at
                ) VALUES (?, 'id:0', '/dl/Shattered.2022.1080p.mkv', 2000, 'PENDING', 'PENDING', 'DOWNLOADED', ?)
                """,
                (pid2, now),
            )
        r2 = pt_verifier.verify_pipeline_task(self.store, pid2, sync_ledger=False, now=now)
        self.assertEqual(r2["state"], "VERIFIED")

    def test_3_upgraded_movie_metadata_check_accepts_any_nfo_and_fanart(self):
        movie_dir = self.root / "strm_mjh/电影/华语电影/满江红 (2023)"
        movie_dir.mkdir(parents=True, exist_ok=True)
        # 洗版后的新 .strm 文件名与旧版 .nfo 不同，且仅有 fanart.jpg
        strm = movie_dir / "满江红 (2023) - 2160p.H265.strm"
        strm.write_text("http://mp/pc_mjh\n", encoding="utf-8")
        (movie_dir / "满江红 (2023) - 1080p.nfo").write_text("<movie/>", encoding="utf-8")
        (movie_dir / "fanart.jpg").write_bytes(b"JPG")

        meta = pt_verifier.check_companion_metadata(strm)
        self.assertTrue(meta["nfo"])
        self.assertTrue(meta["poster"])
        self.assertTrue(meta["ok"])

    def test_4_legacy_auto_cleanup_config_is_disabled_and_manual_cleanup(self):
        saved = pt_pipeline.save_pt_config(self.store, {
            "auto_cleanup_enabled": True,
            "auto_cleanup_interval_minutes": 30,
            "cleanup_timing_policy": "after_verified",
        })
        self.assertTrue(saved.auto_cleanup_enabled)
        self.assertEqual(saved.auto_cleanup_interval_minutes, 30)

        now = 1796860000000
        src = self.root / "confirmed_seed.mkv"
        src.write_bytes(b"X" * 4096)
        ih = "9" * 40
        pid = f"qb-main:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name, "state": "uploading",
                "total_size": 4096, "size": 4096, "completed": 4096, "amount_left": 0,
            }, (qb.TorrentFile("id:0", src.name, str(src), 4096, True, True),), now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            moviepilot.record(db, "tr:conf", {
                "kind": "transfer", "history_id": 990, "observed_at": now, "occurred_at": now,
                "downloader": "qb-main", "info_hash": ih, "src": str(src), "dest": "/media/c.mkv", "success": True,
            }, "event")
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    torrent_task_id, site_name, state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'movie:99', 'movie', '99', '手动勾选清理测试', 'qb-main', ?, ?, '天空', 'VERIFIED', 4096, ?, ?, ?)
                """,
                (pid, ih, tid, now, now, now),
            )
            strm_conf = self.root / "confirmed_seed.strm"
            strm_conf.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc999", encoding="utf-8")
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, size,
                    cloud_path, cloud_pickcode, strm_path, cloud_size, local_sha1, cloud_sha1,
                    upload_status, verify_status, verify_detail_json, strm_ok, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, 4096, '/cloud/confirmed_seed.mkv', 'pc999', ?, 4096, ?, ?,
                          'SUCCESS', 'VERIFIED', ?, 1, 'VERIFIED', ?)
                """,
                (
                    pid, tid, str(src), str(strm_conf),
                    hashlib.sha1(b"X" * 4096).hexdigest(),
                    hashlib.sha1(b"X" * 4096).hexdigest(),
                    json.dumps({
                        "mode": "deep",
                        "cloud_exists": True,
                        "size_ok": True,
                        "sha1_ok": True,
                        "strm": {"readable": True, "matches_cloud": True},
                    }),
                    now,
                ),
            )

        prev = pt_cleanup.preview_cleanup(self.store, phase="full", now=now + 4_000_000)
        self.assertEqual(prev["eligible_count"], 1)
        self.assertEqual(prev["items"][0]["estimated_freed_bytes"], 4096)

        # 即使传统 cleanup_enabled=False，用户在页面显式勾选 + 二次确认 (confirmed=True) 也能直接执行彻底清理
        deleted = []
        def _fake_del_v095(d, h, df):
            deleted.append(h)
            if src.exists():
                src.unlink()
            return True

        res = pt_cleanup.execute_cleanup(
            self.store, phase="full", dry_run=False, confirmed=True,
            pipeline_ids=[pid], qb_deleter=_fake_del_v095,
            now=now + 4_000_000,
        )
        self.assertEqual(res["cleaned_count"], 1)
        self.assertEqual(res["freed_bytes"], 4096)
        self.assertEqual(deleted, [ih])


if __name__ == "__main__":
    unittest.main()
