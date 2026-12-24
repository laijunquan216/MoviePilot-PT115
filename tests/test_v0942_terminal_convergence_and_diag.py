"""v0.9.42 回归测试：防止 task_converged 回写 TORRENT_CLEANED 为 VERIFIED、消除已清理+有异常矛盾、自愈已误回写项。"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest

from support import load_plugin

plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
store_mod = plugin.store


def _seed(
    store,
    *,
    pid: str,
    title: str,
    info_hash: str,
    qb_status: str = "MISSING",
    state: str = "TORRENT_CLEANED",
    verify_status: str = "VERIFIED",
    local_cleaned: int = 1,
    now_ms: int,
) -> None:
    with store.write() as db:
        cur = db.execute(
            """
            INSERT INTO torrent_tasks(
                downloader, info_hash, generation, title, save_path, status,
                seeding_time_sec, ratio, uploaded_bytes, missing_count,
                added_at, last_seen
            ) VALUES ('qb', ?, 1, ?, '/media/电影', ?, 720000, 1.5, 1000, 1, ?, ?)
            """,
            (info_hash, title, qb_status, now_ms - 800000000, now_ms),
        )
        tid = int(cur.lastrowid)
        db.execute(
            """
            INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete)
            VALUES (?, 1, 'movie.mkv', 'movie.mkv', '/media/电影/movie.mkv', 4096, 1, 1)
            """,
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
            ) VALUES (?, 'movie:1', 'movie', '1', ?, '2024',
                      'qb', ?, ?, '测试站', 'test.pt',
                      ?, 4096, 4096, 1000, 1.5,
                      720000, 0, ?, 0, '', ?, ?)
            """,
            (pid, title, info_hash, tid, state, now_ms - 3600_000, now_ms - 7200_000, now_ms - 60_000),
        )
        db.execute(
            """
            INSERT INTO pt_pipeline_files(
                pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                cloud_path, strm_path, cloud_size, cloud_sha1, local_sha1,
                size, upload_status, verify_status, strm_ok, local_cleaned,
                state, verify_detail_json, updated_at
            ) VALUES (?, ?, 'movie.mkv', '/media/电影/movie.mkv', '',
                      '/115/movie.mkv', '', 4096, 'aaa', 'aaa',
                      4096, 'SUCCESS', ?, 1, ?, 'LOCAL_CLEANED', '{}', ?)
            """,
            (pid, tid, verify_status, local_cleaned, now_ms - 60_000),
        )


class V0942TerminalConvergenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = store_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.now = int(time() * 1000)

    def tearDown(self) -> None:
        self.store.stop()
        self.tmp.cleanup()

    def test_1_task_converged_does_not_revert_torrent_cleaned_back_to_verified(self) -> None:
        """打开任务进度页时，已清理终态 TORRENT_CLEANED 绝不可被 task_converged 改回 VERIFIED。"""
        pid = "pt:qb:cleaned111"
        _seed(self.store, pid=pid, title="信条", info_hash="cleaned111", state="TORRENT_CLEANED", verify_status="VERIFIED", now_ms=self.now)
        res = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        item = next(x for x in res["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["state"], "TORRENT_CLEANED")
        self.assertEqual(item["friendly_group"], "done_seeding")
        with self.store.read() as db:
            st = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["state"]
        self.assertEqual(st, "TORRENT_CLEANED")

    def test_2_live_cleaned_task_with_ready_files_zero_not_marked_abnormal(self) -> None:
        """《我和我的祖国》场景：pt_cleanup_runs 已有真实清理记录，即使 ready_files=0 也不得归入「有异常」。"""
        pid = "pt:qb:motherland222"
        _seed(self.store, pid=pid, title="我和我的祖国", info_hash="motherland222", state="TORRENT_CLEANED", verify_status="PENDING", now_ms=self.now)
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_cleanup_runs(
                    run_id, phase, mode, status, eligible_count, cleaned_count,
                    blocked_count, logical_bytes, freed_bytes, detail_json, created_at
                ) VALUES ('clean-live-1', 'full', 'live', 'completed', 1, 1, 0, 6947000000, 6947000000, ?, ?)
                """,
                (json.dumps([{"pipeline_id": pid, "action": "cleaned", "freed_bytes": 6947000000}]), self.now - 120_000),
            )
        res = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        item = next(x for x in res["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual(res["group_counts"]["abnormal"], 0)

    def test_3_previously_reverted_verified_missing_task_self_heals_back_to_torrent_cleaned(self) -> None:
        """此前被旧版 task_converged 误写回 VERIFIED 的已清理项（qB=MISSING 且 local_cleaned=1），自动自愈回 TORRENT_CLEANED。"""
        pid = "pt:qb:reverted333"
        _seed(self.store, pid=pid, title="满江红", info_hash="reverted333", state="VERIFIED", verify_status="VERIFIED", local_cleaned=1, now_ms=self.now)
        res = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        item = next(x for x in res["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["state"], "TORRENT_CLEANED")
        self.assertEqual(item["friendly_group"], "done_seeding")
        with self.store.read() as db:
            st = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["state"]
        self.assertEqual(st, "TORRENT_CLEANED")


if __name__ == "__main__":
    unittest.main()
