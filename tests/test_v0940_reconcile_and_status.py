"""v0.9.40 回归测试：假清理多源对账（qB现存/路径映射/下载目录扫描/诊断不吞错）与任务状态归位。"""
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


def _seed_cleaned_task(
    store,
    *,
    pid: str,
    title: str,
    info_hash: str,
    local_src: str,
    transfer_dest: str = "",
    file_key: str = "movie.mkv",
    qb_status: str = "COMPLETE",
    state: str = "TORRENT_CLEANED",
    verify_status: str = "VERIFIED",
    cloud_path: str = "/115/Movies/Movie.mkv",
    strm_path: str = "",
    last_error: str = "",
    now_ms: int,
) -> int:
    with store.write() as db:
        cur = db.execute(
            """
            INSERT INTO torrent_tasks(
                downloader, info_hash, generation, title, save_path, status,
                seeding_time_sec, ratio, uploaded_bytes, missing_count,
                added_at, last_seen
            ) VALUES ('qb', ?, 1, ?, '/downloads', ?, 720000, 1.5, 1000, 0, ?, ?)
            """,
            (info_hash, title, qb_status, now_ms - 800000000, now_ms),
        )
        tid = int(cur.lastrowid)
        db.execute(
            """
            INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete)
            VALUES (?, 1, ?, ?, ?, 1024, 1, 1)
            """,
            (tid, file_key, Path(file_key).name, local_src),
        )
        db.execute(
            """
            INSERT INTO pt_pipeline_tasks(
                pipeline_id, work_key, media_type, tmdb_id, title, year,
                downloader, info_hash, torrent_task_id, site_name, tracker_host,
                state, total_bytes, downloaded_bytes, uploaded_bytes, ratio,
                seeding_time_sec, estimated_pt_bytes, verified_at, retry_count,
                last_error, created_at, updated_at
            ) VALUES (?, 'movie:2024', 'movie', '2024', ?, '2024',
                      'qb', ?, ?, '测试站', 'test.pt',
                      ?, 1024, 1024, 1000, 1.5,
                      720000, 0, ?, 0, ?, ?, ?)
            """,
            (pid, title, info_hash, tid, state, now_ms - 3600_000, last_error, now_ms - 7200_000, now_ms),
        )
        detail = json.dumps({
            "mode": "strict",
            "cloud_exists": True,
            "size_ok": True,
            "sha1_ok": True,
            "strm": {"exists": True, "readable": True, "matches_cloud": True},
        }, ensure_ascii=False)
        db.execute(
            """
            INSERT INTO pt_pipeline_files(
                pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                cloud_path, strm_path, cloud_size, cloud_sha1, local_sha1,
                size, upload_status, verify_status, strm_ok, local_cleaned,
                state, verify_detail_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1024, 'aaa', 'aaa',
                      1024, 'SUCCESS', ?, 1, 1, ?, ?, ?)
            """,
            (
                pid, tid, file_key, local_src, transfer_dest,
                cloud_path, strm_path, verify_status,
                "LOCAL_CLEANED" if state == "TORRENT_CLEANED" else state,
                detail, now_ms,
            ),
        )
    return tid


