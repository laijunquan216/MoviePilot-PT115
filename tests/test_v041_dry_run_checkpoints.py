from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

plugin, _ = load_plugin()
preflight = plugin.package_preflight


class V041DryRunCheckpointTests(unittest.TestCase):
    def test_dry_run_crash_resume_rollback_reconcile_and_listing(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "pt115.sqlite3"
            store = plugin.Store(db_path)
            store.start()
            try:
                self.assertEqual(preflight.list_plan_checkpoints(store), [])

                # 1. 首次 Dry-Run：模拟 item-2 失败，其余完成并持久化到 SQLite
                res1 = preflight.run_dry_run_simulation(
                    store,
                    "dryrun-batch-1",
                    ["item-1", "item-2", "item-3"],
                    mode="run",
                    fail_ids=["item-2"],
                    now=1000,
                )
                self.assertTrue(res1["dry_run"])
                self.assertEqual(res1["writes"], 0)
                self.assertEqual(res1["real_115_writes"], 0)
                self.assertEqual(res1["checkpoint"]["done"], ["item-1", "item-3"])
                self.assertEqual(res1["checkpoint"]["failed"], ["item-2"])
                self.assertEqual(res1["rollback_preview"], ["item-3", "item-1"])

                # 2. 模拟重启后恢复续跑：只补跑 item-2
                store.stop()
                store = plugin.Store(db_path)
                store.start()

                res2 = preflight.run_dry_run_simulation(
                    store,
                    "dryrun-batch-1",
                    ["item-1", "item-2", "item-3"],
                    mode="run",
                    now=2000,
                )
                self.assertEqual(res2["events"], [["item-2", "simulated_apply"]])
                self.assertEqual(res2["checkpoint"]["done"], ["item-1", "item-3", "item-2"])
                self.assertEqual(res2["rollback_preview"], ["item-2", "item-3", "item-1"])

                # 3. 逆序回滚：item-3 标记 unknown 安全保留，其余按逆序回滚
                res3 = preflight.run_dry_run_simulation(
                    store,
                    "dryrun-batch-1",
                    ["item-1", "item-2", "item-3"],
                    mode="rollback",
                    unknown_ids=["item-3"],
                    now=3000,
                )
                self.assertEqual(res3["events"], [["item-2", "simulated_revert"], ["item-1", "simulated_revert"]])
                self.assertEqual(res3["checkpoint"]["done"], [])
                self.assertEqual(res3["checkpoint"]["unknown"], ["item-3"])

                listed = preflight.list_plan_checkpoints(store)
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["plan_id"], "dryrun-batch-1")
                self.assertEqual(listed[0]["counts"]["unknown"], 1)

                # 4. 对账收敛 unknown
                res4 = preflight.run_dry_run_simulation(
                    store,
                    "dryrun-batch-1",
                    ["item-3"],
                    mode="reconcile",
                    now=4000,
                )
                self.assertEqual(res4["checkpoint"]["unknown"], [])

                with self.assertRaises(ValueError):
                    preflight.run_dry_run_simulation(store, "bad plan!", ["1"], mode="run")
                with self.assertRaises(ValueError):
                    preflight.run_dry_run_simulation(store, "ok-1", ["1"], mode="delete")
            finally:
                store.stop()
