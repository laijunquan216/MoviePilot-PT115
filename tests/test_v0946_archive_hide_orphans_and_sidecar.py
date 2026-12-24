"""v0.9.46 回归测试：已清理与已忽略任务从任务进度彻底隐藏、整理目录存量残留（如罗小黑战记）核验清理、Season父剧集刮削目录一并清理。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest

from support import load_plugin

plugin, _ = load_plugin()
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
core_config = plugin.core_config
core_ledger = plugin.core_ledger
store_mod = plugin.store


class V0946FeedbackBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = store_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.now = int(time() * 1000)

    def tearDown(self) -> None:
        self.store.stop()
        self.tmp.cleanup()

    def test_1_hide_archived_hides_cleaned_and_dismissed_tasks_even_after_refresh(self) -> None:
        """任务进度开启 hide_archived=True 时，已清理项与点「忽略/移除」后的项从全部与保种中·已完成彻底消失。"""
        with self.store.write() as db:
            for pid, title, state in (
                ("pt:qb:cleaned1", "已清理旧片", "TORRENT_CLEANED"),
                ("pt:qb:fail2", "雷霆特攻队", "FAILED"),
                ("pt:qb:active3", "保种中新片", "VERIFIED"),
            ):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, year,
                        downloader, info_hash, site_name, tracker_host,
                        state, total_bytes, downloaded_bytes, uploaded_bytes, ratio,
                        seeding_time_sec, estimated_pt_bytes, verified_at, retry_count,
                        last_error, created_at, updated_at
                    ) VALUES (?, '', 'movie', '', ?, '2025', 'qb', ?, '站', 'pt',
                              ?, 1024, 1024, 0, 1.0, 36000, 0, ?, 0, '', ?, ?)
                    """,
                    (pid, title, pid[-8:], state, self.now, self.now, self.now),
                )

        # 忽略雷霆特攻队
        pt_pipeline.dismiss_pipeline_task(self.store, "pt:qb:fail2", now=self.now + 1000)

        # 前端刷新（hide_archived=True）
        res = pt_pipeline.list_pipeline_tasks(self.store, hide_archived=True)
        pids = [x["pipeline_id"] for x in res["items"]]
        self.assertEqual(pids, ["pt:qb:active3"])
        self.assertEqual(res["group_counts"]["all"], 1)
        self.assertEqual(res["group_counts"]["done_seeding"], 1)
        self.assertEqual(res["group_counts"]["abnormal"], 0)
        self.assertEqual(res["archived_hidden_count"], 2)

    def test_2_scan_and_clean_orphan_library_video_and_sidecar_dirs(self) -> None:
        """《罗小黑战记》场景：不在 pt_pipeline_tasks 中的整理目录存量视频，经 115+STRM 核验后可安全清理；未入库视频受保护；纯刮削残留目录可一并清理。"""
        strm_root = self.root / "strm"
        link_root = self.root / "media_link"

        # 1) 已上传 115 且有本地 STRM 的存量孤立视频（罗小黑战记）
        lh_strm = strm_root / "电影" / "动画电影" / "罗小黑战记 (2019)" / "罗小黑战记 (2019).strm"
        lh_strm.parent.mkdir(parents=True)
        lh_strm.write_text("http://localhost:3001/redirect_url?pickcode=pclh", encoding="utf-8")

        lh_dir = link_root / "电影" / "动画电影" / "罗小黑战记 (2019)"
        lh_dir.mkdir(parents=True)
        lh_mkv = lh_dir / "罗小黑战记 (2019).mkv"
        lh_mkv.write_bytes(b"L" * 8192)
        lh_nfo = lh_dir / "罗小黑战记 (2019).nfo"
        lh_nfo.write_text("<movie/>", encoding="utf-8")
        (lh_dir / "Thumbs.db").write_bytes(b"db")

        # 2) 未入库 115 的孤立视频（必须受保护禁止清理）
        unverified_dir = link_root / "电影" / "外语电影" / "未上传影片 (2025)"
        unverified_dir.mkdir(parents=True)
        unverified_mkv = unverified_dir / "未上传影片 (2025).mkv"
        unverified_mkv.write_bytes(b"U" * 4096)

        # 3) 仅剩 NFO/海报的无视频空刮削目录（含 Season 1 子目录与父剧集 tvshow.nfo）
        sidecar_show = link_root / "电视剧" / "国产剧" / "空剧集 (2024)"
        (sidecar_show / "Season 1").mkdir(parents=True)
        (sidecar_show / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
        (sidecar_show / "poster.jpg").write_bytes(b"img")
        (sidecar_show / "Season 1" / "ep1.nfo").write_text("<ep/>", encoding="utf-8")

        core_config.save_core_config(self.store, {
            "u115_storage": "u115",
            "u115_library_roots": ["/115/影视"],
            "local_strm_root": str(strm_root),
        })
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, season, episode,
                    object_id, provider_id, cloud_path, strm_path, pickcode, size, sha1, strm_status, updated_at
                ) VALUES ('movie:596928', 'movie', '596928', '罗小黑战记', 0, 0,
                          'objlh', 'fidlh', '/115/影视/电影/动画电影/罗小黑战记 (2019)/罗小黑战记 (2019).mkv', ?, 'pclh', 8192, '', 'valid', ?)
                """,
                (str(lh_strm), self.now),
            )

        scan = pt_cleanup.scan_orphan_library_residuals(self.store, library_roots=[str(link_root)])
        self.assertEqual(scan["safe_video_count"], 1)
        by_path = {v["path"]: v for v in scan["orphan_videos"]}
        self.assertTrue(by_path[str(lh_mkv)]["safe_to_clean"])
        self.assertFalse(by_path[str(unverified_mkv)]["safe_to_clean"])
        self.assertEqual(scan["sidecar_dir_count"], 1)
        self.assertEqual(scan["sidecar_dirs"][0]["path"], str(sidecar_show))

        # 执行受控清理（故意把未入库视频也传进去，验证会被保护跳过）
        run = pt_cleanup.clean_orphan_library_residuals(
            self.store,
            video_paths=[str(lh_mkv), str(unverified_mkv)],
            dir_paths=[str(sidecar_show)],
            dry_run=False,
            confirmed=True,
            library_roots=[str(link_root)],
            now=self.now,
        )
        self.assertEqual(run["cleaned_count"], 2)
        self.assertEqual(run["skipped_count"], 1)
        self.assertGreaterEqual(run["freed_bytes"], 8192)
        # 罗小黑战记视频与整个刮削目录（含 Thumbs.db / NFO）已彻底删除
        self.assertFalse(lh_mkv.exists())
        self.assertFalse(lh_dir.exists())
        # 空剧集目录已删除，但分类目录保留
        self.assertFalse(sidecar_show.exists())
        self.assertTrue((link_root / "电视剧" / "国产剧").is_dir())
        # 未入库视频完好保留
        self.assertTrue(unverified_mkv.exists())

    def test_3_remove_scraped_folders_cleans_parent_show_dir_after_season_empty(self) -> None:
        """删除 Season 1 最后一个视频后，父剧集目录若仅剩 tvshow.nfo/poster.jpg 也一并清空。"""
        show_dir = self.root / "media_link" / "电视剧" / "国产剧" / "示例剧 (2025)"
        season_dir = show_dir / "Season 1"
        season_dir.mkdir(parents=True)
        (show_dir / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
        (show_dir / "poster.webp").write_bytes(b"webp")
        (season_dir / "S01E01.nfo").write_text("<ep/>", encoding="utf-8")

        deleted, _log, _freed = pt_cleanup._remove_scraped_folders({str(season_dir)}, dry_run=False)
        self.assertFalse(season_dir.exists())
        self.assertFalse(show_dir.exists())
        self.assertTrue((self.root / "media_link" / "电视剧" / "国产剧").is_dir())
        self.assertTrue(any("示例剧 (2025)" in p for p in deleted))


if __name__ == "__main__":
    unittest.main()
