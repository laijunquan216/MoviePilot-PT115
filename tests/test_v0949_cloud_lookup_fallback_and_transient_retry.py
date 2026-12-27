"""v0.9.49 回归测试：115 云端查询暂不可用不误判终态 FAILED/不误报 STRM 不匹配、get_file_item_strict 异常回退、存量 FAILED 自动自愈。"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest

from support import load_plugin

plugin_mod, _ = load_plugin()
pt_verifier = plugin_mod.pt_verifier
pt_pipeline = plugin_mod.pt_pipeline
store_mod = plugin_mod.store


class V0949TransientVerifyAndFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = store_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.now = int(time() * 1000)

    def tearDown(self) -> None:
        self.store.stop()
        self.tmp.cleanup()

    def _seed_westworld_task(self, pid: str, *, state: str = "UPLOADED", verify_status: str = "PENDING") -> Path:
        strm = self.root / "Westworld - S02E01.strm"
        strm.write_text("http://192.168.1.2:3000/redirect_url?pickcode=pcwws02e01\n", encoding="utf-8")
        with self.store.write() as db:
            cur = db.execute(
                """
                INSERT INTO torrent_tasks(
                    downloader, info_hash, generation, title, save_path, status,
                    seeding_time_sec, ratio, uploaded_bytes, missing_count, added_at, last_seen
                ) VALUES ('qb', ?, 1, 'Westworld.S02', '/media/剧', 'COMPLETE',
                          3600, 0.5, 0, 0, ?, ?)
                """,
                (pid[-8:], self.now - 10_000, self.now),
            )
            tid = int(cur.lastrowid)
            db.execute(
                "INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete) VALUES (?,1,'s02e01.mkv','Westworld.S02E01.mkv','/media/剧/Westworld.S02E01.mkv',4096,1,1)",
                (tid,),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, tracker_host,
                    state, total_bytes, downloaded_bytes, uploaded_bytes, ratio,
                    seeding_time_sec, estimated_pt_bytes, verified_at, retry_count,
                    last_error, created_at, updated_at
                ) VALUES (?, 'tv:63247', 'tv', '63247', '西部世界 S02', '2018',
                          'qb', ?, ?, '站', 'pt', ?, 4096, 4096, 0, 0.5,
                          3600, 0, 0, 0, '', ?, ?)
                """,
                (pid, pid[-8:], tid, state, self.now - 10_000, self.now - 10_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, strm_path, cloud_size, cloud_sha1, local_sha1,
                    size, upload_status, verify_status, strm_ok, local_cleaned,
                    state, verify_detail_json, updated_at
                ) VALUES (?, ?, 's02e01.mkv', '/media/剧/Westworld.S02E01.mkv', '',
                          '/115/剧/西部世界 (2016)/Season 2/西部世界 - S02E01.mkv', ?,
                          0, '', '', 4096, 'SUCCESS', ?, 0, 0, ?, '{}', ?)
                """,
                (pid, tid, str(strm), verify_status, state, self.now - 10_000),
            )
        return strm

    def test_1_transient_cloud_unavailable_stays_pending_and_increments_retry_not_failed(self) -> None:
        """西部世界 S02/S04 场景：115 云端查询返回 None 时，STRM 为 redirect_url?pickcode=... 不得误报不匹配或终态 FAILED，应保持 PENDING/UPLOADED 并递增 retry_count。"""
        pid = "pt:qb:wws02a01"
        self._seed_westworld_task(pid, state="UPLOADED", verify_status="PENDING")

        res = pt_verifier.verify_pipeline_task(
            self.store,
            pid,
            cloud_lookup=lambda _p: None,
            enable_ffprobe=False,
            local_fast=False,
            now=self.now,
        )
        self.assertEqual(res["state"], "UPLOADED")
        self.assertEqual(res["failed_files"], 0)
        self.assertIn("115 云端查询暂不可用", res["last_error"])
        self.assertNotIn("STRM 路径与预期云端文件不匹配", res["last_error"])

        with self.store.read() as db:
            trow = db.execute("SELECT state, retry_count FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
            frow = db.execute("SELECT verify_status, verify_detail_json FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(trow["state"], "UPLOADED")
        self.assertEqual(int(trow["retry_count"]), 1)
        self.assertEqual(frow["verify_status"], "PENDING")
        detail = json.loads(frow["verify_detail_json"])
        self.assertTrue(detail["strm"]["pending_cloud"])

    def test_2_existing_failed_task_self_heals_via_verify_pending_tasks_when_cloud_recovers(self) -> None:
        """存量已被旧版误标为 FAILED 的西部世界任务，云端恢复后由 verify_pending_tasks(local_fast=False) 自动自愈推进至 VERIFIED。"""
        pid = "pt:qb:wws04b02"
        self._seed_westworld_task(pid, state="FAILED", verify_status="FAILED")

        real_sha1 = "a" * 40
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_files SET local_sha1=? WHERE pipeline_id=?", (real_sha1, pid))
        batch = pt_verifier.verify_pending_tasks(
            self.store,
            local_fast=False,
            cloud_lookup=lambda p: {
                "exists": True,
                "file_id": "fid-ww-04",
                "pickcode": "pcwws02e01",
                "size": 4096,
                "sha1": real_sha1,
                "path": p,
            },
            enable_ffprobe=False,
            throttle_seconds=0.0,
            now=self.now + 1000,
        )
        self.assertEqual(batch["checked"], 1)
        self.assertEqual(batch["verified"], 1)
        self.assertEqual(batch["failed"], 0)
        with self.store.read() as db:
            trow = db.execute("SELECT state, last_error, verified_at FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(trow["state"], "VERIFIED")
        self.assertEqual(trow["last_error"], "")
        self.assertGreater(int(trow["verified_at"]), 0)

    def test_3_strm_pickcode_url_accepted_when_cloud_exists_without_pickcode_field(self) -> None:
        """云端文件已确认存在（大小一致）但 StorageChain 未返回 pickcode 时，合法 P115StrmHelper pickcode 链接不被误判不匹配。"""
        strm = self.root / "pickcode_only.strm"
        strm.write_text("http://192.168.1.2:3000/redirect_url?pickcode=abc123xyz\n", encoding="utf-8")
        out = pt_verifier.verify_strm_file(
            strm,
            expected_pickcode="",
            expected_cloud_path="/115/剧/西部世界 - S02E01.mkv",
            cloud_unavailable=False,
        )
        # v0.9.74 P0（T09）：缺少预期 pickcode 且链接不含云端文件名时，不得盲目放行 matches_cloud=True
        self.assertTrue(out["exists"])
        self.assertTrue(out["readable"])
        self.assertFalse(out["matches_cloud"])
        out_exact = pt_verifier.verify_strm_file(
            strm,
            expected_pickcode="abc123xyz",
            expected_cloud_path="/115/剧/西部世界 - S02E01.mkv",
            cloud_unavailable=False,
        )
        self.assertTrue(out_exact["matches_cloud"])


if __name__ == "__main__":
    unittest.main()
