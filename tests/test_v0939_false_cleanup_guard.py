"""v0.9.39 回归测试：拦截假清理（文件残留/种子不存在/硬链残留）与历史误标 TORRENT_CLEANED 对账恢复。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb


class V0939FalseCleanupGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_enabled": True,
            "cleanup_dry_run": False,
            "cleanup_timing_policy": "after_verified",
            "min_seed_hours": 0,
            "min_ratio": 0.0,
            "delay_cleanup_minutes": 0,
        })

    def _seed_eligible(self, ih: str, src: Path, dest: Path, *, now: int = 1_800_000_000_000) -> str:
        pid = f"qb-main:{ih}"
        payload = src.read_bytes()
        sha1 = hashlib.sha1(payload).hexdigest()
        strm = self.root / f"{ih[:8]}.strm"
        strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc888", encoding="utf-8")
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name,
                "state": "stalledUP",
                "size": len(payload),
                "completed": len(payload),
                "ratio": 2.0,
                "seeding_time": 800_000,
                "tracker": "https://demo.pt/announce",
                "content_path": str(src),
            }, [], now)
            tid = int(db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()["id"])
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, ?, 'qb-main', ?, 'Test Movie', 'movie', 'DemoPT', 'VERIFIED', ?, ?, ?, ?)
                """,
                (pid, tid, ih, len(payload), now - 60_000, now - 120_000, now - 60_000),
            )
            detail = {
                "cloud_exists": True,
                "size_ok": True,
                "sha1_ok": True,
                "sha1_mode": "strict_sha1",
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
                "ffprobe": {"checked": False, "ok": True},
                "metadata": {"ok": True},
            }
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, cloud_size, cloud_sha1, local_sha1, strm_path, size,
                    upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Test.mkv', 'pc888', ?, ?, ?, ?, ?,
                          'SUCCESS', 'VERIFIED', ?, 1, 1, 1, 'VERIFIED', ?)
                """,
                (
                    pid, tid, str(src), str(dest), len(payload), sha1, sha1, str(strm), len(payload),
                    json.dumps(detail, ensure_ascii=False), now - 60_000,
                ),
            )
        return pid

    def test_1_deleter_succeeds_but_source_file_remains_blocks_false_clean(self) -> None:
        now = 1_800_000_000_000
        src = self.root / "remain_src.mkv"
        dest = self.root / "remain_dest.mkv"
        src.write_bytes(b"A" * 4096)
        os.link(src, dest)
        pid = self._seed_eligible("1" * 40, src, dest, now=now)

        # 模拟 qB deleter 返回 True 但未删掉本地源文件 src（如路径映射不一致）
        res = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda d, h, df: True,
            now=now,
        )
        self.assertEqual(res["cleaned_count"], 0)
        self.assertEqual(res["freed_bytes"], 0)
        self.assertEqual(res["items"][0]["action"], "failed")
        self.assertIn(str(src), res["items"][0]["residual_paths"])
        with self.store.read() as db:
            row = db.execute("SELECT state, last_error FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertNotEqual(row["state"], "TORRENT_CLEANED")
        self.assertIn("残留", row["last_error"])

    def test_2_missing_torrent_or_qb_still_exists_blocks_clean_and_keeps_dest(self) -> None:
        now = 1_800_000_000_000
        src = self.root / "no_tor_src.mkv"
        dest = self.root / "no_tor_dest.mkv"
        src.write_bytes(b"B" * 4096)
        os.link(src, dest)
        pid = self._seed_eligible("2" * 40, src, dest, now=now)

        # 种子不存在，deleter 返回 False -> 拦截假清理且不删整理硬链 dest
        res = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda d, h, df: False,
            now=now,
        )
        self.assertEqual(res["cleaned_count"], 0)
        self.assertEqual(res["freed_bytes"], 0)
        self.assertEqual(res["items"][0]["action"], "failed")
        self.assertTrue(dest.exists())
        with self.store.read() as db:
            st = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["state"]
        self.assertEqual(st, "VERIFIED")

        # deleter 返回 True 但 qb_checker 复核发现种子仍在 qB -> 同样拦截
        res2 = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda d, h, df: True,
            qb_checker=lambda d, h: True,
            now=now + 1000,
        )
        self.assertEqual(res2["cleaned_count"], 0)
        self.assertEqual(res2["items"][0]["action"], "failed")
        self.assertTrue(dest.exists())

    def test_3_extra_hardlink_remaining_reports_zero_freed_bytes_with_explanation(self) -> None:
        now = 1_800_000_000_000
        src = self.root / "hl_src.mkv"
        dest = self.root / "hl_dest.mkv"
        third_link = self.root / "hl_third_external.mkv"
        src.write_bytes(b"C" * 8192)
        os.link(src, dest)
        os.link(src, third_link)
        pid = self._seed_eligible("3" * 40, src, dest, now=now)

        def real_like_deleter(downloader, info_hash, delete_files):
            if src.exists():
                src.unlink()
            return True

        res = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=real_like_deleter,
            qb_checker=lambda d, h: False,
            now=now,
        )
        # src 和 dest 都已删掉，但 third_link 仍指向同一 inode -> 实际释放空间必须记 0 且写明剩余硬链数
        self.assertEqual(res["cleaned_count"], 1)
        self.assertEqual(res["freed_bytes"], 0)
        self.assertGreater(res["logical_bytes"], 0)
        self.assertIn("仍有 1 个其他硬链接", res["items"][0]["verify_result"])
        self.assertTrue(third_link.exists())

    def test_4_reconcile_restores_false_cleaned_tasks_without_deleting_files(self) -> None:
        now = 1_800_000_000_000
        src = self.root / "false_cleaned.mkv"
        dest = self.root / "false_cleaned_dest.mkv"
        src.write_bytes(b"D" * 4096)
        os.link(src, dest)
        pid = self._seed_eligible("4" * 40, src, dest, now=now)

        # 模拟历史假清理：已误标 TORRENT_CLEANED 但本地文件仍在
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_tasks SET state='TORRENT_CLEANED' WHERE pipeline_id=?", (pid,))
            db.execute("UPDATE pt_pipeline_files SET local_cleaned=1 WHERE pipeline_id=?", (pid,))

        prev = pt_cleanup.preview_cleanup(self.store, phase="full", now=now + 5000)
        self.assertEqual(prev["reconciled_count"], 1)
        self.assertEqual(prev["eligible_count"], 1)
        item = next(x for x in prev["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["reconciled_false_clean"])
        self.assertIn("此前误标已清理", item["false_clean_note"])
        # 红线：对账只恢复状态，绝不删除任何本地文件
        self.assertTrue(src.exists())
        self.assertTrue(dest.exists())

    def test_5_cleanup_tab_ui_displays_reconcile_alert_and_verify_result(self) -> None:
        text = (SRC / "PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("pt-reconcile-alert", text)
        self.assertIn("此前误标已清理，文件仍在", text)
        self.assertIn("清理失败", text)
        self.assertIn("复核结果：", text)
        self.assertIn("残留未删路径：", text)

    def test_6_sync_does_not_downgrade_verified_or_cleaned_and_preserves_cloud_path(self) -> None:
        now = 1_800_000_000_000
        ih = "5" * 40
        src = self.root / "stable_src.mkv"
        dest = self.root / "stable_dest.mkv"
        src.write_bytes(b"E" * 4096)
        os.link(src, dest)
        # sync_pipeline_state 使用 pt:{downloader}:{info_hash}
        pid = f"pt:qb-main:{ih}"
        strm = self.root / "stable.strm"
        strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc555", encoding="utf-8")
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": src.name,
                "state": "stalledUP",
                "size": 4096,
                "completed": 4096,
                "ratio": 2.0,
                "seeding_time": 800_000,
                "tracker": "https://demo.pt/announce",
                "content_path": str(src),
            }, [], now)
            tid = int(db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()["id"])
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, ?, 'qb-main', ?, 'Stable Movie', 'movie', 'DemoPT', 'VERIFIED', 4096, ?, ?, ?)
                """,
                (pid, tid, ih, now - 60_000, now - 120_000, now - 60_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, cloud_size, strm_path, size,
                    upload_status, verify_status, verify_detail_json,
                    strm_ok, ffprobe_ok, meta_ok, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, '/115/Movies/Stable.mkv', 'pc555', 4096, ?, 4096,
                          'SUCCESS', 'VERIFIED', '{"cloud_exists": true, "size_ok": true, "sha1_ok": true}',
                          1, 1, 1, 'VERIFIED', ?)
                """,
                (pid, tid, str(src), str(dest), str(strm), now - 60_000),
            )

        # 1) 周期同步不得将 VERIFIED 降级回 DOWNLOADED/DOWNLOADING/FAILED，也不得清空 cloud_path
        pt_pipeline.sync_pipeline_state(self.store, now=now + 10_000)
        with self.store.read() as db:
            trow = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
            frow = db.execute("SELECT cloud_path, strm_path FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(trow["state"], "VERIFIED")
        self.assertEqual(frow["cloud_path"], "/115/Movies/Stable.mkv")
        self.assertEqual(frow["strm_path"], str(strm))

        # 2) 即使任务曾被误标为 FAILED，只要文件云端路径与本地 STRM 正常，list_pipeline_tasks 自动自愈恢复为 done_seeding
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_tasks SET state='FAILED', last_error='误报异常' WHERE pipeline_id=?", (pid,))
        listed = pt_pipeline.list_pipeline_tasks(self.store, group="all", page=1, page_size=20)
        hit = next(x for x in listed["items"] if x["pipeline_id"] == pid)
        self.assertEqual(hit["friendly_group"], "done_seeding")
        self.assertEqual(hit["state"], "VERIFIED")
        self.assertEqual(listed["group_counts"]["abnormal"], 0)


if __name__ == "__main__":
    unittest.main()
