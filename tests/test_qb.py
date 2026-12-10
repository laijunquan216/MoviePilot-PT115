from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin


plugin, _ = load_plugin()
qb = plugin.collector.poll_qb.__globals__
observe = qb["observe"]
HASH = "c" * 40


class QbTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = plugin.Store(Path(directory.name) / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.raw = {
            "hash": HASH, "total_size": 30, "size": 20, "completed": 10, "downloaded": 10,
            "state": "downloading", "save_path": "/mock/qb", "content_path": "/mock/qb/torrent",
            "added_on": 1700000000, "completion_on": -1, "amount_left": 10,
        }
        self.files = [
            {"index": 0, "name": "torrent/episode.mkv", "size": 20, "priority": 1, "progress": 0.5},
            {"index": 1, "name": "torrent/unused.mkv", "size": 10, "priority": 0, "progress": 0},
        ]

    def test_selection_counter_and_site_attribution(self):
        now = self.raw["added_on"] * 1000
        with self.store.write() as db:
            plugin.moviepilot.record(db, "key", {
                "kind": "download", "observed_at": now, "downloader": "demo", "info_hash": HASH,
                "site_name": "demo site", "action": "created", "multiplier_ppm": 500000,
            }, "event")
            project = qb["file_projection"]
            observe(db, "demo", HASH, self.raw, project(self.files, self.raw, plugin.Settings()), now + 1000)
            end = {**self.raw, "completed": 20, "downloaded": 20, "state": "uploading", "amount_left": 0}
            files = [{**self.files[0], "progress": 1}, self.files[1]]
            observe(db, "demo", HASH, end, project(files, end, plugin.Settings()), now + 2000)
            sample = db.execute("SELECT * FROM download_samples ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual((sample["status"], sample["total_bytes"], sample["selected_bytes"],
                              sample["completed_bytes"]), ("SELECTION_COMPLETE", 30, 20, 20))
            records = db.execute("SELECT * FROM pt_usage ORDER BY sample_id").fetchall()
            self.assertEqual([row["attribution"] for row in records], ["baseline", "known"])
            self.assertEqual(records[1]["estimated_bytes"], 5)
            self.assertIsNone(records[1]["actual_billed_bytes"])

    def test_task_generations_and_unknown_time(self):
        with self.store.write() as db:
            observe(db, "a", HASH, self.raw, None, 1)
            observe(db, "b", HASH, self.raw, None, 1)
            for i in range(3):
                observe(db, "a", HASH, None, None, i + 2)
            self.assertEqual(db.execute("SELECT status FROM torrent_tasks WHERE downloader='a'").fetchone()[0],
                             "MISSING")
            observe(db, "a", HASH, {**self.raw, "added_on": -1}, None, 6)
            active = db.execute("SELECT * FROM torrent_tasks WHERE downloader='a' AND generation=2").fetchone()
            self.assertIsNone(active["added_at"])
            self.assertIsNone(active["completed_at"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM torrent_tasks").fetchone()[0], 3)

    def test_estimates_and_path_validation(self):
        self.assertEqual([qb["estimate"](10, x) for x in (1000000, 500000, 0, None)],
                         [(10, 0), (5, 0), (0, 0), None])
        self.assertEqual(qb["estimate"](2**62, 500000), (2**61, 0))
        settings = plugin.Settings.load({"path_maps": "/mock/qb => /mock/mp"})
        projected = qb["file_projection"](self.files, self.raw, settings)
        self.assertEqual(projected[0].full_path, "/mock/mp/torrent/episode.mkv")
        self.assertIsNone(qb["file_projection"]([{"name": "../file"}], self.raw, settings))

    def test_failed_query_does_not_mark_missing_or_call_mutations(self):
        with self.store.write() as db:
            plugin.moviepilot.record(db, "key", {
                "kind": "download", "observed_at": 1, "downloader": "demo", "info_hash": HASH,
            }, "event")
        requests = []
        test = self
        class Reader:
            def torrents(self, hashes):
                test.assertEqual(hashes, [HASH])
                if requests:
                    raise RuntimeError("qB unavailable")
                requests.append(hashes)
                return [test.raw]
            def files(self, info_hash):
                return test.files
            def __getattr__(self, name):
                raise AssertionError(f"非查询方法调用 {name}")
        poll = qb["poll"]
        poll(self.store, "demo", plugin.Settings(), 100, Event(), lambda _: Reader())
        with self.store.write() as db:
            plugin.Store.cursor(db, "qb:demo", "", 101)
        with self.assertRaises(RuntimeError):
            poll(self.store, "demo", plugin.Settings(), 102, Event(), lambda _: Reader())
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT missing_count FROM torrent_tasks").fetchone()[0], 0)
