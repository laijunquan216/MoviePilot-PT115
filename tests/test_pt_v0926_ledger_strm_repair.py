from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import load_plugin


plugin, _ = load_plugin()
core_config = plugin.core_config
core_ledger = plugin.core_ledger
pt_verifier = plugin.pt_verifier
ROOT = Path(__file__).parents[1]


class FakeScrapeAdapter:
    def __init__(self):
        self.scraped_calls = []

    def scrape_strm(self, strm_path: str, media_info: dict):
        self.scraped_calls.append((strm_path, dict(media_info)))
        return {"scraped": True}


class PtV0926LedgerStrmRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.strm_root = self.root / "strm"
        self.strm_root.mkdir(parents=True, exist_ok=True)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        core_config.save_core_config(self.store, {
            "u115_library_roots": ["/影视资源"],
            "local_strm_root": str(self.strm_root),
            "strm_helper_origin": "http://127.0.0.1:3000",
            "strm_url_format": "pickcode",
        })

    def test_1_cleanup_s00e00_ghost_rows_and_preserve_tv_metadata_on_pt_verifier_writeback(self):
        # build_work_key 禁止生成 S00E00
        self.assertIsNone(core_ledger.build_work_key({"media_type": "tv", "tmdb_id": "250001", "season": 0, "episode": 0}))
        self.assertIsNone(core_ledger.build_work_key({"media_type": "tv", "tmdb_id": "250001", "season": None, "episode": None}))
        self.assertEqual(
            core_ledger.build_work_key({"media_type": "tv", "tmdb_id": "250001", "season": 1, "episode": 5}),
            "tv:250001:S01E05",
        )

        now = 1797000000000
        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            # 插入 24 集正常记录（每集 1000 字节，含完整海报/分类/档位）
            for ep in range(1, 25):
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, season, episode,
                        object_id, provider_id, pickcode, sha1, size, cloud_path,
                        rule_group, priority_rank, priority_label, pri_order,
                        strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
                    ) VALUES (?, 'tv', '250001', '低智商犯罪', 2025, 1, ?,
                              ?, ?, ?, '', 1000, ?,
                              '默认规则', 1, 'P1 4K', 100,
                              ?, 'present', '电视剧', '国产剧', 'https://img/poster.jpg', ?, ?)
                    """,
                    (
                        f"tv:250001:S01E{ep:02d}", ep,
                        f"obj-{ep}", f"prov-{ep}", f"pc-{ep}",
                        f"/影视资源/电视剧/国产剧/低智商犯罪 (2025)/Season 1/低智商犯罪 - S01E{ep:02d}.mkv",
                        str(self.strm_root / f"低智商犯罪 - S01E{ep:02d}.strm"),
                        f"DiZhiShang.S01E{ep:02d}.2160p.mkv",
                        now,
                    ),
                )
            # 注入历史 S00E00 幽灵脏行与重复 cloud_path 脏行
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, size, cloud_path, strm_status, updated_at
                ) VALUES ('tv:250001:f1', 'tv', '250001', '低智商犯罪', 2025, NULL, NULL,
                          'ghost-obj-1', 'ghost-prov-1', 1000, '/影视资源/电视剧/国产剧/低智商犯罪 (2025)/Season 1/低智商犯罪 - S01E01.mkv', 'valid', ?)
                """,
                (now - 10,),
            )
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, size, cloud_path, strm_status, updated_at
                ) VALUES ('tv:250001:S00E00', 'tv', '250001', '低智商犯罪', 2025, 0, 0,
                          'ghost-obj-2', 'ghost-prov-2', 24000, '/影视资源/电视剧/国产剧/低智商犯罪 (2025)/Season 1/ghost.mkv', 'missing', ?)
                """,
                (now - 5,),
            )

        # 触发一次持久化（增量/全量均会自动清理 S00E00 与重复 cloud_path 脏行，并拦截新 S00E00）
        persist_res = core_ledger.persist_library_ledger_entries(
            self.store,
            {
                "tv:250001:S00E00": {
                    "work_key": "tv:250001:S00E00", "media_type": "tv", "tmdb_id": "250001",
                    "title": "低智商犯罪", "year": 2025, "season": 0, "episode": 0,
                    "object_id": "", "provider_id": "", "pickcode": "", "sha1": "", "size": 9999,
                    "cloud_path": "/影视资源/ghost.mkv", "rule_group": "", "priority_rank": 0,
                    "priority_label": "未命中", "pri_order": 0, "strm_path": "", "strm_status": "missing",
                    "updated_at": now + 1,
                }
            },
            unrecognized=0,
            rule_group="默认规则",
            prune_missing=False,
        )
        self.assertGreaterEqual(persist_res["pruned"], 2)

        # 验证数据库内仅剩准确 24 集，容量 24000
        with self.store.read() as db:
            cnt = db.execute("SELECT COUNT(*) FROM core_library_ledger WHERE tmdb_id='250001'").fetchone()[0]
        self.assertEqual(cnt, 24)

        listed = core_ledger.list_library_ledger(self.store, grouped=True, library_roots=["/影视资源"])
        self.assertEqual(len(listed["items"]), 1)
        series = listed["items"][0]
        self.assertEqual(series["episode_count"], 24)
        self.assertEqual(series["total_size"], 24000)

        # 验证 pt_verifier 回写单集时：不会覆盖已有剧集海报/档位/分类，且跳过无季集脏文件
        task = {"work_key": "tv:250001", "media_type": "tv", "tmdb_id": "250001", "title": "低智商犯罪", "year": "2025"}
        pt_verifier._sync_verified_task_to_ledger(
            self.store,
            task,
            [
                {
                    "local_src_path": "/dl/低智商犯罪.S01E01.mkv",
                    "cloud_path": "/影视资源/电视剧/国产剧/低智商犯罪 (2025)/Season 1/低智商犯罪 - S01E01.mkv",
                    "strm_path": str(self.strm_root / "低智商犯罪 - S01E01.strm"),
                    "cloud_pickcode": "pc-1",
                    "cloud_size": 1000,
                },
                {
                    "local_src_path": "/dl/无季集花絮.mkv",
                    "cloud_path": "/影视资源/电视剧/国产剧/低智商犯罪 (2025)/无季集花絮.mkv",
                    "strm_path": str(self.strm_root / "无季集花絮.strm"),
                    "cloud_size": 500,
                },
            ],
            now=now + 1000,
        )
        with self.store.read() as db:
            ep1 = dict(db.execute("SELECT * FROM core_library_ledger WHERE work_key='tv:250001:S01E01'").fetchone())
            total_cnt = db.execute("SELECT COUNT(*) FROM core_library_ledger WHERE tmdb_id='250001'").fetchone()[0]
        self.assertEqual(total_cnt, 24)
        self.assertEqual(ep1["poster_url"], "https://img/poster.jpg")
        self.assertEqual(ep1["priority_label"], "P1 4K")
        self.assertEqual(ep1["category"], "国产剧")
        self.assertEqual(ep1["strm_status"], "present")

    def test_2_and_3_missing_strm_filter_repair_and_unified_ui_status(self):
        now = 1797000000000
        ok_strm = self.strm_root / "电影" / "正常电影 (2024)" / "正常电影 (2024).strm"
        ok_strm.parent.mkdir(parents=True, exist_ok=True)
        ok_strm.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc-ok", encoding="utf-8")

        with self.store.write() as db:
            core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                    pickcode, size, cloud_path, strm_path, strm_status, top_category, category, updated_at
                ) VALUES
                  ('movie:1001', 'movie', '1001', '羞羞的铁拳', 2017, 'obj-1001', 'prov-1001', 'pcxiuxiu0001', 2000,
                   '/影视资源/电影/华语电影/羞羞的铁拳 (2017)/羞羞的铁拳 (2017).mkv', '', 'missing', '电影', '华语电影', ?),
                  ('movie:1002', 'movie', '1002', '午夜规则', 2024, 'obj-1002', 'prov-1002', 'pcwuye000002', 3000,
                   '/影视资源/电影/外语电影/午夜规则 (2024)/午夜规则 (2024).mkv', '', 'missing', '电影', '外语电影', ?),
                  ('movie:1003', 'movie', '1003', '正常电影', 2024, 'obj-1003', 'prov-1003', 'pcok00000003', 4000,
                   '/影视资源/电影/正常电影 (2024)/正常电影 (2024).mkv', ?, 'valid', '电影', '', ?)
                """,
                (now, now - 1, str(ok_strm), now - 2),
            )

        # 验证 valid 归一化为 present，且 strm_filter='missing' 准确筛选出 2 部缺 STRM 作品
        all_data = core_ledger.list_library_ledger(self.store, grouped=True, library_roots=["/影视资源"])
        self.assertEqual(all_data["total_missing_strm"], 2)
        by_wk = {x["work_key"]: x for x in all_data["items"]}
        self.assertEqual(by_wk["movie:1003"]["strm_status"], "present")

        missing_only = core_ledger.list_library_ledger(
            self.store, grouped=True, strm_filter="missing", library_roots=["/影视资源"]
        )
        self.assertEqual(missing_only["total"], 2)
        self.assertEqual({x["work_key"] for x in missing_only["items"]}, {"movie:1001", "movie:1002"})

        cfg = core_config.load_core_config(self.store)
        adapter = FakeScrapeAdapter()

        # 单片补齐《羞羞的铁拳》
        single_res = core_ledger.repair_missing_strm_and_scrape(
            self.store,
            cfg,
            adapter,
            work_keys=["movie:1001"],
            build_strm_url=plugin.core_executor.build_p115_strm_url,
            write_strm=plugin.core_executor.write_local_strm,
            now=now + 100,
        )
        self.assertEqual(single_res["total_targets"], 1)
        self.assertEqual(single_res["repaired"], 1)
        self.assertEqual(single_res["scraped"], 1)
        self.assertEqual(single_res["failed"], 0)
        xiuxiu_strm = self.strm_root / "电影" / "华语电影" / "羞羞的铁拳 (2017)" / "羞羞的铁拳 (2017).strm"
        self.assertTrue(xiuxiu_strm.is_file())
        self.assertIn("pcxiuxiu0001", xiuxiu_strm.read_text(encoding="utf-8"))

        # 批量一键补齐剩余《午夜规则》
        batch_res = core_ledger.repair_missing_strm_and_scrape(
            self.store,
            cfg,
            adapter,
            work_keys=None,
            build_strm_url=plugin.core_executor.build_p115_strm_url,
            write_strm=plugin.core_executor.write_local_strm,
            now=now + 200,
        )
        self.assertEqual(batch_res["total_targets"], 1)
        self.assertEqual(batch_res["repaired"], 1)
        self.assertEqual(batch_res["scraped"], 1)
        self.assertEqual(len(adapter.scraped_calls), 2)

        after_all = core_ledger.list_library_ledger(self.store, grouped=True, library_roots=["/影视资源"])
        self.assertEqual(after_all["total_missing_strm"], 0)
        self.assertTrue(all(x["strm_status"] == "present" for x in after_all["items"]))

        # 验证 CoreLibraryTab.vue 前端契约：统一 STRM 样式 + 缺STRM筛选 + 单片/批量补齐按钮
        vue_src = (ROOT / "plugins.v3/pt115orchestrator/src/CoreLibraryTab.vue").read_text(encoding="utf-8")
        self.assertIn("s === 'present' || s === 'valid'", vue_src)
        self.assertIn("STRM正常", vue_src)
        self.assertIn("缺STRM", vue_src)
        self.assertIn("一键补齐缺失STRM并刮削", vue_src)
        self.assertIn("补齐STRM并刮削", vue_src)
        self.assertIn("/core/library/repair-strm", vue_src)


if __name__ == "__main__":
    unittest.main()
