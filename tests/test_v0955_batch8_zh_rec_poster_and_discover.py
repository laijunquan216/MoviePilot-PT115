"""v0.9.55 第八批需求回归测试（覆盖 1~6 项）：
1. 中文名清洗（前缀/后缀粘连年份、括号演员名、广告尾巴）、豆瓣+IMDb桥接、置信度分级（宁可不认不可认错）及 BDMV/STREAM/*.m2ts 原盘排除；
2. 执行失败横幅关闭按钮；
3. 探索选片豆瓣海报走 MP 原生图片代理；
4. 探索选片默认排除演唱会/纪录片/真人秀等非影视；
5. 探索选片每页 30/60/90 可选与跨页勾选；
6. 资源库清单缺海报回退 TMDB/豆瓣补齐并回写账本。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_ledger = _PLUGIN.core_ledger
core_mp_adapter = _PLUGIN.core_mp_adapter
pt_scheduler = _PLUGIN.pt_scheduler

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0955Batch8RegressionTests(unittest.TestCase):
    def _new_store(self, root: Path) -> Store:
        store = Store(root / "pt115.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_chinese_cleaning_douban_bridge_confidence_and_bdmv_m2ts(self) -> None:
        # 1a. 前缀/后缀粘连年份、括号演员名、站点广告尾巴清洗
        t1, y1 = core_mp_adapter.extract_clean_title_year("/大包/1976少林木人巷(成龙)-高清电影天堂.mkv")
        self.assertEqual((t1, y1), ("少林木人巷", 1976))
        t2, y2 = core_mp_adapter.extract_clean_title_year("/大包/唐山大兄1971（李小龙主演）_国粤双语.mp4")
        self.assertEqual((t2, y2), ("唐山大兄", 1971))
        t3, y3 = core_mp_adapter.extract_clean_title_year("/大包/醉拳[阳光电影].mkv")
        self.assertEqual((t3, y3), ("醉拳", None))

        # 1b. 严格置信度分级：宁可不认不可认错
        rec_ok = {"tmdb_id": "111", "title": "少林木人巷", "year": 1976}
        self.assertEqual(core_mp_adapter.evaluate_recognition_confidence("少林木人巷", 1976, rec_ok), "confirmed")
        # 缺年份 -> suspected（不自动入库）
        self.assertEqual(core_mp_adapter.evaluate_recognition_confidence("少林木人巷", None, rec_ok), "suspected")
        # 年份冲突 -> rejected
        self.assertEqual(core_mp_adapter.evaluate_recognition_confidence("少林木人巷", 1999, rec_ok), "rejected")
        # 片名不吻合 -> rejected
        self.assertEqual(core_mp_adapter.evaluate_recognition_confidence("唐山大兄", 1976, rec_ok), "rejected")

        # 1c. 豆瓣兜底搜索 + IMDb 桥接 TMDB（映射不到 TMDB 返回 None）
        bridged = core_mp_adapter._douban_bridge_recognize(
            "少林木人巷",
            1976,
            douban_searcher=lambda q: [{"title": "少林木人巷", "year": 1976, "imdb_id": "tt0075203", "type": "movie"}],
            imdb_resolver=lambda imdb, t: {"media_type": "movie", "tmdb_id": "11659", "title": "少林木人巷", "year": 1976},
        )
        self.assertIsNotNone(bridged)
        assert bridged is not None
        self.assertEqual(bridged["tmdb_id"], "11659")
        self.assertEqual(bridged["confidence"], "confirmed")

        no_tmdb = core_mp_adapter._douban_bridge_recognize(
            "少林木人巷",
            1976,
            douban_searcher=lambda q: [{"title": "少林木人巷", "year": 1976, "imdb_id": ""}],
            imdb_resolver=lambda imdb, t: None,
        )
        self.assertIsNone(no_tmdb)

        # 1d. BDMV/STREAM/00000.m2ts 归原盘排除 + suspected 识别不自动判 ADD
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            cfg = core_config.CoreLoopConfig(
                u115_storage="115网盘",
                u115_library_roots=["/影视资源"],
                u115_package_roots=["/大包"],
                priority_rule_group="PT115",
            )
            fake_adapter = core_mp_adapter.MPNativeAdapter(
                recognize_fn=lambda p: (
                    {"media_type": "movie", "tmdb_id": "222", "title": "醉拳", "year": 1978, "confidence": "suspected"}
                    if "醉拳" in p else None
                ),
                priority_fn=lambda *a, **kw: {"rank": 1, "pri_order": 100, "label": "P1", "rule_group": "PT115"},
            )
            raw_files = [
                {"id": "m1", "path": "/大包/某蓝光/BDMV/STREAM/00000.m2ts", "name": "00000.m2ts", "size": 5000000000},
                {"id": "z1", "path": "/大包/醉拳.mkv", "name": "醉拳.mkv", "size": 2000000000},
            ]
            out = core_ledger.screen_package_files(store, raw_files, cfg, fake_adapter)
            by_id = {it["object_id"]: it for it in out["items"]}
            self.assertEqual(by_id["m1"]["decision"], "KEEP_IN_PACKAGE")
            self.assertIn("蓝光原盘已排除", by_id["m1"]["reason"])
            self.assertEqual(by_id["z1"]["decision"], "KEEP_IN_PACKAGE")
            self.assertEqual(by_id["z1"]["confidence"], "suspected")
            self.assertIn("疑似识别", by_id["z1"]["reason"])

    def test_4_and_5_discover_excludes_concerts_and_supports_count_up_to_90(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            raw = [
                {"tmdb_id": "1", "title": "肖申克的救赎", "year": 1994, "vote_average": 9.7, "genre_ids": [18], "type": "movie"},
                {"tmdb_id": "2", "title": "泰勒·斯威夫特：时代巡回演唱会", "year": 2023, "vote_average": 9.3, "genre_ids": [10402], "type": "movie"},
                {"tmdb_id": "3", "title": "地球脉动 纪录片", "year": 2023, "vote_average": 9.8, "genre_ids": [99], "type": "movie"},
                {"tmdb_id": "4", "title": "某热门真人秀综艺", "year": 2024, "vote_average": 9.1, "genre_ids": [10764], "type": "movie"},
            ]
            res = pt_scheduler.discover_media(
                store,
                provider="douban",
                media_type="movie",
                sort="score",
                count=90,
                discover_fetcher=lambda **kw: raw,
                subscribe_checker=lambda m, i: False,
            )
            self.assertEqual(res["count"], 90)
            self.assertEqual(res["excluded_count"], 3)
            self.assertEqual([it["title"] for it in res["items"]], ["肖申克的救赎"])

            # 显式选择 genre="纪录片" 时不再自我排除纪录片
            res_doc = pt_scheduler.discover_media(
                store,
                provider="douban",
                media_type="movie",
                genre="纪录片",
                discover_fetcher=lambda **kw: raw,
                subscribe_checker=lambda m, i: False,
            )
            self.assertIn("地球脉动 纪录片", [it["title"] for it in res_doc["items"]])

    def test_6_library_missing_poster_backfill_persists_to_ledger(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                        pickcode, sha1, size, cloud_path, rule_group, priority_rank, priority_label,
                        pri_order, strm_path, strm_status, poster_url, updated_at
                    ) VALUES ('movie:777', 'movie', '777', '无海报测试片', 2024, 'o7', 'p7',
                              'pc7', '', 1024, '/影视资源/电影/无海报测试片.mkv', 'PT115', 1, '4K', 1, '', 'present', '', ?)
                    """,
                    (now,),
                )
            core_ledger._POSTER_FALLBACK_CACHE.clear()
            page_items = [{"media_type": "movie", "tmdb_id": "777", "title": "无海报测试片", "year": 2024, "poster_url": ""}]
            filled = core_ledger._backfill_page_posters(
                store,
                page_items,
                poster_fetcher=lambda m, tid, title, y: "https://image.tmdb.org/t/p/w500/healed777.jpg",
            )
            self.assertEqual(filled, 1)
            self.assertEqual(page_items[0]["poster_url"], "https://image.tmdb.org/t/p/w500/healed777.jpg")
            with store.read() as db:
                saved = db.execute("SELECT poster_url FROM core_library_ledger WHERE work_key='movie:777'").fetchone()[0]
            self.assertEqual(saved, "https://image.tmdb.org/t/p/w500/healed777.jpg")

    def test_2_3_5_frontend_contracts(self) -> None:
        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("showExecFailBanner", scr_vue)
        self.assertIn("dismissExecFailBanner", scr_vue)
        self.assertIn("@click:close=\"dismissExecFailBanner\"", scr_vue)

        sched_vue = (SRC / "PtScheduleTab.vue").read_text(encoding="utf-8")
        self.assertIn("/api/v1/system/img/0?imgurl=", sched_vue)
        self.assertIn("EXCLUDE_GENRE_OPTIONS", sched_vue)
        self.assertIn("DISCOVER_COUNT_OPTIONS", sched_vue)
        self.assertIn("discoverSelectedMap", sched_vue)
        self.assertIn("支持跨页", sched_vue)

        lib_vue = (SRC / "CoreLibraryTab.vue").read_text(encoding="utf-8")
        self.assertIn("/api/v1/system/img/0?imgurl=", lib_vue)


if __name__ == "__main__":
    unittest.main()
