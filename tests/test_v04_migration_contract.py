from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

plugin, _ = load_plugin()


class V04MigrationContractTests(unittest.TestCase):
    """V0.4 活动数据库迁移、异常回滚与高版本拒绝契约（补充历史 schema-7 归档测试）。"""

    def test_v04_store_restart_preserves_schema_and_rejects_future_version(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                with store.read() as db:
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    self.assertGreaterEqual(version, 5)
                    self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                store.stop()

            # 写入未来高版本号，确认当前 V0.4 Store 拒绝降级打开且不破坏原库文件
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("PRAGMA user_version = 999")
                conn.commit()
            finally:
                conn.close()

            future_store = plugin.Store(db_path)
            with self.assertRaises(RuntimeError):
                future_store.start()

            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 999)
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            finally:
                conn.close()

    def test_v04_write_transaction_rolls_back_atomically_on_exception(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                with self.assertRaises(RuntimeError):
                    with store.write() as db:
                        plugin.cloud_index.register_roots(
                            db, (plugin.cloud_index.Root("fixture", "r1", "/pkg", "package"),)
                        )
                        raise RuntimeError("simulated_crash_before_commit")

                with store.read() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_roots").fetchone()[0], 0)
            finally:
                store.stop()
