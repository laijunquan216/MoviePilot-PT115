from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest

from support import load_plugin


plugin, _ = load_plugin()
mp = plugin.moviepilot
HASH = "a" * 40


class MoviePilotTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = plugin.Store(Path(directory.name) / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_merge_download_and_allowlist(self):
        data = {
            "downloader": "demo", "hash": HASH, "task_action": "created",
            "idempotency_key": "download.added:8:" + "b" * 32 + ":v1",
            "username": "not for persistence",
            "context": {"torrent_info": {"title": "demo torrent", "site": 5,
                                         "downloadvolumefactor": 0.5,
                                         "enclosure": "https://example.invalid/?passkey=demo"}},
        }
        event = SimpleNamespace(event_id="id", event_data=data)
        self.assertIsNone(mp.project_event("download", event, 100, ("other",)))
        key, body = mp.project_event("download", event, 100, ("demo",))
        self.assertNotIn("username", repr(body))
        self.assertNotIn("passkey", repr(body))
        row = mp.project_history("download", {"id": 8, "downloader": "demo", "download_hash": HASH,
                                              "title": "示例影片", "path": "/mock/video.mkv"}, 200)
        with self.store.write() as db:
            mp.record(db, key, body, "event")
            mp.record(db, key, {**body, "action": "reused"}, "event")
            mp.record(db, "", row, "history")
            saved, = db.execute("SELECT * FROM mp_observations").fetchall()
            self.assertEqual((saved["title"], saved["multiplier_ppm"], saved["action"]),
                             ("示例影片", 500000, "created"))

    def test_all_actions_and_ordinary_default(self):
        for action in ("created", "appended", "resumed", "reused"):
            data = SimpleNamespace(
                downloader="demo", hash=HASH, task_action=action,
                context=SimpleNamespace(torrent_info=SimpleNamespace(downloadvolumefactor=1)),
            )
            _, row = mp.project_event("download", SimpleNamespace(event_data=data, event_id=action),
                                      100, ("demo",))
            self.assertEqual(row["action"], action)
            self.assertIsNone(row["multiplier_ppm"])
            self.assertIsNone(row["media_id"])

    def test_transfer_without_hash_and_history_replay(self):
        data = {"downloader": "demo", "transfer_history_id": 19,
                "fileitem": {"path": "/mock/in.mkv", "pickcode": "private"}}
        key, body = mp.project_event("transfer_failed", SimpleNamespace(event_data=data, event_id="e"),
                                     100, ("demo",))
        self.assertNotIn("pickcode", repr(body))
        with self.store.write() as db:
            mp.record(db, key, body, "event")
        requests = []
        def query(*, page):
            requests.append(page["page"])
            return SimpleNamespace(items=[
                {"id": 19, "downloader": "demo", "src": "/mock/in.mkv", "status": True},
                {"id": 20, "downloader": "other", "src": "/mock/other.mkv"},
            ], has_next=page["page"] == 1)
        mp.backfill(self.store, "transfer", plugin.Settings(downloaders=("demo",)), 200, Event(), query)
        self.assertEqual(requests, [1, 2])
        with self.store.read() as db:
            row, = db.execute("SELECT * FROM mp_observations").fetchall()
            self.assertEqual((row["history_id"], row["info_hash"], row["success"]), (19, None, 1))
            self.assertEqual(db.execute("SELECT cursor FROM source_streams").fetchone()[0], "2")
