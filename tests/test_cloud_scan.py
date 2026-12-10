from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin


plugin, _ = load_plugin()
scan = plugin.cloud_scan
index = plugin.cloud_index


def files(first, last):
    return tuple(index.Item(str(i + 100), "42", "file", f"/films/{i}.mkv", 10, 1)
                 for i in range(first, last))


class CloudScanTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = plugin.Store(Path(directory.name) / "data.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.stopping = Event()
        with self.store.write() as db:
            index.register_roots(db, (index.Root("fixture", "42", "/films", "library"),))
            self.scan = scan.enqueue(db, 1, None, "incremental", 1)
            self.assertEqual(self.scan, scan.enqueue(db, 1, None, "rescan", 2))

    def test_large_scan_overlap_and_resume(self):
        def reader(job):
            offset = int(job["cursor"] or "0")
            end = min(offset + 180, 4000)
            return scan.Page(files(max(0, offset - 5), end), str(end) if end < 4000 else None,
                             "stable", 4000, True)

        self.assertTrue(scan.scan_once(self.store, reader, 2, self.stopping))
        self.store.stop()
        self.store.start()
        remaining = sum(scan.scan_once(self.store, reader, 3 + step, self.stopping) for step in range(24))
        self.assertEqual(remaining, 22)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0], 4000)
            self.assertEqual(db.execute("SELECT state FROM cloud_scans").fetchone()[0], "complete")

    def test_omission_or_unverified_coverage(self):
        scan.scan_once(self.store, lambda _: scan.Page(files(0, 3), None, "stable", 4, True),
                       2, self.stopping)
        with self.store.write() as db:
            self.assertEqual(tuple(db.execute("SELECT state,problem FROM cloud_scans").fetchone()),
                             ("partial", "page_total_mismatch"))
            scan.enqueue(db, 1, None, "rescan", 3)
        scan.scan_once(self.store, lambda _: scan.Page(files(0, 3), None, "projection", None, False),
                       4, self.stopping)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT state FROM cloud_scans ORDER BY id DESC").fetchone()[0],
                             "partial")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0], 3)

    def test_retry_timeout_and_no_progress(self):
        def timeout(job):
            raise TimeoutError()

        scan.scan_once(self.store, timeout, 10, self.stopping)
        self.assertFalse(scan.scan_once(self.store, timeout, 11, self.stopping))
        bad = lambda _: scan.Page(files(0, 2), "repeat", "stable", 4, True)
        scan.scan_once(self.store, bad, 2011, self.stopping)
        scan.scan_once(self.store, bad, 2012, self.stopping)
        with self.store.read() as db:
            self.assertEqual(tuple(db.execute("SELECT state,problem FROM cloud_scans").fetchone()),
                             ("partial", "page_no_progress"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0], 2)

    def test_stop_does_not_checkpoint_uncommitted_page(self):
        def stop(job):
            self.stopping.set()
            return scan.Page(files(0, 2), None, "stable", 2, True)

        self.assertFalse(scan.scan_once(self.store, stop, 10, self.stopping))
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT observed FROM cloud_scan_dirs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0], 0)

    def test_conflicting_roots(self):
        with self.assertRaises(ValueError):
            scan.CloudSettings.load({"cloud_enabled": True, "cloud_roots_json": """
                [{"storage":"abc","id":"a","path":"/movies","role":"library"},
                {"storage":"abc","id":"b","path":"/movies/pending","role":"package"}]
            """})

    def test_account_change_rejects_page_and_keeps_old_objects(self):
        scan.scan_once(self.store, lambda _: scan.Page(files(0, 2), "next", "series", 4, True, "account-a"),
                       2, self.stopping)
        scan.scan_once(self.store, lambda _: scan.Page(files(2, 4), None, "series", 4, True, "account-b"),
                       3, self.stopping)
        with self.store.read() as db:
            report = plugin.cloud_queries.scan_overview(db)
            self.assertEqual(report["roots"][0]["coverage"], "invalidated")
            self.assertEqual(report["roots"][0]["account_identity"], "unknown")
            self.assertEqual(report["scans"][0]["problem"], "provider_account_changed")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0], 2)
