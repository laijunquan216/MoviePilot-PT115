from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
import sys
import sqlite3
from unittest.mock import patch

from support import load_plugin

plugin, _ = load_plugin()
scan = plugin.cloud_scan
index = plugin.cloud_index
from importlib import import_module

duplicate_groups = plugin.cloud_queries.duplicate_groups
with patch.dict(sys.modules, {"pt115orchestrator": plugin, "pt115orchestrator.cloud_scan": scan,
                              "pt115orchestrator.cloud_index": index}):
    native = import_module("pt115orchestrator.native_provider")
    project, ProbeStop = native.project, native.ProbeStop


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = plugin.Store(Path(tmp.name) / "index.sqlite3")
        self.addCleanup(self.store.stop)
        self.store.start()
        self.event = Event()
        with self.store.write() as db:
            index.register_roots(db, (index.Root("fixture", "42", "/films", "library"),
                                      index.Root("other", "42", "/films", "library")), native=True)

    def start(self, root=2, now=1):
        with self.store.write() as db:
            return scan.enqueue(db, root, None, "rescan", now)

    @staticmethod
    def page(job, count=201, account="71", duplicate=False, reverse=False):
        offset = int(job["cursor"] or 0)
        end = min(offset+scan.PAGE_SIZE, count)
        ids = range(count - offset - 1, count - end - 1, -1) if reverse else range(offset, end)
        items = tuple(index.Item(str(1000+i if not duplicate else 1000), "42", "file",
                                 f"/films/{i}.mkv", 10, 0, "a"*40, None,
                                 "host_u115_open_list") for i in ids)
        return scan.Page(items, None if end == count else str(end), None, count, False, account,
                         scan.NativeReceipt(offset, scan.PAGE_SIZE, count, end == count), 3)

    def test_cold_public_lookup_then_existing_client(self):
        from unittest.mock import Mock
        host = Mock()
        host.client_type.get_existing_instances.return_value = []
        initialize = Mock()
        reader = native.NativeReader(12, self.event, lambda: host, initialize)
        with patch.object(native, "client_preflight", side_effect=[({}, "existing_exact_client_unavailable"),
                          ({}, None), ({}, None)]), patch.object(native, "resolve_client"), patch.object(native, "NativeSession"):
            reader.session("fixture", "/films")
            reader.session("fixture", "/films")
        initialize.assert_called_once_with("fixture", "/films")
        self.assertEqual(reader.calls, 0)

    def test_dual_observation_keeps_independent_scopes(self):
        with self.store.write() as db:
            for root in db.execute("SELECT * FROM cloud_roots WHERE id<=3"):
                index.observe(db, root, index.Item("100", "42", "file", "/films/a.mkv", 10, 0, "a"*40,
                              sha1_source="host_u115_open_list" if root["id"] == 2 else None), 1)
            db.execute("INSERT INTO cloud_scope_accounts VALUES(2,'fixture',1,0)")
            rows = plugin.cloud_queries.query_index(db, 1, 10)["items"]
            self.assertEqual(sum(bool(row["parallel_observation"]) for row in rows), 2)
            self.assertIsNone(next(row for row in rows if row["storage"] == "other")["parallel_observation"])
            self.assertEqual(duplicate_groups(db)["items"], [])
            db.execute("INSERT INTO cloud_scope_accounts VALUES(1,'different',1,0)")
            self.assertFalse(any(row["parallel_observation"] for row in plugin.cloud_queries.query_index(db, 1, 10)["items"]))
            db.execute("DELETE FROM cloud_scope_accounts WHERE scope_id=1")
            db.execute("UPDATE cloud_scope_accounts SET invalidated=1")
            self.assertFalse(any(row["parallel_observation"] for row in plugin.cloud_queries.query_index(db, 1, 10)["items"]))

    def test_rpm_slots_and_warm_charge(self):
        from unittest.mock import Mock
        clock = [100]
        delays = []

        def wait(seconds):
            delays.append(seconds)
            clock[0] += seconds
            return False

        stop = Mock()
        stop.wait.side_effect = wait
        reader = native.NativeReader(12, stop, initialize=Mock())
        host = Mock()
        host.client_type.get_existing_instances.return_value = []
        client = Mock()
        client._request_api.return_value = {"state": True, "code": 0}
        with patch.object(native, "monotonic", lambda: clock[0]), patch.object(
                native.NativeSession, "current_marker", return_value=("fixture", 0)), patch.object(
                native.NativeSession, "check"):
            reader.warm(host, "fixture", "/films")
            session = native.NativeSession(reader, host, "fixture", client)
            for _ in range(13):
                session.get(native.USER)
        self.assertEqual(delays, [0, 20] + [5] * 12)
        self.assertEqual(reader.calls, 13)
        self.assertEqual(client._request_api.call_count, 13)

    def test_checkpoint_reopen_c2_c3(self):
        target = self.start()
        self.assertTrue(scan.scan_once(self.store, self.page, 2, self.event))
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT coverage_level FROM cloud_scans").fetchone()[0], 1)
        self.store.stop()
        self.store.start()
        scan.scan_once(self.store, self.page, 3, self.event)
        with self.store.read() as db:
            self.assertEqual(tuple(db.execute("SELECT state,coverage_level,native_requests FROM cloud_scans WHERE id=?",
                                              (target,)).fetchone()), ("complete", 2, 6))
            self.assertEqual(db.execute("SELECT count(*) FROM cloud_native_pages").fetchone()[0], 2)
        self.start(now=4)
        scan.scan_once(self.store, self.page, 5, self.event)
        scan.scan_once(self.store, self.page, 6, self.event)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT max(coverage_level) FROM cloud_scans").fetchone()[0], 3)

    def test_equal_counts_different_manifest_remain_c2(self):
        self.start()
        scan.scan_once(self.store, lambda job: self.page(job, count=3), 2, self.event)
        self.start(now=3)
        scan.scan_once(self.store, lambda job: self.page(job, count=3, reverse=True), 4, self.event)
        with self.store.read() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT coverage_level FROM cloud_scans")], [2, 2])

    def test_duplicate_entries_rollback_page(self):
        self.start()
        scan.scan_once(self.store, lambda job: self.page(job, duplicate=True), 2, self.event)
        with self.store.read() as db:
            self.assertEqual(tuple(db.execute("SELECT coverage_level,problem FROM cloud_scans").fetchone()),
                             (0, "native_duplicate_entry"))
            self.assertEqual(db.execute("SELECT count(*) FROM cloud_objects").fetchone()[0], 0)

    def test_account_changed_and_account_isolated_duplicates(self):
        self.start()
        scan.scan_once(self.store, lambda job: self.page(job, count=2), 2, self.event)
        self.start(root=4, now=3)
        scan.scan_once(self.store, lambda job: self.page(job, count=2, account="72"), 4, self.event)
        with self.store.read() as db:
            groups = duplicate_groups(db)["items"]
            self.assertEqual([(g["storage"], g["files"]) for g in groups], [("fixture", 2), ("other", 2)])
        self.start(now=5)
        scan.scan_once(self.store, lambda job: self.page(job, count=2, account="72"), 6, self.event)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT problem FROM cloud_scans ORDER BY id DESC").fetchone()[0],
                             "provider_account_changed")
            self.assertEqual([g["storage"] for g in duplicate_groups(db)["items"]], ["other"])

    def test_paused_checkpoint_and_bad_provider_parent(self):
        target = self.start()
        scan.scan_once(self.store, self.page, 2, self.event)
        with self.store.write() as db:
            db.execute("UPDATE cloud_scans SET paused=1 WHERE id=?", (target,))
        self.assertFalse(scan.scan_once(self.store, self.page, 3, self.event))
        with self.store.write() as db:
            db.execute("UPDATE cloud_scans SET paused=0 WHERE id=?", (target,))
        self.assertTrue(scan.scan_once(self.store, self.page, 4, self.event))
        with self.assertRaises(ProbeStop):
            project({"fc": "1", "pid": "99"}, 42, "/films")

    def test_pause_during_native_read_accounts_calls_without_accepting_page(self):
        target = self.start()
        def pause(job):
            with self.store.write() as db:
                db.execute("UPDATE cloud_scans SET paused=1 WHERE id=?", (target,))
            return self.page(job)
        self.assertFalse(scan.scan_once(self.store, pause, 2, self.event))
        with self.store.write() as db:
            row = plugin.cloud_queries.scan_overview(db)["scans"][0]
            self.assertEqual((row["reader_batches"], row["committed_pages"], row["native_requests"]), (1, 0, 3))
            self.assertIsNone(db.execute("SELECT cursor FROM cloud_scan_dirs").fetchone()[0])
            db.execute("UPDATE cloud_scans SET paused=0 WHERE id=?", (target,))
        self.assertTrue(scan.scan_once(self.store, self.page, 3, self.event))
        with self.store.read() as db:
            row = plugin.cloud_queries.scan_overview(db)["scans"][0]
            self.assertEqual((row["reader_batches"], row["committed_pages"], row["native_requests"]), (2, 1, 6))

    def test_failed_v7_rolls_back_schema_and_keeps_v6_snapshot(self):
        path = self.store.path.with_name("migration.sqlite3")
        subject = plugin.Store(path)
        owners = plugin.Store._migrate.__globals__
        migrations = owners["MIGRATIONS"]
        with patch.dict(owners, {"MIGRATIONS": migrations[:6]}):
            subject.start()
            with subject.write() as db:
                db.execute("INSERT INTO cloud_scopes(storage) VALUES ('legacy')")
            subject.stop()
        with patch.dict(owners, {"MIGRATIONS": (*migrations[:6], (*migrations[6], "INVALID"))}):
            with self.assertRaises(sqlite3.OperationalError):
                subject.start()
        with subject.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='cloud_native_pages'").fetchone())
            self.assertEqual(db.execute("SELECT storage FROM cloud_scopes").fetchone()[0], "legacy")
        snapshot = plugin.Store(path.with_name("migration.pre-v6.sqlite3"))
        with snapshot.read() as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
        subject.start()
        subject.stop()

    def test_missing_sha1_keeps_unknown(self):
        item = project({"fc": "1", "pid": "42", "fid": "43", "fn": "样本.mkv", "fs": "12"}, 42, "/films")
        self.assertIsNone(item.sha1)
        self.assertEqual(item.size, 12)
