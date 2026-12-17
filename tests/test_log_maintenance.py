"""从脱敏助手日志、旧游标到 SQLite 与管理员视图的维护回归。"""

import asyncio
from datetime import date, datetime
import json
import os
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from zoneinfo import ZoneInfo

from support import load_plugin


plugin, _ = load_plugin()
upload = plugin.collector.scan.__globals__
qb = plugin.collector.poll_qb.__globals__
SAMPLES = (
    "【INFO】2026-12-10 09:03:51,658 [-] - u115.py - 【115】示例剧 - S01E22 - 第 22 集.mkv 秒传成功",
    "【INFO】2026-12-10 09:03:58,821 [-] - monitor - 【目录上传】/fixture/library/Season 1/示例剧 - S01E22 - 第 22 集.mkv 上传到网盘 /fixture/cloud/Season 1/示例剧 - S01E22 - 第 22 集.mkv 成功 ",
    "【INFO】2026-12-10 09:03:58,823 [-] - monitor.py - 【目录上传】生成 STRM 成功: /fixture/strm/Season 1/示例剧 - S01E22 - 第 22 集.strm",
    "【INFO】2026-12-10 16:34:04,192 [-] - u115.py - 【115】fixture-test.mkv 秒传成功",
    "【INFO】2026-12-10 16:34:11,349 [-] - monitor - 【目录上传】/fixture/independent/fixture-test.mkv 上传到网盘 /fixture/cloud/fixture-test.mkv 成功 ",
    "【INFO】2026-12-10 16:34:11,351 [-] - monitor.py - 【目录上传】生成 STRM 成功: /fixture/strm/fixture-test.strm",
    "【INFO】2026-12-10 16:34:11,351 [-] - monitor - 【目录上传】删除源文件：/fixture/independent/fixture-test.mkv",
    "【INFO】2026-12-10 16:37:16,582 [-] - monitor - 【目录上传】/fixture/metadata/poster.jpg 复制到 /fixture/strm/poster.jpg 成功 ",
    "【INFO】2026-12-10 16:37:16,582 [-] - monitor - 【目录上传】删除源文件：/fixture/metadata/poster.jpg",
    "【WARNING】2026-12-10 16:37:16,589 [-] - monitor - 【目录上传】删除空目录：/fixture/metadata",
    "【INFO】2026-12-10 16:41:47,035 [request-id] - r302 - 【302跳转服务】从 115 获取下载地址成功: fixture-code fixture-test.mkv",
)
KINDS = (
    "instant", "success", "strm", "instant", "success", "strm",
    "delete_intent", "metadata", "delete_intent", "delete_directory_intent", "redirect_resolved",
)
MEDIA = "示例剧 - S01E22 - 第 22 集.mkv"
INSTANT = datetime(2026, 12, 10, 9, 3, 51, 658000, tzinfo=ZoneInfo("Asia/Shanghai"))
OBSERVED = int(INSTANT.timestamp() * 1000)
HASH = "a" * 40


class LogMaintenanceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "assistant.log"
        self.instance = plugin.PT115Orchestrator()
        self.instance.test_data_path = self.root
        self.raw = {"enabled": True, "downloaders": "fixture-qb", "upload_logs": str(self.path),
                    "mp_history": False, "qb_enabled": False, "poll_seconds": 60}
        self.settings = plugin.Settings.load(self.raw)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_confirmed_formats_and_privacy(self):
        events = [upload["parse"](line) for line in SAMPLES]
        self.assertEqual(tuple(event.kind for event in events), KINDS)
        self.assertEqual(events[0].time, OBSERVED)
        self.assertIsNone(events[0].scope)
        self.assertIsNone(events[-1].src)
        self.assertIsNone(events[-1].dest)
        self.assertIsNone(events[-1].name)
        self.assertNotIn(str(self.root), SAMPLES[0])

    def test_backlog_legacy_cursor_and_replay_through_api(self):
        def padding(length):
            count, tail = divmod(length, 200)
            return (b"x" * 199 + b"\n") * count + (b"x" * (tail - 1) + b"\n" if tail else b"")

        samples = ("\r\n".join(SAMPLES) + "\r\n").encode()
        old_offset = 2_098_123
        filler = padding(old_offset - len((SAMPLES[0] + "\r\n").encode()))
        tail = padding(2_235_936 - len(filler) - len(samples))
        self.path.write_bytes(filler + samples + tail)
        self.assertEqual(self.path.stat().st_size, 2_235_936)
        unknown = filler.count(b"\n") + tail.count(b"\n")
        source = f"115:{self.path}"

        with self.store.write() as db:
            qb["observe"](db, "fixture-qb", HASH, {
                "state": "uploading", "added_on": OBSERVED // 1000 - 20,
            }, (
                qb["TorrentFile"]("id:0", MEDIA, f"/fixture/download/{MEDIA}", 10, True, True),
                qb["TorrentFile"]("id:1", "fixture.mkv", "/fixture/download/fixture.mkv", 10, True, True),
                qb["TorrentFile"]("id:2", "poster.jpg", "/fixture/download/poster.jpg", 10, True, True),
            ), OBSERVED + 3_600_000)
            plugin.moviepilot.record(db, "", {
                "kind": "transfer", "observed_at": OBSERVED, "occurred_at": OBSERVED,
                "history_id": 41, "downloader": "fixture-qb", "info_hash": HASH, "success": True,
                "src": f"/fixture/download/{MEDIA}", "dest": f"/fixture/library/Season 1/{MEDIA}",
            }, "history")
            with self.path.open("rb") as file:
                identity = upload["_identity"](self.path.stat())
                stream = f"{source}:{identity}"
                for table in ("upload_events", "upload_attempts"):
                    self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
                plugin.Store.cursor(db, stream, json.dumps({
                    "offset": old_offset, "generation": 1, "discard": False,
                    "anchor": upload["_anchor"](file.fileno(), old_offset),
                    "digest": upload["_fingerprint"](file.fileno(), old_offset),
                }), OBSERVED)
            plugin.Store.cursor(db, "fixture:unrelated", "untouched", OBSERVED)

        self.store.stop()
        self.instance.init_plugin(self.raw)
        self.addCleanup(self.instance.close)
        deadline = monotonic() + 8
        while monotonic() < deadline:
            report = self.instance.read_sources()["items"][0]
            if report["backfill"] == "caught_up" and report["recognized"] == len(SAMPLES):
                break
            sleep(0.08)
        self.assertEqual(report["offset"], self.path.stat().st_size)
        self.assertEqual(report["bytes_scanned"], self.path.stat().st_size)
        self.assertEqual(report["lines"], unknown + len(SAMPLES))
        self.assertEqual(report["unknown"], unknown)
        self.assertEqual(report["unassigned"], 1)
        overview = self.instance.read_overview(from_day=date(2026, 12, 10), to_day=date(2026, 12, 10))
        self.assertEqual(overview["summary"]["upload_rate"], {"numerator": 1, "denominator": 1})
        self.assertEqual(overview["summary"]["instant_rate"]["denominator"], 0)
        self.assertEqual(overview["coverage"]["log_events"]["instant"], 2)
        self.assertEqual(overview["coverage"]["log_events"]["strm"], 2)
        task = overview["items"][0]
        self.assertEqual(task["upload_summary"], "PARTIAL")
        details = self.instance.read_files(task["id"])
        status = {row["name"]: row["upload_result"] for row in details["items"]}
        self.assertEqual(status, {MEDIA: "SUCCESS", "fixture.mkv": "UNKNOWN", "poster.jpg": "NOT_REQUIRED"})
        events = self.instance.read_upload_events()["items"]
        self.assertTrue(any(event["src"] == "/fixture/independent/fixture-test.mkv" for event in events))
        if output := os.environ.get("PT115_MAINTENANCE_BROWSER_DATA"):
            Path(output).write_text(json.dumps({
                "status": asyncio.run(self.instance.read_status()), "sources": {"items": [report]},
                "overview": overview, "files": details, "events": self.instance.read_upload_events(),
            }), encoding="utf-8")
        self.assertEqual(self.instance.queue_replay(str(self.path), date(2026, 12, 10), date(2026, 12, 10)),
                         {"status": "queued"})
        with self.assertRaises(plugin.HTTPException) as duplicate:
            self.instance.queue_replay(str(self.path), date(2026, 12, 9), date(2026, 12, 9))
        self.assertEqual(duplicate.exception.status_code, 409)
        self.instance.stop_service()
        self.store.start()
        try:
            with self.store.read() as db:
                queued = db.execute("SELECT cursor FROM source_streams WHERE name=?", (source + ":request",)).fetchone()
                self.assertIsNotNone(queued)
                self.assertTrue(json.loads(queued[0])["pending"])
            for _ in range(20):
                if not upload["scan"](self.store, PurePosixPath(self.path), self.settings, OBSERVED, Event()):
                    break
            else:
                self.fail("手动回补未完成")
            limits = plugin.statistics.Filters.load("", "", "", date(2026, 12, 10),
                                                     date(2026, 12, 10), self.settings.log_timezone)
            self.assertTrue(upload["request_replay"](self.store, PurePosixPath(self.path),
                                                     limits.start, limits.end, OBSERVED))
            for _ in range(20):
                if not upload["scan"](self.store, PurePosixPath(self.path), self.settings, OBSERVED, Event()):
                    break
            else:
                self.fail("同日重复回补未完成")
            with self.store.read() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(plugin.store.MIGRATIONS))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_events").fetchone()[0], len(SAMPLES))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_attempts").fetchone()[0], 2)
                self.assertEqual(db.execute(
                    "SELECT cursor FROM source_streams WHERE name='fixture:unrelated'"
                ).fetchone()[0], "untouched")
        finally:
            self.store.stop()

    def test_cancel_pending_replay_preserves_collected_rows(self):
        location = PurePosixPath(self.path)
        self.path.write_text(SAMPLES[0] + "\n")
        upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            before = list(map(tuple, db.execute("SELECT * FROM upload_events")))
        self.assertTrue(before)
        self.assertTrue(upload["request_replay"](self.store, location, None, None, OBSERVED))
        self.assertTrue(upload["cancel_replay"](self.store, location, OBSERVED))
        upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            receipt = json.loads(db.execute("SELECT cursor FROM source_streams WHERE name=?",
                                             (f"115:{location}:request",)).fetchone()[0])
            self.assertEqual(receipt["phase"], "cancelled")
            self.assertFalse(receipt["pending"])
            self.assertEqual(before, list(map(tuple, db.execute("SELECT * FROM upload_events"))))

    def test_manual_date_range_and_idempotence(self):
        older = SAMPLES[0].replace("2026-12-10", "2026-12-09")
        content = (older + "\n" + SAMPLES[3] + "\n").encode()
        self.path.write_bytes(content)
        source = f"115:{self.path}"
        with self.store.write() as db, self.path.open("rb") as file:
            stream = f"{source}:{upload['_identity'](self.path.stat())}"
            plugin.Store.cursor(db, stream, json.dumps({
                "offset": len(content), "generation": 1, "discard": False,
                "parser": upload["PARSER_VERSION"], "anchor": upload["_anchor"](file.fileno(), len(content)),
                "digest": upload["_fingerprint"](file.fileno(), len(content)),
            }), OBSERVED)
        location = PurePosixPath(self.path)
        self.assertTrue(upload["request_replay"](self.store, location, OBSERVED - 10, None, OBSERVED))
        self.assertFalse(upload["request_replay"](self.store, location, None, None, OBSERVED))
        for _ in range(3):
            upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            receipt = json.loads(db.execute("SELECT cursor FROM source_streams WHERE name=?", (source + ":request",)).fetchone()[0])
            self.assertIn(receipt["examined_batch"], range(129))
            self.assertEqual([row[0] for row in db.execute("SELECT name FROM upload_events")], ["fixture-test.mkv"])
        self.assertTrue(upload["request_replay"](self.store, location, None, None, OBSERVED))
        for _ in range(3):
            upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM upload_events").fetchone()[0], 2)

    def test_replay_rejects_replaced_middle_with_same_anchor(self):
        content = (SAMPLES[0] + "\n").encode() + b"x" * 511 + b"\n"
        self.path.write_bytes(content)
        source = f"115:{self.path}"
        with self.store.write() as db, self.path.open("rb") as file:
            stream = f"{source}:{upload['_identity'](self.path.stat())}"
            plugin.Store.cursor(db, stream, json.dumps({
                "offset": len(content), "generation": 1, "discard": False,
                "anchor": upload["_anchor"](file.fileno(), len(content)),
                "digest": upload["_fingerprint"](file.fileno(), len(content)),
            }), OBSERVED)
        self.path.write_bytes(content.replace(b"[-]", b"[a]", 1))
        upload["scan"](self.store, PurePosixPath(self.path), self.settings, OBSERVED, Event())
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_events").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT reason FROM source_gaps").fetchone()[0],
                             "log_replay_prefix_unverified")

    def test_reads_retained_rotation_while_main_missing_and_keeps_scope(self):
        scope_line = SAMPLES[4].replace("[-]", "[job:part.1]")
        self.path.with_suffix(".log.1").write_text(scope_line + "\n")
        location = PurePosixPath(self.path)
        upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            stamp, scope = db.execute("SELECT occurred_at,scope FROM upload_events").fetchone()
            self.assertIsNotNone(stamp)
            self.assertIsNotNone(scope)
            self.assertEqual(db.execute("SELECT reason FROM source_gaps").fetchone()[0], "log_missing")
        self.path.touch()
        upload["scan"](self.store, location, self.settings, OBSERVED, Event())
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_events").fetchone()[0], 1)
            self.assertIsNotNone(db.execute("SELECT resolved_at FROM source_gaps").fetchone()[0])

    def test_pending_and_scoped_mode_with_competing_names(self):
        scope = "【INFO】2026-12-10 09:00:00,000 [fixture-scope] - "
        lines = [
            "【目录上传】/fixture/one/video.mkv 已等待 120s 仍未稳定，继续等待",
            "【P115Disk】开始上传: /fixture/one/video.mkv -> /cloud/one/video.mkv",
            "【P115Disk】开始上传: /fixture/two/video.mkv -> /cloud/two/video.mkv",
            "【P115Disk】video.mkv 秒传成功",
            "【目录上传】/fixture/one/video.mkv 上传到网盘 /cloud/one/video.mkv 成功 ",
            "【目录上传】/fixture/two/video.mkv 上传网盘失败",
        ]
        self.path.write_text("".join(scope + line + "\n" for line in lines), encoding="utf-8")
        upload["scan"](self.store, PurePosixPath(self.path), self.settings, OBSERVED, Event())
        with self.store.read() as db:
            rows = db.execute("SELECT result,mode FROM upload_attempts ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("PENDING", "UNKNOWN"), ("SUCCESS", "UNKNOWN"), ("FAILED", "UNKNOWN"),
        ])

    def test_unscoped_name_and_unavailable_source(self):
        self.assertFalse(upload["probe"](PurePosixPath(self.path))["exists"])
        self.path.write_text("\n".join(SAMPLES[3:7]) + "\n")
        upload["scan"](self.store, PurePosixPath(self.path), self.settings, OBSERVED, Event())
        with self.store.read() as db:
            mode, result, task_id = db.execute("SELECT mode,result,task_id FROM upload_attempts").fetchone()
            self.assertEqual((mode, result, task_id), ("UNKNOWN", "SUCCESS", None))
