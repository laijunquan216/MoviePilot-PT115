"""从 MP 证据经 qB 和 115 日志到管理端统计的脱敏场景。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
qb = plugin.collector.poll_qb.__globals__
upload = plugin.collector.scan.__globals__


class ObservationTests(unittest.TestCase):
    def test_scoped_observation_pipeline(self):
        stamp = "【INFO】2026-01-01 12:00:00,000 [fixture] - "
        occurred_at = upload["parse"](stamp + "【目录上传】/source/video.mkv 上传网盘失败").time
        info_hash = "f" * 40
        row = {
            "id": 41, "downloader": "fixture-qb", "download_hash": info_hash,
            "path": "/source/video.mkv", "title": "离线样例", "type": "电影",
            "media_source": "themoviedb", "media_id": "11", "torrent_site": "示例站点",
        }

        def history(**kwargs):
            return SimpleNamespace(items=[row], has_next=False)

        class Reader:
            def torrents(self, hashes):
                assert hashes == [info_hash]
                return [{
                    "hash": info_hash, "name": "离线样例", "state": "uploading",
                    "total_size": 5, "size": 5, "completed": 5, "amount_left": 0,
                    "added_on": occurred_at // 1000 - 20, "content_path": "/source/video.mkv",
                    "save_path": "/source",
                }]

            def files(self, requested_hash):
                assert requested_hash == info_hash
                return [{"index": 0, "name": "video.mkv", "size": 5, "priority": 1, "progress": 1}]

            def __getattr__(self, name):
                raise AssertionError(f"调用了未授权下载器方法 {name}")

        def read_qb(store, downloader, settings, now, stopping):
            return qb["poll"](store, downloader, settings, now, stopping, lambda _: Reader())

        with TemporaryDirectory() as name:
            path = Path(name)
            log = path / "assistant.log"
            log.touch()
            store = plugin.Store(path / "pt115.sqlite3")
            store.start()
            settings = plugin.Settings.load({"enabled": True, "downloaders": "fixture-qb",
                                             "upload_logs": str(log)})
            collector = plugin.Collector(store, settings)
            try:
                with (patch.dict(plugin.moviepilot.HISTORY_SOURCES, {"download": history}),
                      patch.object(plugin.collector, "poll_qb", read_qb),
                      patch.object(plugin.collector, "now_ms", side_effect=[occurred_at - 1000, occurred_at + 1000, occurred_at + 1000])):
                    collector._poll()
                    log.write_text(stamp + "【目录上传】/source/video.mkv 上传到网盘 /remote/video.mkv 成功\n")
                    collector._poll()
                    collector._scan_log(log)
                instance = plugin.PT115Orchestrator()
                instance.test_data_path = path
                instance._settings = settings
                result = instance.read_overview(result="SUCCESS")
                self.assertEqual(result["summary"]["resource_count"], 1)
                self.assertEqual(result["coverage"]["unassigned_upload_events"], 0)
                task, = result["items"]
                self.assertEqual(task["upload_summary"], "ALL_OBSERVED_SUCCESS")
                self.assertEqual(task["site_name"], "示例站点")
                self.assertEqual(instance.read_files(task["id"])["items"][0]["upload_mode"], "UNKNOWN")
            finally:
                store.stop()
