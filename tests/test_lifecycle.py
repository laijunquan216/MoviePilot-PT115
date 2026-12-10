import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()


class LifecycleTests(unittest.TestCase):
    def test_slow_old_generation_keeps_single_writer(self):
        with TemporaryDirectory() as name:
            path = Path(name)
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = path
            entered, release = Event(), Event()
            settings = {"enabled": True, "downloaders": "mock-qb"}

            def stalled(_collector):
                entered.set()
                if not release.wait(5):
                    raise AssertionError("测试回调未释放")

            with patch.object(plugin.Collector, "_poll", stalled):
                try:
                    instance.init_plugin(settings)
                    self.assertTrue(entered.wait(2))
                    old = instance._collector
                    instance.init_plugin(settings)
                    self.assertIs(instance._collector, old)
                    self.assertEqual(asyncio.run(instance.read_status())["status"], "stopping")
                    with self.assertRaises(plugin.StoreError):
                        plugin.Store(path / "pt115.sqlite3").start()
                finally:
                    release.set()
                    instance.stop_service()
            self.assertFalse(old.thread.is_alive())
            self.assertIsNone(instance._collector)
            instance.init_plugin(settings)
            try:
                self.assertTrue(instance.get_state())
                self.assertIsNot(instance._collector, old)
            finally:
                instance.close()
            self.assertFalse(instance.get_state())

    def test_stop_flushes_accepted_events_and_releases_writer(self):
        with TemporaryDirectory() as name:
            path = Path(name)
            instance = plugin.PT115Orchestrator()
            instance.test_data_path = path
            instance.init_plugin({"enabled": True, "downloaders": "mock-qb"})
            try:
                collector = instance._collector
                collector.offer(("fixture-key", {
                    "kind": "download", "observed_at": 1, "downloader": "mock-qb", "info_hash": "b" * 40,
                }))
            finally:
                instance.close()
            self.assertIsNone(instance._collector)
            with plugin.Store(path / "pt115.sqlite3").read() as db:
                row, = db.execute("SELECT downloader, info_hash FROM mp_observations").fetchall()
                self.assertEqual(tuple(row), ("mock-qb", "b" * 40))
