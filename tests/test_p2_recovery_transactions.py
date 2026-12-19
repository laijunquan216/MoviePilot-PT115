from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin

plugin, _ = load_plugin()
scan = plugin.cloud_scan
index = plugin.cloud_index
preflight = plugin.package_preflight


class P2RecoveryTransactionTests(unittest.TestCase):
    def test_scan_pause_restart_resume_and_error_page_atomic_rollback(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                with store.write() as db:
                    index.register_roots(db, (index.Root("fixture", "root1", "/pkg", "package"),))
                    scan_id = scan.enqueue(db, 1, None, "incremental", 10)

                # 第一页：发现子目录 sub1 与 1 个文件
                page1 = scan.Page(
                    (
                        index.Item("sub1", "root1", "dir", "/pkg/sub1", None, 1),
                        index.Item("f1", "root1", "file", "/pkg/f1.mkv", 100, 1, "a" * 40, "pk1"),
                    ),
                    None,
                    "snap1",
                    2,
                    True,
                )
                self.assertTrue(scan.scan_once(store, lambda _: page1, 20, Event()))

                # 暂停扫描后模拟进程重启
                with store.write() as db:
                    self.assertTrue(scan.set_scan_paused(db, scan_id, True, 25))
                store.stop()

                store = plugin.Store(db_path)
                store.start()
                # 暂停状态下不推进任何目录
                self.assertFalse(scan.scan_once(store, lambda _: page1, 30, Event()))

                # 恢复扫描；注入一页包含非法项触发 CoverageError，验证整页事务回滚不泄漏半截文件
                with store.write() as db:
                    self.assertTrue(scan.set_scan_paused(db, scan_id, False, 35))

                bad_page = scan.Page(
                    (
                        index.Item("f2", "sub1", "file", "/pkg/sub1/f2.mkv", 200, 1, "b" * 40, "pk2"),
                        # 路径不在 /pkg/sub1 下，必然触发 invalid_item 导致整页回滚
                        index.Item("bad", "sub1", "file", "/other/bad.mkv", 200, 1, "c" * 40, "pk3"),
                    ),
                    None,
                    "snap2",
                    2,
                    True,
                )
                self.assertTrue(scan.scan_once(store, lambda _: bad_page, 40, Event()))
                with store.read() as db:
                    # f2 必须随整页事务一起回滚，不得落盘
                    self.assertIsNone(db.execute("SELECT 1 FROM cloud_objects WHERE provider_id='f2'").fetchone())
                    self.assertEqual(db.execute("SELECT problem FROM cloud_scans WHERE id=?", (scan_id,)).fetchone()[0], "invalid_item")

                # 重新入队后正常续扫完成
                with store.write() as db:
                    scan2 = scan.enqueue(db, 1, None, "rescan", 50)
                good_sub = scan.Page(
                    (index.Item("f2", "sub1", "file", "/pkg/sub1/f2.mkv", 200, 1, "b" * 40, "pk2"),),
                    None,
                    "snap3",
                    1,
                    True,
                )
                self.assertTrue(scan.scan_once(store, lambda j: page1 if j["provider_id"] == "root1" else good_sub, 60, Event()))
                self.assertTrue(scan.scan_once(store, lambda j: page1 if j["provider_id"] == "root1" else good_sub, 70, Event()))
                with store.read() as db:
                    self.assertEqual(db.execute("SELECT state FROM cloud_scans WHERE id=?", (scan2,)).fetchone()[0], "complete")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_objects WHERE kind='file'").fetchone()[0], 2)
            finally:
                store.stop()

    def test_persistent_executor_readonly_gate_crash_resume_and_rollback_restart(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                # 1. 只读预检计划（allowed=False）绝不执行
                readonly_plan = preflight.build([{
                    "object_id": 1,
                    "target": "/影视资源/电影/A (2024)/A (2024).mkv",
                    "version_advice": {"action": "add"},
                    "conflicts": [],
                    "realtime_source_verified": True,
                    "target_authorized": True,
                    "write_authorized": True,
                    "actual_eligible": True,
                }])
                applied_readonly = []
                ro_exec = preflight.PersistentExecutor(store, "readonly-plan-1", retries=0)
                ro_exec.run(readonly_plan, lambda k, item: applied_readonly.append(k))
                self.assertEqual(applied_readonly, [])
                self.assertEqual(ro_exec.checkpoint["done"], [])

                # 2. 模拟受控计划中途失败 + 重启恢复（幂等，不重复执行已完成项）
                sim_plan = {
                    "1": {"allowed": True, "conflicts": []},
                    "2": {"allowed": True, "conflicts": []},
                    "3": {"allowed": True, "conflicts": []},
                }
                applied = []
                fail_once = {"2": True}

                def apply_with_crash(key, item):
                    if key == "2" and fail_once["2"]:
                        fail_once["2"] = False
                        raise RuntimeError("transient_error")
                    applied.append(key)

                exec1 = preflight.PersistentExecutor(store, "sim-plan-1", retries=0)
                exec1.run(sim_plan, apply_with_crash)
                self.assertEqual(applied, ["1", "3"])
                self.assertEqual(exec1.checkpoint["done"], ["1", "3"])
                self.assertEqual(exec1.checkpoint["failed"], ["2"])

                # 重启数据库，确认从 SQLite 精确回读检查点并只补跑未完成项 "2"
                store.stop()
                store = plugin.Store(db_path)
                store.start()

                exec2 = preflight.PersistentExecutor(store, "sim-plan-1", retries=0)
                self.assertEqual(exec2.checkpoint["done"], ["1", "3"])
                resumed = []
                exec2.run(sim_plan, lambda k, item: resumed.append(k))
                self.assertEqual(resumed, ["2"])
                self.assertEqual(exec2.checkpoint["done"], ["1", "3", "2"])

                # 3. 逆序回滚：冲突项记入 unknown，其余按逆序回滚并持久化，重启后仍可回读
                sim_plan["3"]["unknown"] = True
                reverted = []
                exec2.rollback(sim_plan, lambda k, item: reverted.append(k))
                self.assertEqual(reverted, ["2", "1"])
                self.assertEqual(exec2.checkpoint["done"], [])
                self.assertEqual(exec2.checkpoint["unknown"], ["3"])

                store.stop()
                store = plugin.Store(db_path)
                store.start()

                reloaded = preflight.load_plan_checkpoint(store, "sim-plan-1")
                self.assertEqual(reloaded["done"], [])
                self.assertEqual(reloaded["unknown"], ["3"])

                exec3 = preflight.PersistentExecutor(store, "sim-plan-1")
                exec3.reconcile({"3"})
                self.assertEqual(preflight.load_plan_checkpoint(store, "sim-plan-1")["unknown"], [])
            finally:
                store.stop()
