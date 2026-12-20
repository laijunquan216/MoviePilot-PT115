from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
pt_pipeline = plugin.pt_pipeline
qb = plugin.qb
core_ledger = plugin.core_ledger


class PtV096PolishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = plugin.Store(Path(self.tmp.name) / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_neutral_historical_and_reset_stats_baseline(self):
        t_old = 1700000000000
        t_new = 1796864410000
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, tracker_host, state, total_bytes, downloaded_bytes, uploaded_bytes,
                    estimated_pt_bytes, created_at, updated_at
                ) VALUES ('pt:qb:old', '', 'movie', '', '历史老种', 'qb', '1111', '天空', 'tracker.hdsky.me',
                          'SEEDING', 10000, 10000, 500, 0, ?, ?)
                """,
                (t_old, t_old),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                    site_name, tracker_host, state, total_bytes, downloaded_bytes, uploaded_bytes,
                    estimated_pt_bytes, created_at, updated_at
                ) VALUES ('pt:qb:new', '', 'movie', '', '新增追片', 'qb', '2222', '彩虹岛', 'chdbits.xyz',
                          'SEEDING', 5000, 5000, 8000, 5000, ?, ?)
                """,
                (t_new, t_new),
            )

        # 未设起点：历史老种不标红高风险，归为中性 historical
        s_all = pt_pipeline.get_site_contribution_stats(self.store)
        self.assertEqual(s_all["summary"]["task_count"], 2)
        by_site = {s["site_name"]: s for s in s_all["sites"]}
        self.assertEqual(by_site["天空"]["ratio_risk"], "historical")

        # 重置统计起点为 t_new - 1000：仅统计此后新增的 1 个任务
        pt_pipeline.reset_stats_baseline(self.store, since_ms=t_new - 1000)
        s_after = pt_pipeline.get_site_contribution_stats(self.store)
        self.assertEqual(s_after["summary"]["task_count"], 1)
        self.assertEqual(s_after["summary"]["downloaded_bytes"], 5000)

        # 清空起点恢复全部历史
        pt_pipeline.reset_stats_baseline(self.store, since_ms=0)
        self.assertEqual(pt_pipeline.get_site_contribution_stats(self.store)["summary"]["task_count"], 2)

    def test_2_multi_tracker_domain_merge_and_custom_aliases(self):
        now = 1796864410000
        pt_pipeline.save_pt_config(self.store, {
            "tracker_site_aliases": {"my-custom-pt.org": "自定义私站"},
        })
        with self.store.write() as db:
            for idx, host in enumerate(("chdbits.xyz", "ptchdbits.co", "rainbowisland.co", "cinefiles.info", "tracker.my-custom-pt.org")):
                db.execute(
                    """
                    INSERT INTO pt_pipeline_tasks(
                        pipeline_id, work_key, media_type, tmdb_id, title, downloader, info_hash,
                        site_name, tracker_host, state, total_bytes, downloaded_bytes, uploaded_bytes,
                        estimated_pt_bytes, created_at, updated_at
                    ) VALUES (?, '', 'movie', '', ?, 'qb', ?, ?, ?, 'SEEDING', 1000, 1000, 2000, 0, ?, ?)
                    """,
                    (f"pt:qb:{idx}", f"片{idx}", f"{idx:040x}", host, host, now, now),
                )

        stats = pt_pipeline.get_site_contribution_stats(self.store)
        by_name = {s["site_name"]: s for s in stats["sites"]}
        self.assertIn("彩虹岛", by_name)
        self.assertEqual(by_name["彩虹岛"]["task_count"], 3)
        self.assertIn("CineFiles", by_name)
        self.assertIn("自定义私站", by_name)

    def test_3_qb_deleted_residual_task_auto_archived_out_of_in_progress(self):
        now = 1796864410000
        ih = "3" * 40
        with self.store.write() as db:
            qb.observe(db, "qb-main", ih, {
                "name": "刷流旧种.mkv", "state": "downloading",
                "total_size": 1000, "size": 1000, "completed": 200, "amount_left": 800,
            }, (qb.TorrentFile("id:0", "刷流旧种.mkv", "/dl/a.mkv", 1000, True, False),), now - 5000)
            # 模拟在 qB 中手动删种后的一次轮询（raw=None -> missing_count=1）
            qb.observe(db, "qb-main", ih, None, None, now)

        pt_pipeline.sync_pipeline_state(self.store, now=now)
        res = pt_pipeline.list_pipeline_tasks(self.store)
        self.assertEqual(res["group_counts"]["in_progress"], 0)
        self.assertEqual(res["group_counts"]["abnormal"], 0)
        self.assertEqual(res["items"][0]["state"], "TORRENT_CLEANED")

    def test_4_renamed_tv_file_fallback_matches_ledger_by_tmdb_and_episode(self):
        strm_root = Path(self.tmp.name) / "strm"
        strm = strm_root / "电视剧/英剧/Punch Drunk Woman/Season 1/Punch Drunk Woman - S01E01.strm"
        strm.parent.mkdir(parents=True, exist_ok=True)
        strm.write_text("http://localhost/redirect_url?pickcode=pc1\n", encoding="utf-8")
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, season, episode,
                    object_id, provider_id, cloud_path, strm_path, updated_at
                ) VALUES ('tv:123:1:1', 'tv', '123', 'Punch Drunk Woman', 1, 1,
                          'obj1', 'file1', '/影视资源/电视剧/英剧/Punch Drunk Woman/Punch Drunk Woman - S01E01.mkv', ?, ?)
                """,
                (str(strm), 1796864410000),
            )
            result = pt_pipeline._fallback_uploaded_from_ledger_or_strm(
                db,
                work_key='tv:123',
                fname='Punch-Drunk.Woman.S01E01.1080p.WEB-DL.mkv',
                tr_dest='/media/整理后/完全不同的文件名.mkv',
                library_roots=['/影视资源'],
                strm_root=str(strm_root),
                tmdb_id='123', media_type='tv', title='Punch Drunk Woman', season=1, episode=1,
            )
        self.assertIsNotNone(result)
        self.assertEqual(result["strm_path"], str(strm))


if __name__ == "__main__":
    unittest.main()
