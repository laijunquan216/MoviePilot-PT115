"""v0.9.44 回归测试：/media/link 整理目录唯一副本(nlink=1)残留通过 strm_path 镜像与清洗片名+精确大小定位并真删释放空间。"""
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
core_config = plugin.core_config
store_mod = plugin.store


class V0944LinkResidualDiscoveryTests(unittest.TestCase):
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

    def test_1_verified_nezha_with_empty_dest_finds_and_deletes_link_sole_copy_via_strm_mirror(self) -> None:
        """《哪吒之魔童闹海》真实场景：源已删、qB已删、transfer_dest_path为空、title为原始PT名，但 /media/link 下仍有 11.4GB(nlink=1) 整理文件 -> 通过 strm_path 镜像精准定位并真删释放空间。"""
        strm_root = self.root / "strm"
        link_root = self.root / "media_link"
        strm_file = strm_root / "电影" / "动画电影" / "哪吒之魔童闹海 (2025)" / "哪吒之魔童闹海 (2025) - 2160p.strm"
        strm_file.parent.mkdir(parents=True)
        strm_file.write_text("http://localhost:3001/redirect_url?pickcode=pcnezha", encoding="utf-8")

        org_dir = link_root / "电影" / "动画电影" / "哪吒之魔童闹海 (2025)"
        org_dir.mkdir(parents=True)
        org_mkv = org_dir / "哪吒之魔童闹海 (2025) - 2160p.mkv"
        org_mkv.write_bytes(b"N" * 8192)
        org_nfo = org_dir / "哪吒之魔童闹海 (2025) - 2160p.nfo"
        org_nfo.write_text("<movie/>", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_storage": "u115",
            "u115_library_roots": ["/115/影视"],
            "local_strm_root": str(strm_root),
        })

        pid = "pt:qb:nezha2025"
        with self.store.write() as db:
            cur = db.execute(
                """
                INSERT INTO torrent_tasks(
                    downloader, info_hash, generation, title, save_path, status,
                    seeding_time_sec, ratio, uploaded_bytes, missing_count, added_at, last_seen
                ) VALUES ('qb', 'nezha2025', 1, '哪吒之魔童闹海.Ne.Zha.2.2025.2160p.WEB-DL.H265.DTS5.1-CHDWEB',
                          '/media/电影', 'COMPLETE', 720000, 1.0, 0, 0, ?, ?)
                """,
                (self.now - 800_000_000, self.now),
            )
            tid = int(cur.lastrowid)
            db.execute(
                "INSERT INTO task_files(task_id, revision, file_key, name, full_path, size, selected, complete) VALUES (?,1,'nz.mkv','nz.mkv','/media/电影/deleted_nz.mkv',8192,1,1)",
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
                ) VALUES (?, 'movie:980477', 'movie', '980477',
                          '哪吒之魔童闹海.Ne.Zha.2.2025.2160p.WEB-DL.H265.DTS5.1-CHDWEB', '2025',
                          'qb', 'nezha2025', ?, '站', 'pt', 'VERIFIED', 8192, 8192, 0, 1.0,
                          720000, 0, ?, 0, '', ?, ?)
                """,
                (pid, tid, self.now - 3600_000, self.now - 7200_000, self.now),
            )
            detail = json.dumps({
                "mode": "strict", "cloud_exists": True, "size_ok": True, "sha1_ok": True,
                "strm": {"exists": True, "readable": True, "matches_cloud": True},
            })
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, cloud_pickcode, strm_path, cloud_size, cloud_sha1, local_sha1,
                    size, upload_status, verify_status, strm_ok, local_cleaned,
                    state, verify_detail_json, updated_at
                ) VALUES (?, ?, 'nz.mkv', '/media/电影/deleted_nz.mkv', '',
                          '/115/影视/电影/动画电影/哪吒之魔童闹海 (2025)/哪吒之魔童闹海 (2025) - 2160p.mkv', 'pcnezha', ?,
                          8192, 'aaa', 'aaa', 8192, 'SUCCESS', 'VERIFIED', 1, 0, 'VERIFIED', ?, ?)
                """,
                (pid, tid, str(strm_file), detail, self.now),
            )

        run = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            confirmed=True,
            pipeline_ids=[pid],
            qb_deleter=lambda _dl, _ih, _df: False,
            qb_checker=lambda _dl, _ih: False,
            library_roots=[str(link_root)],
            now=self.now,
        )
        self.assertEqual(run["cleaned_count"], 1)
        self.assertGreaterEqual(run["freed_bytes"], 8192)
        self.assertFalse(org_mkv.exists())
        self.assertFalse(org_nfo.exists())

    def test_2_reconcile_finds_torrent_cleaned_link_residual_with_raw_pt_release_title(self) -> None:
        """TORRENT_CLEANED 历史任务 title 为原始 PT 发布名且无 strm_path，通过清洗片名关键词 + 精确字节大小定位 /media/link 残留并恢复对账。"""
        link_root = self.root / "media_link2"
        org_dir = link_root / "电影" / "外语电影" / "哈利波特与魔法石 (2001)"
        org_dir.mkdir(parents=True)
        org_mkv = org_dir / "哈利波特与魔法石 (2001) - 1080p.mkv"
        org_mkv.write_bytes(b"H" * 12345)

        pid = "pt:qb:hp2001"
        with self.store.write() as db:
            cur = db.execute(
                """
                INSERT INTO torrent_tasks(
                    downloader, info_hash, generation, title, save_path, status,
                    seeding_time_sec, ratio, uploaded_bytes, missing_count, added_at, last_seen
                ) VALUES ('qb', 'hp2001', 1, '哈利·波特与魔法石.2001.加长版.1080p.国粤台英四语',
                          '/media/电影', 'MISSING', 720000, 1.0, 0, 1, ?, ?)
                """,
                (self.now - 800_000_000, self.now),
            )
            tid = int(cur.lastrowid)
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, tracker_host,
                    state, total_bytes, downloaded_bytes, uploaded_bytes, ratio,
                    seeding_time_sec, estimated_pt_bytes, verified_at, retry_count,
                    last_error, created_at, updated_at
                ) VALUES (?, 'movie:671', 'movie', '671',
                          '哈利·波特与魔法石.2001.加长版.1080p.国粤台英四语', '2001',
                          'qb', 'hp2001', ?, '站', 'pt', 'TORRENT_CLEANED', 12345, 12345, 0, 1.0,
                          720000, 0, ?, 0, '', ?, ?)
                """,
                (pid, tid, self.now - 3600_000, self.now - 7200_000, self.now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                    cloud_path, strm_path, cloud_size, cloud_sha1, local_sha1,
                    size, upload_status, verify_status, strm_ok, local_cleaned,
                    state, verify_detail_json, updated_at
                ) VALUES (?, ?, 'hp.mkv', '/media/电影/deleted_hp.mkv', '',
                          '', '', 12345, 'aaa', 'aaa', 12345, 'SUCCESS', 'VERIFIED', 1, 1, 'LOCAL_CLEANED', '{}', ?)
                """,
                (pid, tid, self.now),
            )

        res = pt_cleanup.reconcile_false_cleaned_tasks(
            self.store,
            now=self.now,
            qb_inspector=lambda _dl, _hs: ({}, ""),
            library_roots=[str(link_root)],
        )
        self.assertEqual(res["reconciled_count"], 1)
        self.assertEqual(res["diagnostics"]["mp_library_hit_count"], 1)
        self.assertIn(str(org_mkv), res["items"][0]["existing_paths"])
        # 对账只恢复状态，绝不自动删除文件
        self.assertTrue(org_mkv.exists())


if __name__ == "__main__":
    unittest.main()