class ReconcileAndStatusTests(unittest.TestCase):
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

    def test_reconcile_restores_when_local_path_invisible_in_container_but_qb_torrent_exists(self) -> None:
        """用户实测核心场景：local_src_path 为容器不可见的宿主机路径，但 qB 种子仍在 -> 必须恢复并归位至保种中·已完成。"""
        pid = "pt:qb:hostonly111"
        _seed_cleaned_task(
            self.store,
            pid=pid,
            title="宿主机路径影片",
            info_hash="hostonly111",
            local_src="/vol1/1000/downloads/HostOnly.2024.mkv",
            file_key="HostOnly.2024.mkv",
            qb_status="PAUSED",  # qB 暂停做种也不得拖回「进行中」
            now_ms=self.now,
        )

        def fake_qb_inspector(downloader: str, hashes: list[str]):
            self.assertEqual(downloader, "qb")
            self.assertIn("hostonly111", hashes)
            return (
                {
                    "hostonly111": {
                        "hash": "hostonly111",
                        "save_path": "/vol1/1000/downloads",
                        "content_path": "/vol1/1000/downloads/HostOnly.2024.mkv",
                        "name": "HostOnly.2024.mkv",
                        "state": "pausedUP",
                    }
                },
                "",
            )

        prev = pt_cleanup.preview_cleanup(
            self.store, phase="full", now=self.now, qb_inspector=fake_qb_inspector,
        )
        self.assertEqual(prev["reconciled_count"], 1)
        diag = prev["reconcile_diagnostics"]
        self.assertEqual(diag["checked_tasks"], 1)
        self.assertEqual(diag["container_invisible_count"], 1)
        self.assertEqual(diag["qb_exists_count"], 1)
        self.assertEqual(diag["reconciled_count"], 1)
        self.assertEqual(diag["qb_errors"], [])
        self.assertEqual(diag["write_error"], "")

        # 清理页必须出现该恢复项并标记 reconciled_false_clean，绝不自动删除
        item = next(x for x in prev["items"] if x["pipeline_id"] == pid)
        self.assertTrue(item["reconciled_false_clean"])
        self.assertIn("qB 种子仍在", item["false_clean_note"])

        # 任务进度页归位：必须进入 done_seeding（保种中·已完成），绝不进入 in_progress 或 abnormal
        tasks = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        t_item = next(x for x in tasks["items"] if x["pipeline_id"] == pid)
        self.assertEqual(t_item["state"], "VERIFIED")
        self.assertEqual(t_item["friendly_group"], "done_seeding")
        self.assertEqual(tasks["group_counts"]["in_progress"], 0)
        self.assertEqual(tasks["group_counts"]["abnormal"], 0)

    def test_reconcile_supports_bidirectional_path_maps(self) -> None:
        """宿主机路径经 path_maps 映射到容器路径后命中磁盘文件 -> 自动恢复。"""
        container_dl = self.root / "container_downloads"
        container_dl.mkdir(parents=True)
        real_file = container_dl / "MappedFilm.2024.mkv"
        real_file.write_bytes(b"x" * 1024)

        pid = "pt:qb:mapped222"
        _seed_cleaned_task(
            self.store,
            pid=pid,
            title="路径映射影片",
            info_hash="mapped222",
            local_src="/vol1/1000/downloads/MappedFilm.2024.mkv",
            file_key="MappedFilm.2024.mkv",
            now_ms=self.now,
        )
        res = pt_cleanup.reconcile_false_cleaned_tasks(
            self.store,
            now=self.now,
            path_maps=[("/vol1/1000/downloads", str(container_dl))],
            qb_inspector=lambda _dl, _hs: ({}, ""),
        )
        self.assertEqual(res["reconciled_count"], 1)
        self.assertEqual(res["diagnostics"]["exists_on_disk_count"], 1)
        self.assertTrue(real_file.exists())

    def test_reconcile_empty_path_falls_back_to_download_dir_scan_and_reports_counts(self) -> None:
        """local_src_path 为空且 qB 未命中时，通过下载目录扫描命中并记录 empty_path_count 与 download_dir_hit_count。"""
        dl_dir = self.root / "scan_dl"
        (dl_dir / "Sub").mkdir(parents=True)
        media = dl_dir / "Sub" / "EmptyPathFilm.2024.mkv"
        media.write_bytes(b"y" * 2048)

        pid = "pt:qb:emptypath333"
        _seed_cleaned_task(
            self.store,
            pid=pid,
            title="空路径影片",
            info_hash="emptypath333",
            local_src="",
            file_key="EmptyPathFilm.2024.mkv",
            now_ms=self.now,
        )
        res = pt_cleanup.reconcile_false_cleaned_tasks(
            self.store,
            now=self.now,
            qb_inspector=lambda _dl, _hs: ({}, ""),
            download_roots=[str(dl_dir)],
        )
        self.assertEqual(res["reconciled_count"], 1)
        diag = res["diagnostics"]
        self.assertEqual(diag["empty_path_count"], 1)
        self.assertEqual(diag["download_dir_hit_count"], 1)
        self.assertTrue(media.exists())

    def test_reconcile_does_not_swallow_qb_or_readonly_store_errors(self) -> None:
        """qB 查询报错与只读 Store 写库报错必须暴露在 diagnostics，不得静默吞掉。"""
        pid = "pt:qb:roerr444"
        media = self.root / "RoErr.2024.mkv"
        media.write_bytes(b"z" * 1024)
        _seed_cleaned_task(
            self.store,
            pid=pid,
            title="只读库测试",
            info_hash="roerr444",
            local_src=str(media),
            file_key="RoErr.2024.mkv",
            now_ms=self.now,
        )
        readonly_store = store_mod.Store(self.root / "pt115.sqlite3")  # 未 start()，模拟旧 _read_store()
        prev = pt_cleanup.preview_cleanup(
            readonly_store,
            phase="full",
            now=self.now,
            qb_inspector=lambda dl, _hs: (None, f"qBittorrent({dl}) 连接超时"),
        )
        diag = prev["reconcile_diagnostics"]
        self.assertEqual(diag["checked_tasks"], 1)
        self.assertEqual(diag["exists_on_disk_count"], 1)
        self.assertEqual(len(diag["qb_errors"]), 1)
        self.assertIn("连接超时", diag["qb_errors"][0])
        self.assertTrue(bool(diag["write_error"]))

    def test_stalled_downloaded_with_valid_cloud_and_strm_heals_out_of_in_progress(self) -> None:
        """已完成云端与 STRM 但停留在 DOWNLOADED 的任务自动归位 done_seeding；真异常留在 abnormal 并给出可操作原因。"""
        strm_file = self.root / "Healed.2024.strm"
        strm_file.write_text("http://localhost:3001/115?pickcode=abc", encoding="utf-8")

        _seed_cleaned_task(
            self.store,
            pid="pt:qb:healed555",
            title="停滞中间态自愈",
            info_hash="healed555",
            local_src=str(self.root / "Healed.2024.mkv"),
            file_key="Healed.2024.mkv",
            qb_status="COMPLETE",
            state="DOWNLOADED",
            verify_status="PENDING",
            cloud_path="/115/Movies/Healed.2024.mkv",
            strm_path=str(strm_file),
            now_ms=self.now,
        )
        _seed_cleaned_task(
            self.store,
            pid="pt:qb:realfail666",
            title="真实异常任务",
            info_hash="realfail666",
            local_src=str(self.root / "Missing.2024.mkv"),
            file_key="Missing.2024.mkv",
            qb_status="ERROR",
            state="FAILED",
            verify_status="FAILED",
            cloud_path="",
            strm_path="",
            last_error="",
            now_ms=self.now,
        )

        tasks = pt_pipeline.list_pipeline_tasks(self.store, page=1, page_size=50)
        by_pid = {x["pipeline_id"]: x for x in tasks["items"]}
        self.assertEqual(by_pid["pt:qb:healed555"]["state"], "VERIFIED")
        self.assertEqual(by_pid["pt:qb:healed555"]["friendly_group"], "done_seeding")
        self.assertEqual(by_pid["pt:qb:realfail666"]["friendly_group"], "abnormal")
        self.assertTrue(bool(by_pid["pt:qb:realfail666"]["friendly_error"]))
        self.assertEqual(tasks["group_counts"]["in_progress"], 0)
        self.assertEqual(tasks["group_counts"]["abnormal"], 1)


if __name__ == "__main__":
    unittest.main()
