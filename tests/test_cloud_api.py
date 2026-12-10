from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch
import unittest

from support import load_plugin


plugin, _ = load_plugin()


class CloudApiTests(unittest.TestCase):
    def test_cloud_only_runtime_enqueues_and_scans_without_legacy_observers(self):
        with TemporaryDirectory() as directory:
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = Path(directory)
            settings = {
                "cloud_enabled": True, "downloaders": "must-not-query",
                "cloud_roots_json": '[{"storage":"fixture","id":"42","path":"/films","role":"library"}]',
            }
            item = plugin.cloud_index.Item("57", "42", "file", "/films/sample.mkv", 10, 1)
            page = plugin.cloud_scan.Page((item,), None, "fixture", 1, True)
            with patch.object(plugin.MoviePilotReader, "__call__", return_value=page):
                instance.init_plugin(settings)
                try:
                    self.assertTrue(instance.get_state())
                    self.assertEqual(instance._collector.settings.downloaders, ())
                    self.assertEqual(instance.request_cloud_scan(1)["scan_id"], 1)
                    delay = Event()
                    deadline = monotonic() + 4
                    while monotonic() < deadline:
                        if instance.read_cloud_scans()["roots"][0]["coverage"] == "complete":
                            break
                        delay.wait(0.05)
                    self.assertEqual(instance.read_cloud_scans()["roots"][0]["coverage"], "complete")
                    self.assertEqual(instance.read_cloud(file_id="57")["total"], 1)
                finally:
                    instance.stop_service()

    def test_scoped_search_and_disabled_command(self):
        with TemporaryDirectory() as directory:
            plugin_instance = plugin.PT115Orchestrator()
            plugin_instance.test_data_path = Path(directory)
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                index = plugin.cloud_index
                with store.write() as db:
                    index.register_roots(db, (index.Root("scope", "10", "/films", "library"),))
                    root = db.execute("SELECT * FROM cloud_roots").fetchone()
                    for value in (11, 12):
                        _, revision = index.observe(db, root, index.Item(
                            str(value), "10", "file", f"/films/example-{value}.mkv", 10, 1,
                            "f" * 40, "sensitiveFixture", "mp_u115_fileitem"
                        ), 3)
                        db.execute("INSERT INTO cloud_media_facts VALUES (?,'tmdb_id','101','fixture',3)", (revision,))
                actual = plugin_instance.read_cloud(page_size=1, role="library", name="example", tmdb_id="101")
                self.assertEqual(actual["total"], 2)
                self.assertEqual(actual["items"][0]["known_duplicates"], 1)
                self.assertTrue(actual["items"][0]["has_pickcode"])
                self.assertNotIn("sensitiveFixture", repr(actual))
                self.assertEqual(plugin_instance.read_cloud(file_id="11")["total"], 1)
                self.assertEqual(plugin_instance.read_cloud(role="package")["total"], 0)
                with self.assertRaises(plugin.HTTPException) as error:
                    plugin_instance.request_cloud_scan(1)
                self.assertEqual(error.exception.status_code, 409)
            finally:
                store.stop()

    def test_details_redact_locator_and_preserve_path_history(self):
        with TemporaryDirectory() as directory:
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = Path(directory)
            store = plugin.Store(Path(directory) / "pt115.sqlite3")
            store.start()
            try:
                index = plugin.cloud_index
                with store.write() as db:
                    index.register_roots(db, (index.Root("scope", "10", "/films", "library"),))
                    root = db.execute("SELECT * FROM cloud_roots").fetchone()
                    native = index.Item("11", "10", "file", "/films/初见.mkv", 10, 1, pickcode="hidden")
                    oid, _ = index.observe(db, root, native, 1)
                    index.observe(db, root, index.Item("11", "10", "file", "/films/当前.mkv", 11, 2), 2)
                detail = instance.read_cloud_item(oid)
                self.assertEqual(detail["account_identity"], "unknown")
                self.assertEqual(len(detail["paths"]), 2)
                self.assertEqual(len(detail["revisions"]), 2)
                self.assertNotIn("hidden", repr(detail))
            finally:
                store.stop()
