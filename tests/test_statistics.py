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

    def test_measured_increment_excludes_baseline_reset_and_unknown(self):
        with self.store.write() as db:
            for index, value in enumerate((20, 35, 40, 4, None, 7, 9), start=1):
                qb["observe"](db, "demo", HASH[:-1] + "0", {
                    "state": "downloading", "name": "sample.2160p.HEVC", "completed": 5,
                    "total_size": 10, "size": 10, "downloaded": value,
                    "added_on": self.now // 1000,
                }, None, self.now + index * 1000)
        with self.store.read() as db:
            result = stats.overview(db, stats.Filters(), 1, 20)
        summary = result["summary"]
        self.assertEqual(summary["download_increment_bytes"], "22")
        self.assertEqual(summary["download_increment_intervals"], 3)
        self.assertEqual(summary["download_increment_unknown_intervals"], 4)
        self.assertIsNone(summary["estimated_bytes"])
        self.assertEqual(summary["estimated_reason"], "no_attributable_discount")
        self.assertEqual(result["items"][0]["media"]["resolution_hint"], "2160P")
        self.assertEqual(result["items"][0]["media"]["codec_hint"], "HEVC")

    def test_metadata_copy_has_no_upload_attempt_and_subtitle_is_not_video(self):
        observe = qb["observe"]
        with self.store.write() as db:
            observe(db, "demo", "b" * 40, {"state": "downloading"}, (
                qb["TorrentFile"]("id:0", "caption.srt", "/demo/caption.srt", 10, True, True),
                qb["TorrentFile"]("id:1", "poster.jpg", "/demo/poster.jpg", 10, True, True),
            ), self.now)
            for index, (kind, path) in enumerate((("success", "caption.srt"), ("metadata", "poster.jpg"))):
                uploads["_apply"](db, plugin.Settings(), "mock", "sample:2", index, index + 1,
                                  uploads["UploadEvent"](kind, self.now + 50, None,
                                                         src=f"/demo/{path}", dest=f"/library/{path}"),
                                  self.now + 100)
        with self.store.read() as db:
            summary = stats.overview(db, stats.Filters(), 1, 20)["summary"]
            files = stats.file_page(db, 4, 1, 20)["items"]
        self.assertEqual(summary["upload_rate"], {"numerator": 4, "denominator": 4})
        self.assertEqual(summary["video_upload_rate"], {"numerator": 3, "denominator": 3})
        self.assertEqual([(row["role"], row["upload_result"]) for row in files],
                         [("subtitle", "SUCCESS"), ("attachment", "NOT_REQUIRED")])

    def test_legacy_instant_mode_is_preserved_but_not_counted_as_confirmed(self):
        with self.store.write() as db:
            db.execute("UPDATE upload_attempts SET mode='INSTANT' WHERE task_id=1")
        with self.store.read() as db:
            rows = stats.file_page(db, 1, 1, 20)["items"]
            main = next(row for row in rows if row["role"] == "video" and row["upload_result"] == "SUCCESS")
            self.assertEqual(main["upload_mode"], "UNKNOWN")
            self.assertEqual(main["upload_mode_reason"], "legacy_scope_evidence")
            self.assertEqual(stats.overview(db, stats.Filters(), 1, 20)["summary"]["instant_rate"],
                             {"numerator": 0, "denominator": 0})
            self.assertEqual(db.execute("SELECT mode FROM upload_attempts WHERE task_id=1").fetchone()[0],
                             "INSTANT")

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

    def test_global_results_include_unassigned_and_ignore_nonvideo_evidence(self):
        with self.store.write() as db:
            db.executemany("INSERT INTO upload_attempts(source,src,result,mode) VALUES ('fixture',?,?,?)",
                           [("/media/甲.mkv", "SUCCESS", "UNKNOWN"), ("/media/乙.mkv", "FAILED", "UNKNOWN"),
                            ("/media/图.jpg", "SUCCESS", "NORMAL")])
        with self.store.read() as db:
            report = stats.global_upload(db, stats.Filters())
        self.assertEqual(report["unassigned_terminals"], 2)
        self.assertEqual(report["success_rate"]["denominator"] - report["success_rate"]["numerator"], 1)
        self.assertIsNone(report["confirmed_bytes"])

    def test_redirect_and_instant_markers_do_not_inflate_attempts(self):
        with self.store.write() as db:
            before = stats.global_upload(db, stats.Filters())
            for i, marker in enumerate(("redirect_resolved", "instant", "normal_to_instant")):
                uploads["_apply"](db, plugin.Settings(), "fixture", "sample:5", i, i+1,
                                  uploads["UploadEvent"](marker, self.now + i, None, name="file.mkv"), self.now + 100)
            after = stats.global_upload(db, stats.Filters())
            self.assertEqual(after["attempts"], before["attempts"])
            self.assertEqual(after["success_rate"], before["success_rate"])
            self.assertEqual(after["instant_evidence"], before["instant_evidence"] + 2)
            self.assertIsNone(after["confirmed_bytes"])
            for field in ("instant_markers", "converted_markers", "redirect_markers"):
                self.assertEqual(after[field], before[field] + 1)
            self.assertIsNone(after["unique_files"])
