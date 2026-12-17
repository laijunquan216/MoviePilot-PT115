from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
module = plugin.store
# The offline loader restores the module table. Load related modules with the store package.
index = plugin.cloud_index


class CloudIndexTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = module.Store(Path(directory.name) / "data.sqlite3")
        self.addCleanup(self.store.stop)

    def test_v4_upgrade_and_failed_v5_retry(self):
        migrations = module.MIGRATIONS
        with patch.object(module, "MIGRATIONS", migrations[:4]):
            self.store.start()
            with self.store.write() as db:
                module.Store.cursor(db, "fixture", "12", 1)
                db.execute("""
                    INSERT INTO upload_attempts(source,result,mode) VALUES ('fixture','SUCCESS','UNKNOWN')
                """)
            self.store.stop()
        with patch.object(module, "MIGRATIONS", migrations[:4] + (migrations[4] + ("INVALID SQL",),)):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.start()
        with self.store.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='cloud_objects'").fetchone())
        self.store.start()
        with self.store.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(module.MIGRATIONS))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT cursor FROM source_streams").fetchone()[0], "12")
            self.assertEqual(db.execute("SELECT count(*) FROM upload_attempts").fetchone()[0], 1)
        backup = module.Store(self.store.path.with_name("data.pre-v4.sqlite3"))
        with backup.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT cursor FROM source_streams").fetchone()[0], "12")

    def test_move_revision_unknown_and_account_identity(self):
        self.store.start()
        with self.store.write() as db:
            index.register_roots(db, (index.Root("one", "10", "/films", "library"),
                                      index.Root("two", "10", "/films", "library")))
            first, second = db.execute("SELECT * FROM cloud_roots ORDER BY id").fetchall()
            digest = "f" * 40
            oid, rev = index.observe(db, first, index.Item("11", "10", "file", "/films/a.mkv", 5, 1, digest, sha1_source="mp_u115_fileitem"), 1)
            moved, same = index.observe(db, first, index.Item("11", "10", "file", "/films/b.mkv", 5, 1, digest, sha1_source="mp_u115_fileitem"), 2)
            self.assertEqual((moved, same), (oid, rev))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_paths").fetchone()[0], 2)
            other, _ = index.observe(db, second, index.Item("11", "10", "file", "/films/a.mkv", 5, 1, digest, sha1_source="mp_u115_fileitem"), 3)
            self.assertNotEqual(other, oid)
            self.assertEqual(index.duplicate_count(db, rev), 1)
            _, no_digest = index.observe(db, first, index.Item("11", "10", "file", "/films/b.mkv", 5, 1), 4)
            self.assertIsNone(index.duplicate_count(db, no_digest))
            _, replaced = index.observe(db, first, index.Item("11", "10", "file", "/films/b.mkv", 5, 2), 5)
            self.assertNotEqual(replaced, rev)
            self.assertIsNone(index.duplicate_count(db, replaced))
            self.assertEqual(db.execute("SELECT original_path FROM cloud_objects WHERE id=?", (oid,)).fetchone()[0],
                             "/films/a.mkv")

    def test_legacy_digest_cannot_count_as_certain_duplicate(self):
        self.store.start()
        with self.store.write() as db:
            index.register_roots(db, (index.Root("one", "10", "/films", "library"),))
            root = db.execute("SELECT * FROM cloud_roots").fetchone()
            _, old = index.observe(db, root, index.Item("11", "10", "file", "/films/a.mkv", 10, 1, "b" * 40), 1)
            _, new = index.observe(db, root, index.Item("12", "10", "file", "/films/b.mkv", 10, 1, "b" * 40,
                                                       sha1_source="mp_u115_fileitem"), 2)
            self.assertIsNone(index.duplicate_count(db, old))
            self.assertEqual(index.duplicate_count(db, new), 0)

    def test_failed_v6_migration_restores_v5_scope(self):
        migrations = module.MIGRATIONS
        with patch.object(module, "MIGRATIONS", migrations[:5]):
            self.store.start()
            with self.store.write() as db:
                index.register_roots(db, (index.Root("one", "10", "/films", "library"),))
            self.store.stop()
        with patch.object(module, "MIGRATIONS", migrations[:5] + (migrations[5] + ("INVALID SQL",),)):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.start()
        with self.store.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='cloud_scope_accounts'").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM cloud_roots").fetchone()[0], 1)
