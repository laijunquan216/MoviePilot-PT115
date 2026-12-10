from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
stats = plugin.statistics
qb = plugin.collector.poll_qb.__globals__
uploads = plugin.collector.scan.__globals__
HASH = "e" * 40


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.addCleanup(self.store.stop)
        self.store.start()
        self.now = 1767240000000
        with self.store.write() as db:
            for index in range(3):
                info_hash = HASH[:-1] + str(index)
                site = "示例站点" if index < 2 else "另一站点"
                plugin.moviepilot.record(db, str(index), {
                    "kind": "download", "observed_at": self.now, "downloader": "demo",
                    "info_hash": info_hash, "site_name": site, "title": f"样例{index}",
                    "media_source": "themoviedb", "media_type": "电影", "media_id": "12",
                }, "event")
                qb["observe"](db, "demo", info_hash, {
                    "state": "downloading", "name": f"下载 {index}", "completed": 5,
                    "total_size": 10, "size": 10,
                    "added_on": self.now // 1000,
                }, (
                    qb["TorrentFile"]("id:0", f"{index}.mkv", f"/demo/{index}.mkv", 10, True, True),
                    qb["TorrentFile"]("id:1", "extra.mkv", f"/demo/{index}/extra.mkv", 10, True, False),
                ), self.now)
                uploads["_apply"](db, plugin.Settings(), "mock", "mock:1", index, index + 1,
                                  uploads["UploadEvent"]("success", self.now + 50, None,
                                                         src=f"/demo/{index}.mkv", dest=f"/remote/{index}.mkv"),
                                  self.now + 100)
            plugin.Store.gap(db, "mock", "log_truncated", self.now)

    def test_paginated_filters_and_consistent_totals(self):
        filt = stats.Filters.load("12", "示例站点", "SUCCESS", date(2026, 1, 1), date(2026, 1, 1),
                                  "Asia/Shanghai")
        with self.store.read() as db:
            result = stats.overview(db, filt, 2, 1)
            self.assertEqual(result["total"], 2)
            self.assertEqual([row["id"] for row in result["items"]], [1])
            self.assertEqual(result["items"][0]["upload_summary"], "PARTIAL")
            self.assertEqual(result["summary"]["upload_rate"], {"numerator": 2, "denominator": 2})
            self.assertEqual(result["summary"]["instant_rate"]["denominator"], 0)
            self.assertEqual(result["summary"]["resource_count"], 1)
            self.assertEqual(result["summary"]["baseline_bytes"], "10")
            self.assertEqual(result["coverage"]["open_gaps"], 1)
            details = stats.file_page(db, 1, 1, 1)
            self.assertEqual(details["total"], 2)
            self.assertEqual(details["items"][0]["upload_result"], "SUCCESS")
            self.assertEqual(details["items"][0]["size"], "10")

    def test_dates_and_empty_scope(self):
        isolate = stats.Filters.load("", "", "", date(2026, 1, 4), None, "Asia/Shanghai")
        with self.store.read() as db:
            result = stats.overview(db, isolate, 1, 20)
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["summary"]["upload_rate"]["denominator"], 0)
        self.assertIsNone(result["summary"]["actual_billed_bytes"])
        self.assertIsNone(result["summary"]["estimated_bytes"])
        json.dumps(result)

    def test_api_query_validation_and_detail(self):
        instance = plugin.PT115Orchestrator()
        instance.test_data_path = self.root
        self.assertEqual(instance.read_overview(page_size=1)["total"], 3)
        self.assertEqual(instance.read_files(1)["total"], 2)
        with self.assertRaises(plugin.HTTPException) as error:
            instance.read_overview(timezone="Invalid/None")
        self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(plugin.HTTPException) as error:
            instance.read_files(0)
        self.assertEqual(error.exception.status_code, 404)
