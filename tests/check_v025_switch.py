"""在给定构建目录验证独立换版工具，无 Docker 或外部网络。"""
from copy import deepcopy
import inspect
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from check_nas_recovery_api import load
from check_v024_startup_recovery import fixture_db, tool as previous

folder = Path(sys.argv.pop(1)).absolute()
tool = load("candidate_switch", folder / "pt115-nas-v025.py")


class Switch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old = self.root / "old"
        self.new = self.root / "new"
        self.enterContext(patch.multiple(tool, OLD_REPO=self.old, REPO=self.new, CONFIG=self.root))
        with ZipFile(Path(__file__).resolve().parents[1] / "data/v025/redownload/MoviePilot-PT115-v0.2.5-candidate.zip") as archive:
            archive.extractall(self.old)
        self.bundle = (folder / tool.BUNDLE).read_bytes()
        self.files = tool.bundle_files(self.bundle)

    def test_api_contract_parity(self):
        self.assertEqual(tool.ENDPOINTS, previous.ENDPOINTS)
        for name in ("matches_contract", "decode_api", "bridge", "strict_json", "response_packet"):
            self.assertEqual(inspect.getsource(getattr(tool, name)), inspect.getsource(getattr(previous, name)))
        with self.assertRaises(tool.Stop):
            tool.bundle_files(self.bundle + b"x")

    def test_old_repo_and_new_tree(self):
        tool.check_registered_paths([str(self.old)])
        tool.stage_repo(self.files)
        tool.stage_repo(self.files)
        tool.check_registered_paths([str(self.new)])
        with self.assertRaises(tool.Stop):
            tool.check_registered_paths([str(self.old), str(self.new)])
        self.assertEqual(tool.receipt(tool.payload_tree(self.old / tool.PREFIX)), tool.OLD_RECEIPT)
        (self.old / "additional").touch()
        with self.assertRaises(tool.Stop):
            tool.check_registered_paths([str(self.new)])

    def test_target_requires_runtime_policy(self):
        tool.stage_repo(self.files)
        receipt = tool.receipt(tool.expected_tree(self.files))
        evidence = {"host": {"version": "0.2.5.2", "disk_receipt": receipt,
                             "identity": {"payload_source_type": "local"}},
                    "setting": {"value": str(self.new)}, "config": {"enabled": True},
                    "options": {"candidates": [{"source_type": "local", "package_generation": "v3",
                                "plugin_version": "0.2.5.2", "repo_url": f"local://{tool.PLUGIN}?version=v3"}]}}
        status = {"status": "configured", "collector": "observing"}

        class Fake:
            bundle = self.bundle
            expected_receipt = receipt

            def inside(self, action, data):
                if action == "verify_repo":
                    tool.verify_repo(tool.bundle_files(data))

            def api(self, path):
                return status if path.endswith("/status") else {"scans": []}

        with self.assertRaises(tool.Stop):
            tool.NAS.check_target(Fake(), evidence)
        status["remote_probe_policy"] = "disabled_unverified_redirect"
        self.assertEqual(tool.NAS.check_target(Fake(), evidence), "observing")

    def test_cursor_fields_and_secrets(self):
        result = tool.cursor_fields("115:/private:pass", "secret", "")
        self.assertEqual(result["category"], "pass")
        self.assertNotIn("secret", str(result))
        self.assertNotIn("private", str(result))
        result = tool.cursor_fields("115:/private", '{"offset":1}', '{"offset":3}')
        self.assertEqual(result["offset"], "increased")
        self.assertEqual(result["generation"], "not_comparable")

    def test_switch_resume_and_revision(self):
        store = fixture_db(self.root)
        self.addCleanup(store.stop)
        with store.write() as db:
            db.execute("""INSERT INTO cloud_scans(id,root_id,target_id,target_path,mode,state,requested_at,updated_at,coverage_level)
                          VALUES(10,2,'10','/single','incremental','complete',3,4,3),
                          (11,2,'10','/single','incremental','complete',4,5,3),
                          (12,4,'20','/many','incremental','complete',5,6,3)""")
        with tool.read_db(self.root / "pt115.sqlite3") as db:
            report = tool.cloud_report(db)
        roots = [{"storage": "fixture", "path": "/single", "strm_root": "/strm", "role": "library", "id": "10"},
                 {"storage": "fixture", "path": "/many", "role": "package", "id": "20"}]
        identity = {"payload_source_type": "local", "trusted_source_type": "third_party", "revision": 5}
        before = {"container": "fixture", "started_at": "time", "host": {"identity": identity,
                  "version": "0.2.5", "disk_receipt": tool.OLD_RECEIPT, "init_sha256": tool.OLD_INIT},
                  "setting": {"value": f"other,{self.old}", "revision": "before"}, "db": report,
                  "config": {"cloud_roots_json": json.dumps(roots), "cloud_native_rpm": 12,
                             "cloud_native": True, "cloud_enabled": True}}
        tool.recovery_baseline(before)
        now = deepcopy(before)
        calls = []

        class Fake:
            bundle = self.bundle
            expected_receipt = tool.receipt(tool.expected_tree(self.files))

            def inside(self, action, data):
                if action == "stage_repo":
                    tool.stage_repo(tool.bundle_files(data))
                if action == "verify_repo":
                    tool.verify_repo(tool.bundle_files(data))

            def setting(self):
                return now["setting"]

            def read(self, action):
                return now[action]

            def health(self, wait):
                pass

            def api(self, path, method="GET", body=None):
                if method == "POST":
                    assert body["expected_revision"] == "before"
                    calls.append("switch")
                    now["setting"] = {"value": body["value"], "revision": "after"}
                elif path.endswith("/options"):
                    return {"candidates": [{"source_type": "local", "package_generation": "v3",
                        "plugin_version": "0.2.5.2", "repo_url": f"local://{tool.PLUGIN}?version=v3"}]}
                else:
                    calls.append("install")
                    now["host"].update(version="0.2.5.2", disk_receipt=self.expected_receipt)
                    now["host"]["identity"]["revision"] = 6
                    raise tool.Stop("模拟中断")

            def inspect(self):
                return now

        with (patch.object(tool, "installed_matches", return_value={}), patch.object(tool, "public_report", return_value={})):
            now["setting"]["revision"] = "concurrent"
            with self.assertRaisesRegex(tool.Stop, "版本已变化"):
                tool.recover(Fake(), self.root, now, before)
            now["setting"]["revision"] = "before"
            with self.assertRaisesRegex(tool.Stop, "中断"):
                tool.recover(Fake(), self.root, now, before)
            self.assertEqual(now["setting"]["value"], f"other,{self.new}")
            self.assertEqual(tool.recover(Fake(), self.root, now, before)["result"], "upgraded_waiting_for_restart_evidence")
            self.assertEqual(tool.recover(Fake(), self.root, now, before)["result"], "already_upgraded")
            self.assertEqual(calls, ["switch", "install"])


if __name__ == "__main__":
    unittest.main()
