from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
store_module = plugin.store
Store = store_module.Store
StoreError = store_module.StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "pt115.sqlite3"
        self.store = Store(self.path)
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_batch_and_restart(self):
        with self.store.write() as db:
            self.assertTrue(Store.evidence(db, "test_source", "ev-1", 1, {"ok": True}))
            self.assertFalse(Store.evidence(db, "test_source", "ev-1", 2, {"ok": False}))
            Store.cursor(db, "test_source", "42", 1)
        self.store.stop()
        self.store.start()
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT cursor FROM source_streams").fetchone()[0], "42")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM evidence")

    def test_rollback_and_stable_read_snapshot(self):
        with self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"):
            with self.store.write() as db:
                Store.evidence(db, "source", "first", 1, {})
                Store.cursor(db, "source", "1", 1)
                raise sqlite3.OperationalError("database or disk is full")
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_streams").fetchone()[0], 0)
            with self.store.write() as writer:
                Store.evidence(writer, "source", "second", 2, {})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 0)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)

    def test_sqlite_full_leaves_no_committed_cursor(self):
        with self.assertRaises(sqlite3.OperationalError) as error:
            with self.store.write() as db:
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                db.execute(f"PRAGMA max_page_count={pages}")
                Store.cursor(db, "fixture", "after-event", 1)
                Store.evidence(db, "fixture", "oversize", 1, {"data": "x" * 100000})
        self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_streams").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 0)

    def test_writer_ownership(self):
        other = Store(self.path)
        self.addCleanup(other.stop)
        with self.assertRaises(StoreError):
            other.start()
        self.store.stop()
        other.start()
        with self.assertRaises(StoreError):
            with self.store.write():
                pass

    def test_upgrade_preserves_evidence_and_creates_verified_backup(self):
        old = Store(self.path.with_name("older.sqlite3"))
        self.addCleanup(old.stop)
        with patch.object(store_module, "MIGRATIONS", store_module.MIGRATIONS[:1]):
            old.start()
            with old.write() as db:
                Store.evidence(db, "fixture", "legacy", 1, {"ok": True})
            old.stop()
        old.start()
        with old.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(store_module.MIGRATIONS))
            self.assertEqual(db.execute("SELECT event_key FROM evidence").fetchone()[0], "legacy")
        backup = Store(old.path.with_name("older.pre-v1.sqlite3"))
        with backup.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT event_key FROM evidence").fetchone()[0], "legacy")

    def test_migration_rollback_and_newer_database(self):
        self.store.stop()
        with patch.object(store_module, "MIGRATIONS", store_module.MIGRATIONS + (
            ("CREATE TABLE must_roll_back(a INTEGER)", "invalid SQL"),)):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.start()
        with self.store.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(store_module.MIGRATIONS))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='must_roll_back'").fetchone())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(StoreError, "数据库版本"):
            self.store.start()
