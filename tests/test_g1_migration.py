"""G1 临时迁移合同。不改候选的 MIGRATIONS，不给宿主启用 V8。"""
from pathlib import Path
import os
import subprocess
import sys
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing

from check_upgrade_matrix import rows, seed
from support import load_plugin


# 仅验证追加表、父子外键及索引的事务边界，非正式 V8 DDL。
PROBE = (
    "CREATE TABLE g1_scope(id INTEGER PRIMARY KEY, root INTEGER NOT NULL REFERENCES cloud_roots(id))",
    "CREATE TABLE g1_member(scope INTEGER REFERENCES g1_scope(id), rev INTEGER REFERENCES cloud_revisions(id))",
    "CREATE UNIQUE INDEX g1_unique ON g1_member(scope, rev)",
)


class MigrationContract(unittest.TestCase):
    def setUp(self):
        # This contract targets the V0.2.5 schema-7 host.  The unified V0.4
        # tree has 30 migrations and its historical matrix is exercised from
        # the tagged archives by check_upgrade_matrix.py.
        probe_plugin, _ = load_plugin()
        if len(probe_plugin.Store.start.__globals__["MIGRATIONS"]) != 7:
            self.skipTest("schema-7 migration contract is covered by tagged legacy archives")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        seed(self.root, 7)
        self.path = self.root / "pt115.sqlite3"
        self.backup = self.root / "pt115.pre-v7.sqlite3"
        self.plugin, _ = load_plugin()
        self.store = self.plugin.Store(self.path)
        self.addCleanup(self.store.stop)
        self.globals = self.store.start.__globals__
        self.migrations = self.globals["MIGRATIONS"]
        self.assertEqual(len(self.migrations), 7)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            self.assertEqual(len(tables), 27)
            self.original = rows(db, tables)
            for name in ("upload_events", "cloud_revisions", "torrent_tasks"):
                self.assertTrue(self.original[name])

    def check_copy(self, path, version):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(rows(db, list(self.original)), self.original)
            count = db.execute("SELECT count(*) FROM sqlite_schema WHERE name GLOB 'g1_*'").fetchone()[0]
            self.assertEqual(count, 3 if version == 8 else 0)

    def test_interruption_and_recovery(self):
        for i in range(1, len(PROBE) + 1):
            with self.subTest(after=i), patch.dict(self.globals, MIGRATIONS=self.migrations + (
                    PROBE[:i] + ("SELECT * FROM missing_g1_table",) + PROBE[i:],)):
                with self.assertRaisesRegex(sqlite3.OperationalError, "missing_g1_table"):
                    self.store.start()
                self.check_copy(self.path, 7)
                self.check_copy(self.backup, 7)
        self.store.start()
        self.store.stop()

    def test_process_exit_before_commit(self):
        child = subprocess.run([sys.executable, "-B", __file__, "--crash", str(self.path)],
                               timeout=20, check=False)
        self.assertEqual(child.returncode, 73)
        self.store.start()
        self.store.stop()
        self.check_copy(self.path, 7)
        self.check_copy(self.backup, 7)

    def test_upgrade_reopen_reject_and_restore(self):
        with patch.dict(self.globals, MIGRATIONS=self.migrations + (PROBE,)):
            for _ in range(2):
                self.store.start()
                self.store.stop()
                self.check_copy(self.path, 8)
                self.check_copy(self.backup, 7)
        with self.assertRaisesRegex(self.plugin.StoreError, "高于"):
            self.store.start()
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(self.backup, restored)
        old = self.plugin.Store(restored)
        old.start()
        old.stop()
        self.check_copy(restored, 7)
        self.check_copy(self.path, 8)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        # 子进程在提交前直接退出，确保恢复不依赖 Python 异常清理。
        plugin, _ = load_plugin()
        store = plugin.Store(Path(sys.argv[2]))
        original = store._connect

        def traced():
            db = original()
            db.set_trace_callback(lambda sql: os._exit(73) if sql == "COMMIT" else None)
            return db

        store._connect = traced
        namespace = store.start.__globals__
        with patch.dict(namespace, MIGRATIONS=namespace["MIGRATIONS"] + (PROBE,)):
            store.start()
        raise RuntimeError("未触发故障注入")
    unittest.main()
