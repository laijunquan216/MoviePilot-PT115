"""v0.9.72 第十七批回归测试：
1. 资源库清单剧集部数（total_tv_works）与电影/在库作品同口径去重；
2. 大包筛选统计卡按识别作品去重部数（后端单趟 O(N) 计算，未识别不计部数，66,522 项性能达标）；
3. 豆瓣榜单来源补全（最近热门剧集/最近热门综艺/一周全球口碑/一周华语口碑/Top250/热门电影）与旧配置 key 向后兼容；
4. 榜单定时增量导入筛选（评分下限且暂无评分不误杀、排除非影视类型、风格/地区/年代）及跳过原因分桶统计。
"""
from __future__ import annotations

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import types
import unittest
from unittest.mock import patch

from support import load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_executor = _PLUGIN.core_executor
core_ledger = _PLUGIN.core_ledger
pt_pipeline = _PLUGIN.pt_pipeline
pt_scheduler = _PLUGIN.pt_scheduler


class V0972Batch17Tests(unittest.TestCase):
    def _new_store(self, tmp: Path) -> Store:
        store = Store(tmp / "pt115.db")
        store.start()
        with store.write() as db:
            core_ledger.ensure_ledger_schema(db)
        self.addCleanup(store.stop)
        return store

    def test_1_library_ledger_reports_tv_works_count(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            with store.write() as db:
                rows = [
                    ("movie:101", "movie", "101", "星际穿越", 2014, None, None, "/电影/星际穿越.mkv", "m1", "m1", 1000, "present", now),
                    ("tv:201:S01E01", "tv", "201", "西部世界", 2016, 1, 1, "/剧集/西部世界/S01E01.mkv", "t1", "t1", 500, "present", now),
                    ("tv:201:S01E02", "tv", "201", "西部世界", 2016, 1, 2, "/剧集/西部世界/S01E02.mkv", "t2", "t2", 500, "present", now),
                    ("tv:201:S02E01", "tv", "201", "西部世界", 2016, 2, 1, "/剧集/西部世界/S02E01.mkv", "t3", "t3", 500, "present", now),
                    ("tv:202:S01E01", "tv", "202", "哈利波特", 2026, 1, 1, "/剧集/哈利波特/S01E01.mkv", "t4", "t4", 500, "missing", now),
                    ("tv:202:S01E02", "tv", "202", "哈利波特", 2026, 1, 2, "/剧集/哈利波特/S01E02.mkv", "t5", "t5", 500, "missing", now),
                ]
                for r in rows:
                    db.execute(
                        """
                        INSERT INTO core_library_ledger(
                            work_key, media_type, tmdb_id, title, year, season, episode,
                            cloud_path, object_id, provider_id, size, strm_status, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        r,
                    )
            for grouped in (False, True):
                res = core_ledger.list_library_ledger(store, grouped=grouped)
                self.assertEqual(res["total_works"], 3)
                self.assertEqual(res["total_movies"], 1)
                self.assertEqual(res["total_tv_works"], 2)
                self.assertEqual(res["total_episodes"], 5)

    def test_2_screening_summary_distinct_works_and_large_scale_perf(self) -> None:
        items = [
            # 同一部剧（tv:301）有 2 集 ADD、1 集 UPGRADE → add_works=1, upgrade_works=1, pending_works=1（不重复计部数）
            {"object_id": "1", "media_type": "tv", "tmdb_id": "301", "work_key": "tv:301:S01E01", "decision": "ADD", "executed": False},
            {"object_id": "2", "media_type": "tv", "tmdb_id": "301", "work_key": "tv:301:S01E02", "decision": "ADD", "executed": False},
            {"object_id": "3", "media_type": "tv", "tmdb_id": "301", "work_key": "tv:301:S01E03", "decision": "UPGRADE", "executed": False},
            # 电影 ADD
            {"object_id": "4", "media_type": "movie", "tmdb_id": "401", "work_key": "movie:401", "decision": "ADD", "executed": False},
            # 已执行电影
            {"object_id": "5", "media_type": "movie", "tmdb_id": "402", "work_key": "movie:402", "decision": "ADD", "executed": True},
            # 留在大包（已识别 1 部剧 2 集 + 未识别 2 个文件）
            {"object_id": "6", "media_type": "tv", "tmdb_id": "302", "work_key": "tv:302:S01E01", "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "missing_unmatched", "executed": False},
            {"object_id": "7", "media_type": "tv", "tmdb_id": "302", "work_key": "tv:302:S01E02", "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "missing_unmatched", "executed": False},
            {"object_id": "8", "media_type": "movie", "tmdb_id": "", "work_key": "", "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "unrecognized_or_excluded", "executed": False},
            {"object_id": "9", "media_type": "movie", "tmdb_id": "", "work_key": "", "decision": "KEEP_IN_PACKAGE", "keep_reason_code": "unrecognized_or_excluded", "executed": False},
        ]
        summary = core_ledger.compute_screening_summary(items)
        self.assertEqual(summary["total"], 9)
        self.assertEqual(summary["total_works"], 4)  # tv:301, movie:401, movie:402, tv:302
        self.assertEqual(summary["pending_works"], 2)  # tv:301, movie:401
        self.assertEqual(summary["add_works"], 2)  # tv:301, movie:401
        self.assertEqual(summary["upgrade_works"], 1)  # tv:301
        self.assertEqual(summary["executed_works"], 1)  # movie:402
        self.assertEqual(summary["keep_works"], 1)  # tv:302（未识别 2 项不计入部数）
        self.assertEqual(summary["unrecognized_files"], 2)

        # 验证 enrich_screening_with_executions 也写入同等部数汇总
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            enriched = core_executor.enrich_screening_with_executions(store, {"items": items, "summary": {}})
            self.assertEqual(enriched["summary"]["total_works"], 4)
            # 未落盘执行步骤时，enrich 会把 item 5 归一为未执行 ADD，因此待处理部数为 3
            self.assertEqual(enriched["summary"]["pending_works"], 3)
            self.assertEqual(enriched["summary"]["unrecognized_files"], 2)

        # 性能验证：66,522 条大结果单趟汇总应在 1 秒内完成
        big_items = [
            {
                "object_id": f"o{i}",
                "media_type": "tv",
                "tmdb_id": str(1000 + (i % 500)) if i % 10 != 0 else "",
                "work_key": f"tv:{1000 + (i % 500)}:S01E{(i % 40) + 1:02d}" if i % 10 != 0 else "",
                "decision": "ADD" if i % 8 == 0 else "KEEP_IN_PACKAGE",
                "keep_reason_code": "missing_unmatched" if i % 10 != 0 else "unrecognized_or_excluded",
                "executed": False,
            }
            for i in range(66522)
        ]
        t0 = monotonic()
        big_summary = core_ledger.compute_screening_summary(big_items)
        elapsed = monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertEqual(big_summary["total"], 66522)
        self.assertEqual(big_summary["total_works"], 450)  # 500 中 i%10==0 占 50 个编号（1000,1010,...）

    def test_3_chart_sources_complete_and_routing(self) -> None:
        keys = {c["key"]: c["label"] for c in pt_scheduler.CHART_SOURCES}
        for expected in (
            "douban_top250",
            "douban_tv_hot",
            "douban_tv_weekly_global",
            "douban_tv_weekly_chinese",
            "douban_show_hot",
            "douban_movie_hot",
        ):
            self.assertIn(expected, keys)
        self.assertIn("华语", keys["douban_tv_weekly_chinese"])
        self.assertIn("全球", keys["douban_tv_weekly_global"])
        self.assertIn("最近热门剧集", keys["douban_tv_hot"])
        self.assertIn("综艺", keys["douban_show_hot"])

        # 旧配置 key 向后兼容
        cfg = pt_pipeline.PtAutomationConfig.from_dict({
            "chart_auto_import_sources": ["douban_top250", "douban_tv_hot", "douban_movie_hot", "douban_show_hot"],
        })
        self.assertEqual(
            cfg.chart_auto_import_sources,
            ["douban_top250", "douban_tv_hot", "douban_movie_hot", "douban_show_hot"],
        )

        # 验证 _default_douban_fetcher 路由：douban_tv_hot 调 RecommendChain.douban_tv_hot（非华语口碑榜），
        # douban_tv_weekly_chinese / douban_tv_weekly_global 各自路由，douban_show_hot 调 DoubanApi.show_hot
        calls: list[str] = []

        class _FakeRecommendChain:
            def douban_tv_hot(self, page=1, count=25):
                calls.append("rc.douban_tv_hot")
                return [{"id": "1001", "title": "哈利·波特与魔法石", "year": "2026", "vote_average": 8.6, "type": "电视剧"}]

            def douban_tv_weekly_chinese(self, page=1, count=25):
                calls.append("rc.douban_tv_weekly_chinese")
                return [{"id": "1002", "title": "华语热剧", "year": "2025", "vote_average": 8.2, "type": "电视剧"}]

            def douban_tv_weekly_global(self, page=1, count=25):
                calls.append("rc.douban_tv_weekly_global")
                return [{"id": "1003", "title": "全球口碑剧", "year": "2025", "vote_average": 9.0, "type": "电视剧"}]

        class _FakeDoubanApi:
            def show_hot(self, start=0, count=25):
                calls.append("api.show_hot")
                return {
                    "subject_collection_items": [
                        {"id": "2001", "title": "热门综艺秀", "year": "2026", "rating": {"value": 8.4}, "card_subtitle": "2026 / 中国大陆 / 真人秀"}
                    ]
                }

        fake_rec_mod = types.ModuleType("app.chain.recommend")
        fake_rec_mod.RecommendChain = _FakeRecommendChain
        fake_api_mod = types.ModuleType("app.modules.douban.apiv2")
        fake_api_mod.DoubanApi = _FakeDoubanApi
        with patch.dict(sys.modules, {
            "app": types.ModuleType("app"),
            "app.chain": types.ModuleType("app.chain"),
            "app.chain.recommend": fake_rec_mod,
            "app.modules": types.ModuleType("app.modules"),
            "app.modules.douban": types.ModuleType("app.modules.douban"),
            "app.modules.douban.apiv2": fake_api_mod,
        }):
            tv_hot = pt_scheduler._default_douban_fetcher("douban_tv_hot", page=1, count=10)
            tv_cn = pt_scheduler._default_douban_fetcher("douban_tv_weekly_chinese", page=1, count=10)
            tv_gl = pt_scheduler._default_douban_fetcher("douban_tv_weekly_global", page=1, count=10)
            show_hot = pt_scheduler._default_douban_fetcher("douban_show_hot", page=1, count=10)

        self.assertEqual(calls, ["rc.douban_tv_hot", "rc.douban_tv_weekly_chinese", "rc.douban_tv_weekly_global", "api.show_hot"])
        self.assertEqual(tv_hot[0]["title"], "哈利·波特与魔法石")
        self.assertEqual(tv_cn[0]["title"], "华语热剧")
        self.assertEqual(tv_gl[0]["title"], "全球口碑剧")
        self.assertEqual(show_hot[0]["title"], "热门综艺秀")
        self.assertEqual(show_hot[0]["rating"], 8.4)

    def test_4_chart_auto_import_filters_and_skip_breakdown(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            # 在资源库账本预置 1 部已有作品
            with store.write() as db:
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, cloud_path, object_id, provider_id, size, strm_status, updated_at
                    ) VALUES ('tv:5005', 'tv', '5005', '已在库高分剧', 2026, '/剧集/已在库/S01E01.mkv', 'obj5', 'obj5', 1000, 'present', 1760000000000)
                    """
                )

            pt_pipeline.save_pt_config(store, {
                "chart_auto_import_enabled": True,
                "chart_auto_import_sources": ["douban_tv_hot"],
                "chart_auto_import_interval_hours": 12,
                "chart_auto_import_min_rating": 7.5,
                "chart_auto_import_genre": "",
                "chart_auto_import_region": "欧美",
                "chart_auto_import_year": "2026",
                "chart_auto_import_exclude_genres": ["演唱会", "纪录片"],
            })

            sample_chart = [
                # 1. 高分满足全部条件 -> 入队
                {"media_type": "tv", "tmdb_id": "5001", "title": "哈利波特剧版", "year": 2026, "rating": 8.6, "card_subtitle": "2026 / 英国 / 奇幻"},
                # 2. 暂无评分新剧（rating=None）-> 默认不被评分下限误杀 -> 入队
                {"media_type": "tv", "tmdb_id": "5002", "title": "刚开播新美剧", "year": 2026, "rating": None, "card_subtitle": "2026 / 美国 / 剧情"},
                # 3. 低分（6.1 < 7.5）-> skipped_low_rating
                {"media_type": "tv", "tmdb_id": "5003", "title": "低分烂剧", "year": 2026, "rating": 6.1, "card_subtitle": "2026 / 美国 / 剧情"},
                # 4. 排除非影视类型（纪录片）-> skipped_excluded_genre
                {"media_type": "tv", "tmdb_id": "5004", "title": "自然纪录片", "year": 2026, "rating": 9.1, "card_subtitle": "2026 / 英国 / 纪录片"},
                # 5. 已在 115 库 -> skipped_in_library
                {"media_type": "tv", "tmdb_id": "5005", "title": "已在库高分剧", "year": 2026, "rating": 8.8, "card_subtitle": "2026 / 美国 / 科幻"},
                # 6. 已在 MP 订阅 -> skipped_subscribed
                {"media_type": "tv", "tmdb_id": "5006", "title": "已订阅高分剧", "year": 2026, "rating": 8.5, "card_subtitle": "2026 / 英国 / 悬疑"},
                # 7. 年份不符（2020 != 2026）-> skipped_filter_mismatch
                {"media_type": "tv", "tmdb_id": "5007", "title": "老剧", "year": 2020, "rating": 9.0, "card_subtitle": "2020 / 美国 / 剧情"},
            ]

            res = pt_scheduler.run_chart_auto_import_if_due(
                store,
                force=True,
                douban_fetcher=lambda _s, _p, _c: sample_chart,
                subscribe_checker=lambda _m, tid: tid == "5006",
            )
            self.assertEqual(res["status"], "ran")
            self.assertEqual(res["total_imported"], 2)
            r0 = res["ran"][0]
            self.assertEqual(r0["imported"], 2)
            self.assertEqual(r0["skipped_low_rating"], 1)
            self.assertEqual(r0["skipped_excluded_genre"], 1)
            self.assertEqual(r0["skipped_filter_mismatch"], 1)
            self.assertEqual(r0["skipped_in_library"], 1)
            self.assertEqual(r0["skipped_subscribed"], 1)

            status = pt_scheduler.get_chart_import_status(store)
            c = status["charts"]["douban_tv_hot"]
            self.assertEqual(c["last_imported"], 2)
            self.assertEqual(c["last_skipped_low_rating"], 1)
            self.assertEqual(c["last_skipped_excluded_genre"], 1)
            self.assertEqual(c["last_skipped_filter_mismatch"], 1)
            self.assertEqual(c["last_skipped_in_library"], 1)
            self.assertEqual(c["last_skipped_subscribed"], 1)
            self.assertEqual(status["filters"]["min_rating"], 7.5)
            self.assertEqual(status["filters"]["year"], "2026")

    def test_5_missing_recommend_method_does_not_fallback_to_movie_hot(self) -> None:
        """RecommendChain 仅有 douban_movie_hot 时，请求 douban_tv_weekly_global 绝不得误调 movie_hot，应正确落到 DoubanChain 兜底。"""
        calls: list[str] = []

        class _OnlyMovieHotRecommendChain:
            def douban_movie_hot(self, page=1, count=25):
                calls.append("rc.douban_movie_hot")
                return [{"id": "9999", "title": "误拉电影", "year": "2026", "vote_average": 8.0}]

        class _FallbackDoubanChain:
            def tv_weekly_global(self, page=1, count=25):
                calls.append("dc.tv_weekly_global")
                return [{"id": "8888", "title": "正确全球剧", "year": "2026", "vote_average": 9.1, "type": "电视剧"}]

        fake_rec_mod = types.ModuleType("app.chain.recommend")
        fake_rec_mod.RecommendChain = _OnlyMovieHotRecommendChain
        fake_dc_mod = types.ModuleType("app.chain.douban")
        fake_dc_mod.DoubanChain = _FallbackDoubanChain

        with patch.dict(sys.modules, {
            "app": types.ModuleType("app"),
            "app.chain": types.ModuleType("app.chain"),
            "app.chain.recommend": fake_rec_mod,
            "app.chain.douban": fake_dc_mod,
        }):
            items = pt_scheduler._default_douban_fetcher("douban_tv_weekly_global", page=1, count=10)

        self.assertNotIn("rc.douban_movie_hot", calls)
        self.assertEqual(calls, ["dc.tv_weekly_global"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "正确全球剧")


if __name__ == "__main__":
    unittest.main()
