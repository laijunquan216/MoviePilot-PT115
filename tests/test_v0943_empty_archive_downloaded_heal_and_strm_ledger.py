"""v0.9.43 回归测试：qB与本地均已空壳归档收敛、DOWNLOADED 已有本地 STRM 自动推进待核验、特殊字符片名按 STRM/pickcode 回查账本。"""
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
pt_verifier = plugin.pt_verifier
core_config = plugin.core_config
core_ledger = plugin.core_ledger
store_mod = plugin.store


class V0943RegressionTests(unittest.TestCase):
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

    def test_1_verified_task_gone_from_qb_and_disk_archives_cleanly_with_zero_freed(self) -> None:
        """VERIFIED 6项场景：qB 明确确认种子已不存在且磁盘源/整理文件均已消失 -> 勾选清理自动归档 TORRENT_CLEANED，freed_bytes=0。"""
        pid = "pt:qb:empty666"
        with self.store.write() as db:
            cur = db.execute(
                """
                INSERT INTO torrent_tasks(
                    downloader, info_hash, generation, title, save_path, status,
                    seeding_time_sec, ratio, uploaded_bytes, missing_count, added_at, last_seen
                ) VALUES ('qb', 'empty666', 1, '哪吒之魔童闹海', '/media/电影', 'COMPLETE',
                          720000, 1.0, 0, 0, ?, ?)
                """,
                (self.now - 800_000_000, self.now),
            )
            tid = int(cur.lastrowid)
            db.execute(
                "INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete) VALUES (?,1,'f.mkv','f.mkv','/nonexistent/f.mkv',4096,1,1)",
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
                ) VALUES (?, 'movie:1', 'movie', '1', '哪吒之魔童闹海', '2025',
                          'qb', 'empty666', ?, '站', 'pt', 'VERIFIED', 4096, 4096, 0, 1.0,
                          720000, 0, ?, 0, '', ?, ?)
                """,
                (pid, tid, self.now - 3600_000, self.now - 7200_000, self.now),
            )
            detail = json.dumps({
                "mode": "strict", "cloud_exists": True, "size_ok": True, "sha1_ok": True,
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
            })
            strm_empty666 = self.root / "empty666.strm"
            strm_empty666.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc666", encoding="utf-8")
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, strm_path, cloud_size, cloud_sha1, local_sha1,
                    size, upload_status, verify_status, strm_ok, local_cleaned,
                    state, verify_detail_json, updated_at
                ) VALUES (?, ?, 'f.mkv', '/nonexistent/f.mkv', '',
                          '/115/f.mkv', 'pc666', ?, 4096, 'aaa', 'aaa',
                          4096, 'SUCCESS', 'VERIFIED', 1, 0, 'VERIFIED', ?, ?)
                """,
                (pid, tid, str(strm_empty666), detail, self.now),
            )

        run = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda _dl, _ih, _df: False,
            qb_checker=lambda _dl, _ih: False,
            now=self.now,
        )
        self.assertEqual(run["cleaned_count"], 1)
        self.assertEqual(run["freed_bytes"], 0)
        self.assertEqual(run["items"][0]["action"], "cleaned")
        self.assertIn("自动归档收敛", run["items"][0]["verify_result"])
        with self.store.read() as db:
            st = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()["state"]
        self.assertEqual(st, "TORRENT_CLEANED")

    def test_2_downloaded_task_with_existing_strm_advances_to_uploaded_on_sync(self) -> None:
        """DOWNLOADED 35项场景：文件已有本地存在的 strm_path 但 cloud_path 为空 -> sync 通过账本补齐 cloud_path 并推进为 UPLOADED。"""
        strm_root = self.root / "strm"
        strm_file = strm_root / "电视剧" / "逐玉 (2026)" / "Season 1" / "逐玉 - S01E07.strm"
        strm_file.parent.mkdir(parents=True)
        strm_file.write_text("http://localhost:3001/redirect_url?pickcode=pc07", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_storage": "u115",
            "u115_library_roots": ["/115/影视"],
            "local_strm_root": str(strm_root),
        })
        pid = "pt:qb:dlstrm777"
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, season, episode,
                    object_id, provider_id, cloud_path, strm_path, pickcode, size, sha1, strm_status, updated_at
                ) VALUES ('tv:999:1:7', 'tv', '999', '逐玉', 1, 7,
                          'obj7', 'fid7', '/115/影视/电视剧/逐玉 (2026)/Season 1/逐玉 - S01E07.mkv', ?, 'pc07', 4096, 'deadbeef', 'valid', ?)
                """,
                (str(strm_file), self.now),
            )
            cur = db.execute(
                """
                INSERT INTO torrent_tasks(
                    downloader, info_hash, generation, title, save_path, status,
                    seeding_time_sec, ratio, uploaded_bytes, missing_count, added_at, last_seen
                ) VALUES ('qb', 'dlstrm777', 1, 'Pursuit.of.Jade.S01E07.2026.mkv', '/media/剧', 'COMPLETE',
                          200000, 0.0, 0, 0, ?, ?)
                """,
                (self.now - 200_000_000, self.now),
            )
            tid = int(cur.lastrowid)
            db.execute(
                "INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete) VALUES (?,1,'e07.mkv','Pursuit.of.Jade.S01E07.mkv','/media/剧/Pursuit.of.Jade.S01E07.mkv',4096,1,1)",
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
                ) VALUES (?, '', '', '', 'Pursuit.of.Jade.S01E07.2026.mkv', '',
                          'qb', 'dlstrm777', ?, '站', 'pt', 'DOWNLOADED', 4096, 4096, 0, 0.0,
                          200000, 0, 0, 0, '', ?, ?)
                """,
                (pid, tid, self.now - 100_000, self.now - 100_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, strm_path, cloud_size, cloud_sha1, local_sha1,
                    size, upload_status, verify_status, strm_ok, local_cleaned,
                    state, verify_detail_json, updated_at
                ) VALUES (?, ?, 'e07.mkv', '/media/剧/Pursuit.of.Jade.S01E07.mkv', '',
                          '', ?, 0, '', '', 4096, 'PENDING', 'PENDING', 0, 0, 'DOWNLOADED', '{}', ?)
                """,
                (pid, tid, str(strm_file), self.now - 100_000),
            )

        pt_pipeline.sync_pipeline_state(self.store, now=self.now)
        with self.store.read() as db:
            trow = db.execute("SELECT state FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
            frow = db.execute("SELECT upload_status, cloud_path FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchone()
        self.assertEqual(trow["state"], "UPLOADED")
        self.assertEqual(frow["upload_status"], "SUCCESS")
        self.assertIn("逐玉 - S01E07.mkv", frow["cloud_path"])

    def test_3_verifier_recovers_fullwidth_asterisk_title_via_strm_pickcode_ledger(self) -> None:
        """《雷霆特攻队*》场景：cloud_path 含全角 ＊ 导致直查返回 None，按可读 .strm 的 pickcode 回查账本并核验通过。"""
        strm_file = self.root / "雷霆特攻队＊ (2025) - 1080p.strm"
        strm_file.write_text("http://localhost:3001/redirect_url?pickcode=pcthunder", encoding="utf-8")
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, season, episode,
                    object_id, provider_id, cloud_path, strm_path, pickcode, size, sha1, strm_status, updated_at
                ) VALUES ('movie:986056', 'movie', '986056', '雷霆特攻队*', 0, 0,
                          'obj-tb', 'fid-tb', '/115/Movies/雷霆特攻队* (2025) - 1080p.mkv', ?, 'pcthunder', 4096, '', 'valid', ?)
                """,
                (str(strm_file), self.now),
            )

        res = pt_verifier.verify_pipeline_file(
            self.store,
            {
                "local_src_path": "",
                "transfer_dest_path": "",
                "cloud_path": "/115/Movies/雷霆特攻队＊ (2025) - 1080p.mkv",
                "strm_path": str(strm_file),
                "size": 4096,
            },
            cloud_lookup=lambda _p: None,
            enable_ffprobe=False,
        )
        # v0.9.74 P0（T03）：远端云端查询不可用（None）时严禁回查历史账本伪造 VERIFIED，保持 PENDING 待远端恢复
        self.assertEqual(res["verify_status"], "PENDING")
        self.assertFalse(res["detail"]["cloud_exists"])


if __name__ == "__main__":
    unittest.main()
