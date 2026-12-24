"""v0.9.38 回归测试：strict 上传证据自愈、已清理/已完成区、延迟缓冲倒计时与批量核验去向汇总。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

plugin, _ = load_plugin()
pt_verifier = plugin.pt_verifier
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb


class V0938CleanupVisibilityAndHealTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def _seed_task(
        self,
        pid: str,
        *,
        state: str = "SEEDING",
        upload_status: str = "WAITING",
        verified_at: int = 0,
        cloud_path: str = "/115/Movies/Demo (2024)/Demo.mkv",
        payload: bytes = b"V" * 4096,
        now: int = 1_800_000_000_000,
    ) -> tuple[Path, Path, str]:
        src = self.root / f"{pid.replace(':', '_')}.mkv"
        src.write_bytes(payload)
        strm = self.root / f"{pid.replace(':', '_')}.strm"
        strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc999", encoding="utf-8")
        (self.root / f"{pid.replace(':', '_')}.nfo").write_text("<movie/>", encoding="utf-8")
        (self.root / "poster.jpg").write_bytes(b"JPG")
        sha1 = hashlib.sha1(payload).hexdigest()
        ih = pid.split(":")[-1]
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": "Demo.2024",
                "state": "stalledUP",
                "progress": 1.0,
                "amount_left": 0,
                "size": len(payload),
                "completed": len(payload),
                "ratio": 2.0,
                "seeding_time": 800_000,
                "tracker": "https://demo.pt/announce",
                "content_path": str(src),
            }, [], now)
            tid_row = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()
            tid = int(tid_row["id"]) if tid_row else None
            if tid is not None:
                db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, ?, 'qb-main', ?, 'Demo Movie', 'movie', 'DemoPT', ?, ?, ?, ?, ?)
                """,
                (pid, tid, ih, state, len(payload), verified_at, now - 3_600_000, now - 60_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, strm_path,
                    size, upload_status, verify_status, verify_detail_json, state, updated_at
                ) VALUES (?, ?, 'f1', ?, ?, ?, ?, ?, 'PENDING', '{}', 'UPLOADED', ?)
                """,
                (pid, tid, str(src), cloud_path, str(strm), len(payload), upload_status, now - 60_000),
            )
        return src, strm, sha1

    def test_1_strict_verify_heals_missing_upload_status_and_blocks_when_cloud_missing(self) -> None:
        now = 1_800_000_000_000
        pid_ok = "qb-main:" + "1" * 40
        _src, _strm, sha1 = self._seed_task(pid_ok, state="SEEDING", upload_status="WAITING", verified_at=0, now=now)

        # 1) 云端文件存在 + 大小/SHA1 一致 + STRM 匹配可读 -> strict 核验应自愈 upload_status='SUCCESS' 并推进 VERIFIED
        out = pt_verifier.verify_pipeline_task(
            self.store,
            pid_ok,
            local_fast=False,
            cloud_lookup=lambda p: {
                "exists": True,
                "file_id": "fid-1",
                "pickcode": "pc999",
                "size": 4096,
                "sha1": sha1,
                "path": p,
            },
            throttle_seconds=0.0,
            now=now,
        )
        self.assertEqual(out["state"], "VERIFIED")
        with self.store.read() as db:
            frow = db.execute("SELECT upload_status, verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?", (pid_ok,)).fetchone()
            trow = db.execute("SELECT state, verified_at FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid_ok,)).fetchone()
        self.assertEqual(frow["upload_status"], "SUCCESS")
        self.assertTrue(json.loads(frow["verify_detail_json"]).get("upload_healed"))
        self.assertEqual(trow["state"], "VERIFIED")
        self.assertEqual(trow["verified_at"], now)

        # 清理门禁 g4（all_media_uploaded）正式通过；配置 30 分钟冷静期后应处于 waiting_delay_only 且返回倒计时
        pt_pipeline.save_pt_config(self.store, {
            "cleanup_timing_policy": "after_seed",
            "min_seed_hours": 0,
            "min_ratio": 0.0,
            "delay_cleanup_minutes": 30,
        })
        ev = pt_cleanup.evaluate_cleanup_gates(self.store, pid_ok, phase="full", now=now + 60_000)
        self.assertFalse(ev["eligible"])
        self.assertTrue(ev["waiting_delay_only"], ev["blocked_reasons"])
        self.assertGreater(ev["delay_remaining_seconds"], 1700)
        self.assertEqual(ev["delay_ready_at"], now + 30 * 60 * 1000)
        g4 = next(g for g in ev["gates"] if g["key"] == "all_media_uploaded")
        self.assertTrue(g4["passed"])

        # 2) 云端确实不存在 -> 明确报 FAILED，绝不自愈 upload_status
        pid_missing = "qb-main:" + "2" * 40
        self._seed_task(pid_missing, state="SEEDING", upload_status="WAITING", verified_at=0, now=now)
        out_missing = pt_verifier.verify_pipeline_task(
            self.store,
            pid_missing,
            local_fast=False,
            cloud_lookup=lambda p: {"exists": False, "file_id": "", "pickcode": "", "size": 0, "sha1": "", "path": p},
            throttle_seconds=0.0,
            now=now,
        )
        self.assertEqual(out_missing["state"], "FAILED")
        with self.store.read() as db:
            frow2 = db.execute("SELECT upload_status FROM pt_pipeline_files WHERE pipeline_id=?", (pid_missing,)).fetchone()
        self.assertEqual(frow2["upload_status"], "WAITING")

    def test_2_preview_cleanup_exposes_completed_items_and_strict_pending_catches_seeding_stuck(self) -> None:
        now = 1_800_000_000_000
        pid_cleaned = "qb-main:" + "3" * 40
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, downloader, info_hash, title, media_type, site_name,
                    state, total_bytes, verified_at, created_at, updated_at
                ) VALUES (?, 'qb-main', ?, 'Already Cleaned Movie', 'movie', 'DemoPT',
                          'TORRENT_CLEANED', 8192, ?, ?, ?)
                """,
                (pid_cleaned, "3" * 40, now - 7_200_000, now - 7_200_000, now - 300_000),
            )
        prev = pt_cleanup.preview_cleanup(self.store, phase="full", now=now)
        self.assertEqual(prev["completed_count"], 1)
        self.assertEqual(prev["completed_items"][0]["pipeline_id"], pid_cleaned)
        self.assertEqual(prev["completed_items"][0]["state"], "TORRENT_CLEANED")
        self.assertEqual(prev["completed_items"][0]["freed_bytes"], 0)
        self.assertEqual(prev["completed_items"][0]["size_bytes"], 8192)

        # 卡在 SEEDING 且 upload_status='WAITING' 的项会被默认 strict verify_pending_tasks 捕获
        pid_stuck = "qb-main:" + "4" * 40
        _s, _st, sha1 = self._seed_task(pid_stuck, state="SEEDING", upload_status="WAITING", verified_at=0, now=now)
        res = pt_verifier.verify_pending_tasks(
            self.store,
            local_fast=False,
            cloud_lookup=lambda p: {"exists": True, "file_id": "fid-4", "pickcode": "pc999", "size": 4096, "sha1": sha1, "path": p},
            throttle_seconds=0.0,
            now=now,
        )
        self.assertEqual(res["checked"], 1)
        self.assertEqual(res["verified"], 1)

    def test_3_cleanup_tab_ui_has_verify_summary_completed_section_and_countdown(self) -> None:
        text = (SRC / "PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("pt-verify-summary", text)
        self.assertIn("通过且可清理", text)
        self.assertIn("通过但等延迟缓冲", text)
        self.assertNotIn("pt-cleanup-completed-sec", text)
        self.assertIn("pt-cleanup-runs-sec", text)
        self.assertIn("delay_cleanup_minutes", text)
        self.assertIn("pagedRuns.items", text)
        self.assertIn("冷静期剩余", text)
        self.assertIn("syncCountdownTimer", text)


if __name__ == "__main__":
    unittest.main()
