"""v0.9.41 回归测试：MP 整理目录残留定位与真删、不可见样本路径诊断、双状态矛盾消除、updated_at 不被同步刷新。"""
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


def _insert_task(
    store,
    *,
    pid: str,
    title: str,
    year: str = "2024",
    info_hash: str,
    local_src: str,
    transfer_dest: str = "",
    file_key: str = "movie.mkv",
    size: int = 4096,
    qb_status: str = "MISSING",
    state: str = "TORRENT_CLEANED",
    verify_status: str = "VERIFIED",
    cloud_path: str = "/115/Movies/Movie.mkv",
    strm_path: str = "",
    downloaded_bytes: int = 4096,
    total_bytes: int = 4096,
    updated_at: int,
) -> int:
    with store.write() as db:
        cur = db.execute(
            """
            INSERT INTO torrent_tasks(
                downloader, info_hash, generation, title, save_path, status,
                seeding_time_sec, ratio, uploaded_bytes, missing_count,
                added_at, last_seen
            ) VALUES ('qb', ?, 1, ?, '/downloads', ?, 720000, 1.5, 1000, ?, ?, ?)
            """,
            (info_hash, title, qb_status, 1 if qb_status == "MISSING" else 0, updated_at - 800000000, updated_at),
        )
        tid = int(cur.lastrowid)
        db.execute(
            """
            INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete)
            VALUES (?, 1, ?, ?, ?, ?, 1, 1)
            """,
            (tid, file_key, Path(file_key).name, local_src, size),
        )
        db.execute(
            """
            INSERT INTO pt_pipeline_tasks(
                pipeline_id, work_key, media_type, tmdb_id, title, year,
                downloader, info_hash, torrent_task_id, site_name, tracker_host,
                state, total_bytes, downloaded_bytes, uploaded_bytes, ratio,
                seeding_time_sec, estimated_pt_bytes, verified_at, retry_count,
                last_error, created_at, updated_at
            ) VALUES (?, 'movie:2024', 'movie', '2024', ?, ?,
                      'qb', ?, ?, '测试站', 'test.pt',
                      ?, ?, ?, 1000, 1.5,
                      720000, 0, ?, 0, '', ?, ?)
            """,
            (pid, title, year, info_hash, tid, state, total_bytes, downloaded_bytes, updated_at - 3600_000, updated_at - 7200_000, updated_at),
        )
        detail = json.dumps({
            "mode": "strict",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
        }, ensure_ascii=False)
        if not strm_path:
            auto_strm = Path(store.path).parent / f"{info_hash[:8]}.strm"
            auto_strm.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc941", encoding="utf-8")
            strm_path = str(auto_strm)
        db.execute(
            """
            INSERT INTO pt_pipeline_files(
                pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                cloud_path, cloud_pickcode, strm_path, cloud_size, cloud_sha1, local_sha1,
                size, upload_status, verify_status, strm_ok, local_cleaned,
                state, verify_detail_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pc941', ?, ?, 'aaa', 'aaa',
                      ?, 'SUCCESS', ?, 1, ?, ?, ?, ?)
            """,
            (
                pid, tid, file_key, local_src, transfer_dest,
                cloud_path, strm_path, size, size, verify_status,
                1 if state == "TORRENT_CLEANED" else 0,
                "LOCAL_CLEANED" if state == "TORRENT_CLEANED" else state,
                detail, updated_at,
            ),
        )
    return tid


