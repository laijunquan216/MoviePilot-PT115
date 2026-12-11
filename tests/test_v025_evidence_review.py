"""只用临时 V7 库和虚构路径，固定候选版证据边界。"""
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin

plugin, _ = load_plugin()
u = plugin.collector.scan.__globals__
qb = plugin.collector.poll_qb.__globals__
prefix = "【INFO】2026-01-01 12:00:00,000 [fixture] - "
now = u["parse"](prefix + "【P115Open】a.mkv 秒传成功").time


class EvidenceReview(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = plugin.Store(Path(tmp.name) / "fixture.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        self.db = self.enterContext(store.write())
        self.cfg = plugin.Settings()
        self.offset = 0

    def observe(self, path, key="a", when=now-100):
        file = qb["TorrentFile"]("id:0", "a.mkv", path, 10, True, True)
        qb["observe"](self.db, "mock", key*40, {"state": "downloading"}, (file,), when)

    def emit(self, message):
        event = u["parse"](prefix + message)
        self.assertIsNotNone(event)
        self.offset += 1
        u["_apply"](self.db, self.cfg, "fixture", "stream", self.offset, self.offset+1, event, now)

    def test_equal_totals_do_not_prove_pairing(self):
        self.observe("/in/0.mkv")
        for i in range(279):
            ext = "mkv" if i < 271 else "nfo" if i == 271 else "jpg"
            name = f"{i}.{ext}"
            # 重复第一个标记，第二个视频无标记，但总数相等。
            marker = "0.mkv" if i == 1 else name
            self.emit(f"【P115Open】{marker} 秒传成功")
            self.emit(f"【目录上传】/in/{name} 上传到网盘 /out/{name} 成功")
        for _ in range(30):
            self.emit("【302跳转服务】从 115 获取下载地址成功: fixture")
        s = plugin.statistics
        r = s.global_upload(self.db, s.Filters())
        self.assertEqual((r["instant_markers"], r["redirect_markers"]), (279, 30))
        self.assertEqual((r["attempts"], r["linked_terminals"], r["unassigned_terminals"]), (271, 1, 270))
        self.assertEqual(r["modes"], {"UNKNOWN": 271})
        self.assertEqual(tuple(self.db.execute("SELECT count(*),count(task_id) FROM upload_attempts").fetchone()), (279, 1))
        self.assertEqual(self.db.execute("SELECT count(distinct name) FROM upload_events WHERE kind='instant'").fetchone()[0], 278)

    def test_one_reconciliation_receipt_is_bounded(self):
        for i in range(128):
            self.emit(f"【目录上传】/in/{i}.mkv 上传网盘失败")
        self.emit("【目录上传】/in/a.mkv 上传到网盘 /out/a.mkv 成功")
        self.observe("/in/a.mkv")
        self.assertEqual(u["_reconcile"](self.db, "fixture", self.cfg, now), 0)
        self.assertEqual(u["_reconcile"](self.db, "fixture", self.cfg, now), 1)

    def test_transfer_path_mapping_asymmetry(self):
        self.cfg = plugin.Settings(downloaders=("mock",), path_maps=((PurePosixPath("/alias"), PurePosixPath("/in")),))
        self.observe("/in/a.mkv")
        row = dict(kind="transfer", observed_at=now, occurred_at=now, success=True,
                   src="/alias/a.mkv", dest="/library/new.mkv")
        self.assertTrue(plugin.moviepilot.scoped(self.db, row, self.cfg))
        plugin.moviepilot.record(self.db, "example", row, "event")
        find = u["_find_file"]
        self.assertIsNotNone(find(self.db, self.cfg, "/alias/a.mkv", now))
        self.assertIsNone(find(self.db, self.cfg, "/library/new.mkv", now))

    def test_no_link_when_ambiguous_or_too_early(self):
        self.observe("/in/a.mkv")
        find = u["_find_file"]
        self.assertIsNone(find(self.db, self.cfg, "/in/a.mkv", now-200))
        self.assertIsNotNone(find(self.db, self.cfg, "/in/a.mkv", now))
        self.observe("/in/a.mkv", "b")
        self.assertIsNone(find(self.db, self.cfg, "/in/a.mkv", now))
