from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin


plugin, _ = load_plugin()
upload = plugin.collector.scan.__globals__
scan = upload["scan"]
parse = upload["parse"]
stamp = "【INFO】2026-01-01 12:00:00,000 [mock-scope] - "
time = parse(stamp + "【目录上传】/source/file.mkv 上传网盘失败").time
HASH = "d" * 40


class UploadTests(unittest.TestCase):
    def setUp(self):
        tree = TemporaryDirectory()
        self.addCleanup(tree.cleanup)
        self.root = Path(tree.name)
        self.log = self.root / "assistant.log"
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def scan(self):
        scan(self.store, PurePosixPath(self.log), plugin.Settings(), time + 1000, Event())

    def test_driver_and_directory_templates(self):
        for backend in ("P115Disk", "P115Open"):
            for message, kind in (
                ("clip.mkv 秒传成功", "instant"), ("clip.mkv 上传成功", "normal"),
                ("clip.mkv 分片上传期间命中秒传，中止剩余分片", "normal_to_instant"),
                ("clip.mkv 上传失败，错误码: 1", "driver_failure"),
                ("上传失败: /source/clip.mkv - mock exception", "driver_failure"),
                ("开始上传: /source/clip.mkv -> /remote/clip.mkv，分片大小：1MB", "begin"),
            ):
                with self.subTest(backend=backend, kind=kind):
                    self.assertEqual(parse(f"{stamp}【{backend}】{message}").kind, kind)
        for message, kind in (
            ("/source/clip.mkv 上传到网盘 /remote/clip.mkv 成功", "success"),
            ("/source/clip.mkv 上传网盘失败", "failure"),
            ("生成 STRM 成功: /library/clip.strm", "strm"),
            ("/source/clip.nfo 复制到 /library/clip.nfo 成功", "metadata"),
            ("删除源文件：/source/clip.mkv", "delete_intent"),
        ):
            self.assertEqual(parse(stamp + "【目录上传】" + message).kind, kind)
        self.assertIsNone(parse(stamp + "【P115Open】分片复判暂时失败"))
        self.assertIsNone(parse(stamp + "【目录上传】/source/a 上传到网盘 https://example.invalid/?token=test 成功"))

    def test_complete_lines_restart_rename_and_truncate(self):
        line = (stamp + "【目录上传】/source/a.mkv 上传网盘失败\n").encode()
        self.log.write_bytes(line + line[:25])
        self.scan()
        with self.log.open("ab") as log:
            log.write(line[25:])
        self.store.stop()
        self.store.start()
        self.scan()
        self.log.rename(self.log.with_suffix(".log.1"))
        self.log.write_bytes(line)
        self.scan()
        self.scan()
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_events").fetchone()[0], 3)
        self.log.write_bytes(b"\xff\n" + b"x" * 17000 + b"\n" + line.replace(b"/a.mkv", b"/b.mkv"))
        self.scan()
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM upload_events").fetchone()[0], 4)
            self.assertEqual({row[0] for row in db.execute("SELECT reason FROM source_gaps")},
                             {"log_truncated_or_replaced", "invalid_log_encoding", "log_line_too_long"})

    def test_copytruncate_skips_proven_prefix_and_recovers_tail(self):
        def line(name):
            return (stamp + f"【目录上传】/source/{name} 上传网盘失败\n").encode()
        self.log.write_bytes(line("old.mkv"))
        self.scan()
        self.log.with_suffix(".log.1").write_bytes(self.log.read_bytes() + line("old-tail.mkv"))
        self.log.write_bytes(line("new.mkv"))
        self.scan()
        self.scan()
        with self.store.read() as db:
            names = [row[0] for row in db.execute("SELECT src FROM upload_events ORDER BY id")]
            self.assertEqual(names, ["/source/old.mkv", "/source/old-tail.mkv", "/source/new.mkv"])

    def test_mode_needs_unambiguous_scoped_paths(self):
        observe = plugin.collector.poll_qb.__globals__["observe"]
        File = plugin.collector.poll_qb.__globals__["TorrentFile"]
        with self.store.write() as db:
            observe(db, "test-qb", HASH, {"state": "downloading"}, (
                File("id:0", "a.mkv", "/source/a.mkv", 10, True, True),
                File("id:1", "other.mkv", "/source/other.mkv", 10, True, False),
            ), time - 1000)
        lines = [
            "【P115Disk】开始上传: /source/a.mkv -> /remote/a.mkv",
            "【P115Disk】a.mkv 上传成功",
            "【目录上传】/source/a.mkv 上传到网盘 /remote/a.mkv 成功",
            "【P115Open】unrelated.mkv 秒传成功",
            "【目录上传】/elsewhere/unrelated.mkv 上传到网盘 /remote/unrelated.mkv 成功",
        ]
        self.log.write_text("".join(stamp + line + "\n" for line in lines))
        self.scan()
        with self.store.read() as db:
            attempts = db.execute("SELECT * FROM upload_attempts ORDER BY id").fetchall()
            self.assertEqual([(r["result"], r["mode"], r["file_key"]) for r in attempts],
                             [("SUCCESS", "NORMAL", "id:0"), ("SUCCESS", "UNKNOWN", None)])

    def test_linked_path_rejected_and_batch_rolls_back(self):
        target = self.root / "target.log"
        target.write_text(stamp + "【目录上传】/source/a 上传网盘失败\n")
        self.log.symlink_to(target)
        with self.assertRaises(OSError):
            self.scan()
        self.log.unlink()
        self.log.write_text(target.read_text())
        with self.store.write() as db:
            db.execute("CREATE TRIGGER reject_event BEFORE INSERT ON upload_events BEGIN SELECT RAISE(FAIL, 'test'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.scan()
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_streams").fetchone()[0], 0)
