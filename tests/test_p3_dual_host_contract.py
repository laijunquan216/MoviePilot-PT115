from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from support import load_plugin

plugin, _ = load_plugin()
native_host = plugin.native_host
cloud_index = plugin.cloud_index
cloud_queries = plugin.cloud_queries
package_plan = plugin.package_plan
preflight = plugin.package_preflight


class FakeU115Pan:
    storage = "u115-main"
    bound_storage_id = "u115-main"
    _instance = None

    def __init__(self):
        self.calls = []

    @classmethod
    def get_existing_instance(cls, storage):
        return cls._instance if storage == cls.storage else None

    def _request_api(self, method, endpoint, result_key=None, params=None, retry_limit=0,
                     no_error_log=True, allow_redirects=False, timeout=(2, 4)):
        self.calls.append((method, endpoint))
        return {"user_id": "fixture"}


class P3DualHostContractTests(unittest.TestCase):
    def test_client_preflight_is_offline_by_default_and_never_calls_network(self):
        client = FakeU115Pan()
        FakeU115Pan._instance = client
        host = SimpleNamespace(
            client_type=FakeU115Pan,
            no_auth=RuntimeError,
            configurations=lambda: {
                "references": {"u115-main": "u115-main"},
                "types": {"u115-main": "u115"},
            },
        )
        orig_inspect = native_host.inspect_authorization
        native_host.inspect_authorization = lambda h, s, c: {
            "authorization": "idle",
            "authorization_basis": "fixture",
            "token_lock": "idle",
            "cooldown": "inactive",
            "host_limiter_present": True,
        }
        try:
            evidence, problem = native_host.client_preflight(host, "u115-main")
            self.assertEqual(client.calls, [])
            self.assertEqual(evidence["credential_validity"], "not_checked_offline")
            self.assertIsNone(problem)

            evidence_online, _ = native_host.client_preflight(host, "u115-main", verify_identity=True)
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(evidence_online["credential_validity"], "verified_readonly_identity")
        finally:
            native_host.inspect_authorization = orig_inspect
            FakeU115Pan._instance = None

    def test_restart_readback_preserves_index_plan_and_checkpoint(self):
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
                    cloud_index.observe(
                        db, pkg_root,
                        cloud_index.Item("f1", "pkg_root", "file", "/PT115测试/待处理/首包01/Alpha (2024).mkv",
                                         5000, 10, "a" * 40, "pk1", "mp_u115_fileitem"),
                        100,
                    )
                    cloud_index.observe(
                        db, lib_root,
                        cloud_index.Item("f2", "lib_root", "file", "/PT115测试/媒体库/电影/Alpha (2024).mkv",
                                         5000, 10, "a" * 40, "pk2", "mp_u115_fileitem"),
                        100,
                    )
                preflight.save_plan_checkpoint(store, "restart-check", {"done": ["1"], "failed": [], "log": [["1", "done"]], "unknown": []}, now=100)
            finally:
                store.stop()

            # 模拟宿主重启后重新打开 SQLite 并回读全部索引、计划与检查点
            store2 = plugin.Store(db_path)
            store2.start()
            try:
                with store2.read() as db:
                    pkg_items = cloud_queries.query_index(db, 1, 50, role="package")["items"]
                    lib_items = cloud_queries.query_index(db, 1, 50, role="library")["items"]
                plan = package_plan.build_readonly_index_plan(pkg_items, lib_items)
                self.assertTrue(plan["readonly"])
                self.assertEqual(plan["writes"], 0)
                self.assertEqual(plan["indexed_counts"]["total_files"], 2)
                self.assertEqual(plan["summary"]["exact_duplicates"], 1)
                self.assertEqual(plan["summary"]["allowed"], 0)
                cp = preflight.load_plan_checkpoint(store2, "restart-check")
                self.assertEqual(cp["done"], ["1"])
            finally:
                store2.stop()
