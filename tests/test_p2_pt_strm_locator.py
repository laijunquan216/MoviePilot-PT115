from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin

plugin, _ = load_plugin()
verify = plugin.cloud_verify
index = plugin.cloud_index
scan = plugin.cloud_scan
queries = plugin.cloud_queries

ORIGIN = "https://strm.fixture.invalid"


class P2PtStrmLocatorTests(unittest.TestCase):
    def test_verify_locator_supports_pickcode_and_pick_code_and_rejects_ambiguous(self):
        url_a = ORIGIN + verify.REDIRECT_PATH + "?pickcode=pk001"
        url_b = ORIGIN + verify.REDIRECT_PATH + "?pick_code=pk001"
        url_both = ORIGIN + verify.REDIRECT_PATH + "?pickcode=pk001&pick_code=pk001"

        self.assertEqual(verify.verify_locator(url_a, ORIGIN, "pk001"), ("pass", "pickcode_matches"))
        self.assertEqual(verify.verify_locator(url_b, ORIGIN, "pk001"), ("pass", "pickcode_matches"))
        self.assertEqual(verify.verify_locator(url_both, ORIGIN, "pk001"), ("fail", "pickcode_ambiguous"))

        inspected = verify.inspect_strm_locator(url_b, ORIGIN, "pk001")
        self.assertEqual(inspected["outcome"], "pass")
        self.assertTrue(inspected["origin_matched"])
        self.assertTrue(inspected["redirect_path_matched"])
        self.assertTrue(inspected["pickcode_matched"])

    def test_pickcode_change_invalidates_strm_and_surfaces_pt_candidates_in_detail(self):
        with TemporaryDirectory() as directory:
            store = plugin.Store(Path(directory) / "data.sqlite3")
            store.start()
            try:
                strm_file = Path(directory) / "movie.strm"
                strm_file.write_text(ORIGIN + verify.REDIRECT_PATH + "?pickcode=pk01\n")

                with store.write() as db:
                    index.register_roots(db, (index.Root("scope", "10", "/films", "pt", directory),))
                    task_id = db.execute("""
                        INSERT INTO torrent_tasks(
                            downloader, info_hash, generation, title, status, last_seen
                        ) VALUES ('qb-main', 'abc123def456', 1, 'Movie.2024', 'COMPLETED', 1)
                        RETURNING id
                    """).fetchone()[0]
                    db.execute("""
                        INSERT INTO task_files(task_id, file_key, revision, name, full_path, size, selected, complete)
                        VALUES (?, 'movie.mkv', 1, 'movie.mkv', '/local/movie.mkv', 5000, 1, 1)
                    """, (task_id,))
                    db.execute("""
                        INSERT INTO mp_observations(
                            kind, record_key, first_observed, downloader, info_hash,
                            media_source, media_id, media_type, title, year
                        ) VALUES ('download', 'dl-1', 1, 'qb-main', 'abc123def456',
                                  'themoviedb', '4242', '电影', 'Movie', '2024')
                    """)
                    db.execute("""
                        INSERT INTO upload_attempts(
                            source, task_id, file_key, revision, src, dest, result, mode, ended_at
                        ) VALUES ('p115', ?, 'movie.mkv', 1, '/local/movie.mkv', '/films/movie.mkv', 'SUCCESS', 'FAST', 2)
                    """, (task_id,))
                    scan.enqueue(db, 1, None, "incremental", 3)

                # 第一次扫描：pickcode=pk01，STRM 定位通过，PT 候选与 TMDB 事实入库
                item_v1 = index.Item("11", "10", "file", "/films/movie.mkv", 5000, 10, "a" * 40, "pk01")
                scan.scan_once(
                    store,
                    lambda _: scan.Page((item_v1,), None, "snap1", 1, True),
                    4,
                    Event(),
                    strm_origin=ORIGIN,
                )

                with store.read() as db:
                    obj_id = db.execute("SELECT id FROM cloud_objects WHERE provider_id='11'").fetchone()[0]
                    detail = queries.object_detail(db, obj_id)
                    self.assertTrue(detail["has_pickcode"])
                    self.assertEqual(detail["pickcode_status"], "present")
                    self.assertFalse(detail["pickcode_changed"])
                    self.assertEqual(len(detail["pt_candidates"]), 1)
                    cand = detail["pt_candidates"][0]
                    self.assertEqual(cand["downloader"], "qb-main")
                    self.assertEqual(cand["info_hash"], "abc123def456")
                    self.assertEqual(cand["media_id"], "4242")
                    self.assertEqual(cand["size_match"], "pass")
                    self.assertFalse(cand["cleanup_eligible"])
                    self.assertEqual(detail["strm_links"][0]["status"], "candidate")
                    self.assertEqual(detail["strm_links"][0]["checks"]["locator"]["outcome"], "pass")

                # 第二次观测：同修订文件 pickcode 变更 -> STRM 自动失效并标记 pickcode_changed
                with store.write() as db:
                    root = db.execute("SELECT * FROM cloud_roots WHERE id=1").fetchone()
                    item_v2 = index.Item("11", "10", "file", "/films/movie.mkv", 5000, 10, "a" * 40, "pk02")
                    index.observe(db, root, item_v2, 20)

                with store.read() as db:
                    detail_after = queries.object_detail(db, obj_id)
                    self.assertEqual(detail_after["pickcode_status"], "changed")
                    self.assertTrue(detail_after["pickcode_changed"])
                    self.assertEqual(detail_after["strm_links"][0]["status"], "unknown")
                    self.assertTrue(detail_after["strm_links"][0]["pickcode_changed"])
            finally:
                store.stop()