class V0941ResidualAndConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = store_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.now = int(time() * 1000)
        pt_pipeline.save_pt_config(
            self.store,
            {"min_seed_hours": 1.0, "min_ratio": 0.0, "delay_cleanup_minutes": 0},
            now=self.now,
        )

    def tearDown(self) -> None:
        self.store.stop()
        self.tmp.cleanup()

    def test_a_mp_organized_library_residual_reconciled_and_actually_deleted(self) -> None:
        """qB 已删种且 local_src_path 不可见，但 MP 整理目录仍有重命名硬链/副本 -> 对账恢复并允许勾选真删释放空间。"""
        lib_dir = self.root / "media_link" / "电影" / "残留影片 (2024)"
        lib_dir.mkdir(parents=True)
        org_video = lib_dir / "残留影片 (2024).mkv"
        org_video.write_bytes(b"v" * 4096)
        import hashlib as _hl
        org_sha1 = _hl.sha1(b"v" * 4096).hexdigest()
        nfo = lib_dir / "残留影片 (2024).nfo"
        nfo.write_text("<movie/>", encoding="utf-8")

        pid = "pt:qb:residual111"
        _insert_task(
            self.store,
            pid=pid,
            title="残留影片",
            year="2024",
            info_hash="residual111",
            local_src="/vol1/downloads/Residual.2024.2160p.mkv",  # 容器不可见
            transfer_dest="",  # 甚至 transfer_dest_path 为空，靠整理目录扫描命中
            file_key="Residual.2024.2160p.mkv",
            size=4096,
            qb_status="MISSING",
            state="TORRENT_CLEANED",
            updated_at=self.now - 120_000,
        )
        with self.store.write() as db:
            db.execute("UPDATE pt_pipeline_files SET local_sha1=?, cloud_sha1=? WHERE pipeline_id=?", (org_sha1, org_sha1, pid))

        # 1. preview_cleanup 对账发现 MP 整理目录残留，恢复为可清理且不自动删文件
        prev = pt_cleanup.preview_cleanup(
            self.store,
            phase="full",
            now=self.now,
            qb_inspector=lambda _dl, _hs: ({}, ""),
            library_roots=[str(self.root / "media_link")],
        )
        self.assertEqual(prev["reconciled_count"], 1)
        diag = prev["reconcile_diagnostics"]
        self.assertEqual(diag["mp_library_hit_count"], 1)
        self.assertIn("/vol1/downloads/Residual.2024.2160p.mkv", diag["sample_invisible_paths"])
        self.assertTrue(org_video.exists())

        item = next(x for x in prev["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["eligible"])
        self.assertTrue(item["reconciled_false_clean"])
        self.assertIn("MP 整理目录残留", item["false_clean_note"])

        # 2. 用户勾选确认执行清理：即使 qB 删种返回 False（种子早已移除），仍真实删除整理目录残留并释放空间
        run = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda _dl, _ih, _df: False,
            qb_checker=lambda _dl, _ih: False,
            now=self.now + 1000,
        )
        self.assertEqual(run["cleaned_count"], 1)
        self.assertGreaterEqual(run["freed_bytes"], 4096)
        self.assertFalse(org_video.exists())
        self.assertFalse(nfo.exists())

    def test_c_no_dual_state_contradiction_between_completed_and_abnormal(self) -> None:
        """qB 缺失且 ready_files=0 的未确认任务在任务进度属于 abnormal，严禁同时出现在清理页「已清理/已完成」。"""
        pid = "pt:qb:contradict222"
        _insert_task(
            self.store,
            pid=pid,
            title="我和我的祖国",
            year="2019",
            info_hash="contradict222",
            local_src="/vol1/downloads/Motherland.mkv",
            file_key="Motherland.mkv",
            qb_status="MISSING",
            state="TORRENT_CLEANED",
            verify_status="PENDING",
            updated_at=self.now - 60_000,
        )
        tasks = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        self.assertEqual(tasks["group_counts"]["abnormal"], 1)

        prev = pt_cleanup.preview_cleanup(
            self.store,
            phase="full",
            now=self.now,
            qb_inspector=lambda _dl, _hs: ({}, ""),
            library_roots=[],
        )
        completed_pids = [x["pipeline_id"] for x in prev["completed_items"]]
        self.assertNotIn(pid, completed_pids)

    def test_d_paused_completed_torrent_not_stuck_in_progress_and_breakdown_exposed(self) -> None:
        """下载已完成(downloaded==total)仅暂停做种的任务不再被 qb_active 拖回进行中。"""
        strm = self.root / "PausedDone.2024.strm"
        strm.write_text("http://localhost:3001/115?pickcode=xyz", encoding="utf-8")
        pid = "pt:qb:pauseddone333"
        _insert_task(
            self.store,
            pid=pid,
            title="暂停做种已完成",
            info_hash="pauseddone333",
            local_src="/downloads/PausedDone.mkv",
            file_key="PausedDone.mkv",
            qb_status="PAUSED",
            state="DOWNLOADED",
            verify_status="PENDING",
            cloud_path="/115/Movies/PausedDone.mkv",
            strm_path=str(strm),
            downloaded_bytes=4096,
            total_bytes=4096,
            updated_at=self.now - 30_000,
        )
        tasks = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        item = next(x for x in tasks["items"] if x["pipeline_id"] == pid)
        self.assertEqual(item["state"], "VERIFIED")
        self.assertEqual(item["friendly_group"], "done_seeding")
        self.assertEqual(tasks["group_counts"]["in_progress"], 0)
        self.assertIsInstance(tasks["in_progress_breakdown"], dict)

    def test_e_sync_does_not_overwrite_updated_at_of_terminal_cleaned_tasks(self) -> None:
        """周期同步 sync_pipeline_state 严禁刷新已清理终态任务的 updated_at（防止全部显示同一秒假时间）。"""
        original_ts = self.now - 3_600_000  # 1 小时前
        pid = "pt:qb:keepstamp444"
        _insert_task(
            self.store,
            pid=pid,
            title="保留真实清理时间",
            info_hash="keepstamp444",
            local_src="/vol1/downloads/KeepStamp.mkv",
            file_key="KeepStamp.mkv",
            qb_status="MISSING",
            state="TORRENT_CLEANED",
            verify_status="VERIFIED",
            updated_at=original_ts,
        )
        pt_pipeline.sync_pipeline_state(self.store, now=self.now + 60_000)
        with self.store.read() as db:
            row = db.execute("SELECT updated_at FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(int(row["updated_at"]), original_ts)

    def test_f_async_qb_delete_waits_for_delayed_file_removal(self) -> None:
        """qB 异步删大文件：删种后轮询等待种子与源文件消失（超时上限内），不误判残留 failed。"""
        from threading import Thread
        from time import sleep

        src = self.root / "async_src.mkv"
        src.write_bytes(b"A" * 4096)
        pid = "pt:qb:asyncdel555"
        _insert_task(
            self.store,
            pid=pid,
            title="异步大文件删种",
            info_hash="asyncdel555",
            local_src=str(src),
            file_key="async_src.mkv",
            size=4096,
            qb_status="COMPLETE",
            state="VERIFIED",
            verify_status="VERIFIED",
            updated_at=self.now - 10_000,
        )
        state = {"in_qb": True}

        def delayed_remove():
            sleep(0.15)
            state["in_qb"] = False
            if src.exists():
                src.unlink()

        def fake_async_deleter(_dl, _ih, _df):
            Thread(target=delayed_remove, daemon=True).start()
            return True

        run = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=fake_async_deleter,
            qb_checker=lambda _dl, _ih: state["in_qb"],
            delete_wait_timeout=2.0,
            delete_poll_interval=0.05,
            now=self.now,
        )
        self.assertEqual(run["cleaned_count"], 1)
        self.assertEqual(run["freed_bytes"], 4096)
        self.assertFalse(src.exists())

    def test_g_retry_self_heals_when_torrent_confirmed_gone_in_qb_but_local_files_remain(self) -> None:
        """重试自愈：qB 明确确认种子已不存在，但已知源文件/硬链仍在 -> 门禁通过后直接 unlink 自愈完成。"""
        import os

        src = self.root / "retry_src.mkv"
        dest = self.root / "retry_dest.mkv"
        src.write_bytes(b"R" * 4096)
        os.link(src, dest)
        pid = "pt:qb:retryself666"
        _insert_task(
            self.store,
            pid=pid,
            title="重试自愈影片",
            info_hash="retryself666",
            local_src=str(src),
            transfer_dest=str(dest),
            file_key="retry_src.mkv",
            size=4096,
            qb_status="COMPLETE",
            state="VERIFIED",
            verify_status="VERIFIED",
            updated_at=self.now - 10_000,
        )

        run = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda _dl, _ih, _df: False,
            qb_checker=lambda _dl, _ih: False,  # qB 明确确认种子已不存在
            now=self.now,
        )
        self.assertEqual(run["cleaned_count"], 1)
        self.assertEqual(run["freed_bytes"], 4096)
        self.assertFalse(src.exists())
        self.assertFalse(dest.exists())

    def test_h_batch_pt_verify_interrupted_on_restart_and_completed_freed_bytes_real(self) -> None:
        """批量 pt_verify 重启后应被标记为 interrupted；已清理区 freed_bytes 使用真实腾出而非 total_bytes。"""
        core_jobs = plugin.core_jobs
        created = core_jobs.create_job(self.store, "pt_verify", now=self.now - 5000)
        marked = core_jobs.mark_stale_running_jobs_interrupted(self.store, exclude_job_ids=set(), now=self.now)
        self.assertGreaterEqual(marked, 1)
        job = core_jobs.get_job(self.store, created["job_id"])
        self.assertEqual(job["status"], "interrupted")

        # 已清理任务 total_bytes=8192，但无真实清理腾出记录 -> freed_bytes 应为 0（而非伪造 8192）
        pid = "pt:qb:realfreed777"
        _insert_task(
            self.store,
            pid=pid,
            title="无插件清理记录的归档项",
            info_hash="realfreed777",
            local_src="/vol1/downloads/Archived.mkv",
            file_key="Archived.mkv",
            size=8192,
            total_bytes=8192,
            qb_status="MISSING",
            state="TORRENT_CLEANED",
            verify_status="VERIFIED",
            updated_at=self.now - 5000,
        )
        prev = pt_cleanup.preview_cleanup(
            self.store, phase="full", now=self.now, qb_inspector=lambda _dl, _hs: ({}, ""), library_roots=[],
        )
        comp = next(x for x in prev["completed_items"] if x["pipeline_id"] == pid)
        self.assertEqual(comp["freed_bytes"], 0)
        self.assertEqual(comp["size_bytes"], 8192)


if __name__ == "__main__":
    unittest.main()
