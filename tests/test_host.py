import ast
import asyncio
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import unittest

from support import REFERENCES, ROOT, load_plugin


plugin, admin_dependency = load_plugin()


class HostContractTests(unittest.TestCase):
    def test_manifest_and_routes(self):
        manifest = json.loads((ROOT / "package.v3.json").read_text())
        self.assertEqual(list(manifest), [plugin.PT115Orchestrator.__name__])
        row = manifest["PT115Orchestrator"]
        self.assertEqual(row["version"], plugin.PT115Orchestrator.plugin_version)
        self.assertEqual(row["level"], plugin.PT115Orchestrator.auth_level)
        instance = plugin.PT115Orchestrator()
        routes = {(route["path"], route["methods"][0]): route for route in instance.get_api()}
        self.assertEqual(set(routes), {
            ("/cloud/scans/{scan_id}/control", "POST"), ("/cloud/native/diagnostics", "GET"),
            ("/cloud/native/duplicates", "GET"), ("/cloud/native/items/{object_id}/detail", "POST"),
            ("/status", "GET"), ("/overview", "GET"), ("/tasks/{task_id}/files", "GET"),
            ("/cloud/items", "GET"), ("/cloud/scans", "GET"), ("/cloud/scans", "POST"),
            ("/settings/discovery", "GET"), ("/settings/validate", "POST"),
            ("/settings/test-log", "POST"), ("/settings/test-downloader", "POST"),
            ("/cloud/items/{object_id}", "GET"), ("/cloud/storages", "GET"), ("/cloud/browse", "GET"),
            ("/cloud/items/{object_id}/verify", "POST"), ("/cloud/verify", "POST"),
            ("/sources", "GET"), ("/upload-events", "GET"), ("/sources/replay", "POST"), ("/sources/replay/cancel", "POST"),
            ("/packages/task", "GET"), ("/packages/task", "POST"), ("/packages", "GET"),
            ("/packages/preview", "GET"), ("/packages/recognize", "POST"),
            ("/packages/sealed", "POST"), ("/packages/sealed/report", "GET"), ("/packages/scope", "GET"),
            ("/packages/readonly-plan", "GET"), ("/packages/readonly-plan/review", "POST"),
            ("/packages/checkpoints", "GET"), ("/packages/checkpoints/dry-run", "POST"),
            ("/core/config", "GET"), ("/core/config", "POST"),
            ("/core/config/auto-probe", "POST"),
            ("/core/browse-local", "GET"), ("/core/import-p115-helper", "GET"),
            ("/core/library", "GET"), ("/core/library/scan", "POST"),
            ("/core/library/rescan-dir", "POST"),
            ("/core/library/repair-strm", "POST"), ("/core/library/dv-audit", "POST"),
            ("/core/screen", "POST"),
            ("/core/screen/summary", "GET"), ("/core/screen/items", "GET"), ("/core/screen/reason-groups", "GET"),
            ("/core/screen/recompute", "POST"), ("/core/screen/probe", "POST"),
            ("/core/screen/probe-batch", "POST"), ("/core/screen/probe-batch/stop", "POST"),
            ("/core/jobs/latest", "GET"), ("/core/jobs/{job_id}", "GET"),
            ("/core/jobs/{job_id}/cancel", "POST"),
            ("/core/executions", "GET"), ("/core/execute", "POST"),
            ("/core/executions/{run_id}/rollback", "POST"),
            ("/pt/config", "GET"), ("/pt/config", "POST"),
            ("/pt/sites/stats", "GET"), ("/pt/sites/stats/reset", "POST"),
            ("/pt/tasks", "GET"), ("/pt/tasks/sync", "POST"),
            ("/pt/tasks/failed", "GET"), ("/pt/tasks/{pipeline_id}/retry", "POST"),
            ("/pt/tasks/{pipeline_id}/retransfer", "POST"),
            ("/pt/tasks/dismiss-abnormal", "POST"),
            ("/pt/tasks/{pipeline_id}/dismiss", "POST"),
            ("/pt/tasks/{pipeline_id}/verify", "POST"), ("/pt/tasks/verify-pending", "POST"),
            ("/pt/cleanup/preview", "GET"), ("/pt/cleanup/orphans", "GET"),
            ("/pt/cleanup/run", "POST"), ("/pt/cleanup/orphans/clean", "POST"), ("/pt/cleanup/runs", "GET"),
            ("/pt/schedule/queue", "GET"),
            ("/pt/schedule/discover", "GET"),
            ("/pt/schedule/charts", "GET"),
            ("/pt/schedule/import", "POST"),
            ("/pt/schedule/tick", "POST"), ("/pt/schedule/toggle", "POST"),
            ("/pt/schedule/queue/{item_id}/remove", "POST"),
        })
        for route in routes.values():
            self.assertEqual(route["auth"], "bear")
            self.assertFalse(route.get("allow_anonymous", False))
            self.assertIs(route["dependencies"][0].dependency, plugin.require_bearer)
            self.assertIs(route["dependencies"][1].dependency, admin_dependency)
        self.assertEqual(asyncio.run(routes[("/status", "GET")]["endpoint"]())["status"], "disabled")

    def test_config_reload_and_fail_closed(self):
        instance = plugin.PT115Orchestrator()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(instance.stop_service)
        instance.test_data_path = Path(directory.name)
        settings = {"enabled": True, "downloaders": "mock-qb", "poll_seconds": "60",
                    "upload_logs": "/mock/logs/115.log", "path_maps": "/qb => /mp\n/qb/a => /mp/b"}
        instance.init_plugin(settings)
        self.assertTrue(instance.get_state())
        _, model = instance.get_form()
        self.assertEqual(model["downloaders"], "mock-qb")
        self.assertEqual(plugin.Settings.load(model).map_path(PurePosixPath("/qb/a/demo")), PurePosixPath("/mp/b/demo"))
        instance.init_plugin({**settings, "poll_seconds": "0"})
        self.assertFalse(instance.get_state())
        self.assertEqual(asyncio.run(instance.read_status())["status"], "invalid_config")
        instance.init_plugin()
        self.assertEqual(asyncio.run(instance.read_status())["status"], "disabled")

    def test_reject_unsafe_or_unscoped_config(self):
        for config in (
            {"enabled": "true"}, {"enabled": True}, {"upload_logs": "/logs/../other.log"},
            {"upload_logs": "relative.log"}, {"path_maps": "/qb => /a\n/qb => /b"},
            {"history_days": 91}, {"poll_seconds": True},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                plugin.Settings.load(config)

    def test_fixed_source_contract(self):
        moviepilot = REFERENCES / "MoviePilot"
        if not moviepilot.is_dir():
            self.skipTest("缺少本地 MoviePilot 参考源码")
        checks = {
            "sdk/plugin/base.py": {"_PluginBase", "get_data_path", "get_api", "get_form"},
            "sdk/events.py": {"eventmanager", "DownloadAddedContractData", "TransferResultContractData"},
            "sdk/queries.py": {"list_download_history", "list_transfer_history", "QueryPageRequest"},
            "sdk/chain.py": {"ChainBase"},
            "sdk/services.py": {"DownloaderHelper"},
            "api/dependencies/auth.py": {"get_current_active_superuser_async"},
        }
        for file, names in checks.items():
            source = (moviepilot / "app" / file).read_text()
            tree = ast.parse(source)
            found = {node.name for node in ast.walk(tree) if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.alias))}
            self.assertTrue(names <= found, (file, names - found))
