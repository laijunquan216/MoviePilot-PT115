"""v0.9.53 第六批需求回归测试：
1. 探索选片（豆瓣/TMDB 筛选、评分下限过滤、115 在库/队列/订阅标注与批量入队去重）；
2. 榜单定时增量导入（周期开关、周期内不重复、超期新上榜自动增量入队）；
3. 榜单导入按钮状态（all_covered 判定与新上榜增量同步）；
4. 执行明细状态与决策标签中文化（前端映射、后端枚举不变）。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_ledger = _PLUGIN.core_ledger
pt_pipeline = _PLUGIN.pt_pipeline
pt_scheduler = _PLUGIN.pt_scheduler

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0953Batch6RegressionTests(unittest.TestCase):
    def _new_store(self, root: Path) -> Store:
        store = Store(root / "pt115.sqlite3")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_discover_media_filters_marks_library_and_enqueues_with_dedup(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            now = 1_760_000_000_000
            # 在 115 账本预置电影 278（肖申克的救赎）
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, object_id, provider_id,
                        pickcode, sha1, size, cloud_path, rule_group, priority_rank, priority_label,
                        pri_order, strm_path, strm_status, updated_at
                    ) VALUES ('movie:278', 'movie', '278', '肖申克的救赎', 1994, 'o1', 'p1',
                              'pc1', '', 1024, '/影视资源/电影/肖申克的救赎.mkv', 'PT115', 1, '4K', 1, '', 'present', ?)
                    """,
                    (now,),
                )

            captured_args: dict = {}

            def fake_fetcher(**kwargs):
                captured_args.update(kwargs)
                return [
                    {"tmdb_id": "278", "title": "肖申克的救赎", "year": 1994, "vote_average": 9.7, "poster_path": "/p1.jpg", "type": "movie"},
                    {"tmdb_id": "129", "title": "千与千寻", "year": 2001, "vote_average": 9.4, "poster_path": "/p2.jpg", "type": "movie"},
                    {"tmdb_id": "999", "title": "低分测试片", "year": 2024, "vote_average": 5.5, "poster_path": "/p3.jpg", "type": "movie"},
                    {"tmdb_id": "550", "title": "搏击俱乐部", "year": 1999, "vote_average": 8.8, "poster_path": "/p4.jpg", "type": "movie"},
                ]

            # 假定 550 已在 MP 订阅中
            def fake_sub_checker(mtype: str, ident: str) -> bool:
                return ident == "550"

            res = pt_scheduler.discover_media(
                store,
                provider="tmdb",
                media_type="movie",
                sort="score",
                min_rating=8.0,
                genre="剧情",
                region="美国",
                year="1999",
                page=1,
                count=30,
                discover_fetcher=fake_fetcher,
                subscribe_checker=fake_sub_checker,
            )
            self.assertEqual(captured_args["provider"], "tmdb")
            self.assertEqual(captured_args["genre"], "剧情")
            # 低分测试片(5.5 < 8.0) 应被过滤
            titles = [it["title"] for it in res["items"]]
            self.assertEqual(titles, ["肖申克的救赎", "千与千寻", "搏击俱乐部"])
            by_id = {it["tmdb_id"]: it for it in res["items"]}
            self.assertTrue(by_id["278"]["in_library"])
            self.assertFalse(by_id["129"]["in_library"])
            self.assertTrue(by_id["550"]["subscribed"])
            self.assertTrue(by_id["129"]["poster_url"].startswith("https://image.tmdb.org/"))

            # 批量入队 3 部：1 部新增(129)，1 部 115 已有跳过(278)，1 部已订阅跳过(550)
            imp = pt_scheduler.import_batch_items(
                store,
                source="discover_tmdb",
                items=res["items"],
                subscribe_checker=fake_sub_checker,
                now=now,
            )
            self.assertEqual(imp["imported"], 1)
            self.assertEqual(imp["skipped_in_library"], 1)
            self.assertEqual(imp["skipped_subscribed"], 1)

    def test_2_and_3_chart_auto_import_and_all_covered_status(self) -> None:
        with TemporaryDirectory() as tmp:
            store = self._new_store(Path(tmp))
            t0 = 1_760_000_000_000
            pt_pipeline.save_pt_config(
                store,
                {
                    "chart_auto_import_enabled": True,
                    "chart_auto_import_sources": ["douban_top250"],
                    "chart_auto_import_interval_hours": 24,
                },
            )

            chart_data = [
                {"source": "douban_top250", "media_type": "movie", "tmdb_id": "101", "title": "榜单片A", "year": 2020, "rating": 9.1},
                {"source": "douban_top250", "media_type": "movie", "tmdb_id": "102", "title": "榜单片B", "year": 2021, "rating": 8.9},
            ]

            def fake_chart_fetcher(src: str, page: int, count: int):
                return list(chart_data)

            # 1) 首次到期执行：导入 2 部
            r1 = pt_scheduler.run_chart_auto_import_if_due(
                store, now=t0, douban_fetcher=fake_chart_fetcher, subscribe_checker=lambda m, i: False,
            )
            self.assertEqual(r1["status"], "ran")
            self.assertEqual(r1["total_imported"], 2)

            # 2) 周期内（+2 小时 < 24 小时）不重复拉取
            r2 = pt_scheduler.run_chart_auto_import_if_due(
                store, now=t0 + 2 * 3600 * 1000, douban_fetcher=fake_chart_fetcher, subscribe_checker=lambda m, i: False,
            )
            self.assertEqual(r2["status"], "not_due")

            # 3) 再次手动点击导入同一榜单：0 新增 -> all_covered=True，前端按钮显示已导入状态
            imp_again = pt_scheduler.import_batch_items(
                store, source="douban_top250", douban_fetcher=fake_chart_fetcher,
                subscribe_checker=lambda m, i: False, now=t0 + 3 * 3600 * 1000,
            )
            self.assertEqual(imp_again["imported"], 0)
            self.assertTrue(imp_again["all_covered"])
            q = pt_scheduler.list_batch_queue(store)
            self.assertTrue(q["chart_status"]["charts"]["douban_top250"]["all_covered"])

            # 4) 超过 24 小时且榜单新增 1 部新上榜影片 -> 自动增量导入 1 部，旧片不重复
            chart_data.append(
                {"source": "douban_top250", "media_type": "movie", "tmdb_id": "103", "title": "新上榜C", "year": 2025, "rating": 9.3}
            )
            r3 = pt_scheduler.run_chart_auto_import_if_due(
                store, now=t0 + 28 * 3600 * 1000, douban_fetcher=fake_chart_fetcher, subscribe_checker=lambda m, i: False,
            )
            self.assertEqual(r3["status"], "ran")
            self.assertEqual(r3["total_imported"], 1)
            q2 = pt_scheduler.list_batch_queue(store)
            self.assertFalse(q2["chart_status"]["charts"]["douban_top250"]["all_covered"])

    def test_4_frontend_cn_labels_and_discover_wall_contracts(self) -> None:
        exec_vue = (SRC / "CoreExecutionsTab.vue").read_text(encoding="utf-8")
        self.assertIn("function decisionMeta(", exec_vue)
        self.assertIn("function stepStatusMeta(", exec_vue)
        for cn in ("新增入库", "洗版替换", "已回滚", "已完成", "待移动"):
            self.assertIn(cn, exec_vue)
        self.assertNotIn("{{ step.decision }}", exec_vue)
        self.assertNotIn("{{ step.status }}", exec_vue)

        sched_vue = (SRC / "PtScheduleTab.vue").read_text(encoding="utf-8")
        for must_have in (
            "/pt/schedule/discover",
            "pt115-poster-wall",
            "一键加入追片队列",
            "全选本页可入队",
            "开启榜单定时增量导入",
            "chart_auto_import_interval_hours",
            "已导入（检查增量）",
        ):
            self.assertIn(must_have, sched_vue)


if __name__ == "__main__":
    unittest.main()
