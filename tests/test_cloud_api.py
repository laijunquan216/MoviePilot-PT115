from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()


class CloudApiTests(unittest.TestCase):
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
                            "f" * 40, "sensitiveFixture"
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
