from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

plugin, _ = load_plugin()
cloud_index = plugin.cloud_index
readonly_plan = plugin.package_readonly_plan


class V041ReadonlyPlanApiTests(unittest.TestCase):
    def test_query_readonly_plan_filters_pagination_and_sqlite_review_persistence(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                with store.write() as db:
                    cloud_index.register_roots(db, (
                        cloud_index.Root("u115-main", "pkg_root", "/PT115测试/待处理/首包01", "package"),
                        cloud_index.Root("u115-main", "lib_root", "/PT115测试/媒体库/电影", "library"),
                    ))
                    pkg_root = db.execute("SELECT * FROM cloud_roots WHERE role='package'").fetchone()
                    lib_root = db.execute("SELECT * FROM cloud_roots WHERE role='library'").fetchone()
                    # 1. 跨库精确重复视频
                    cloud_index.observe(
                        db, pkg_root,
                        cloud_index.Item("p1", "pkg_root", "file", "/PT115测试/待处理/首包01/Alpha (2024).mkv",
                                         5000, 10, "a" * 40, "pk1", "mp_u115_fileitem"),
                        100,
                    )
                    cloud_index.observe(
                        db, lib_root,
                        cloud_index.Item("l1", "lib_root", "file", "/PT115测试/媒体库/电影/Alpha (2024).mkv",
                                         5000, 10, "a" * 40, "pk2", "mp_u115_fileitem"),
                        100,
                    )
                    # 2. 未匹配视频（待人工核验）
                    cloud_index.observe(
                        db, pkg_root,
                        cloud_index.Item("p2", "pkg_root", "file", "/PT115测试/待处理/首包01/Beta (2025).mkv",
                                         8000, 10, "b" * 40, "pk3", "mp_u115_fileitem"),
                        100,
                    )
                    # 3. 旧刮削元数据（默认忽略）
                    cloud_index.observe(
                        db, pkg_root,
                        cloud_index.Item("p3", "pkg_root", "file", "/PT115测试/待处理/首包01/movie.nfo",
                                         256, 10, "c" * 40, "pk4", "mp_u115_fileitem"),
                        100,
                    )

                with store.read() as db:
                    full = readonly_plan.query_readonly_plan(db)
                    self.assertTrue(full["readonly"])
                    self.assertEqual(full["writes"], 0)
                    self.assertEqual(full["indexed_counts"]["total_files"], 4)
                    self.assertEqual(full["filtered_total"], 3)
                    self.assertEqual(full["review_counts"], {"pending": 3, "approved": 0, "needs_revision": 0})

                    only_skip = readonly_plan.query_readonly_plan(db, action="skip")
                    self.assertEqual(only_skip["filtered_total"], 2)
                    only_review = readonly_plan.query_readonly_plan(db, action="review")
                    self.assertEqual(only_review["filtered_total"], 1)
                    review_oid = only_review["items"][0]["object_id"]

                # 持久化人工复核状态，拒绝包含敏感凭据的备注
                with self.assertRaises(ValueError):
                    readonly_plan.save_readonly_review(store, review_oid, "approved", "cookie=secret")
                with self.assertRaises(ValueError):
                    readonly_plan.save_readonly_review(store, review_oid, "invalid_status")

                saved = readonly_plan.save_readonly_review(store, review_oid, "approved", "核验通过", now=200)
                self.assertEqual(saved["status"], "approved")
                self.assertFalse(saved["allowed"])
                self.assertEqual(saved["writes"], 0)
            finally:
                store.stop()

            # 重启 SQLite 验证复核状态完整回读
            store2 = plugin.Store(db_path)
            store2.start()
            try:
                with store2.read() as db:
                    approved = readonly_plan.query_readonly_plan(db, review_status="approved")
                    self.assertEqual(approved["filtered_total"], 1)
                    self.assertEqual(approved["items"][0]["review_note"], "核验通过")
                    self.assertEqual(approved["review_counts"], {"pending": 2, "approved": 1, "needs_revision": 0})
            finally:
                store2.stop()
