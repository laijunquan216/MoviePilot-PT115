"""v0.9.80 第二十二批回归与性能测试：66,522 条分页/瘦身/全选等价性/分类标记严谨化。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time

from support import load_plugin


plugin, _ = load_plugin()
core_executor = plugin.core_executor
core_jobs = plugin.core_jobs
core_probe = plugin.core_probe


def _make_item(idx: int, *, decision: str = "ADD", executed: bool = False, keep_code: str = "", probed: bool = False) -> dict:
    item = {
        "object_id": f"obj-{idx}",
        "source_path": f"/电视剧大包/剧集{idx // 40}/S01E{(idx % 40) + 1:02d}.mkv",
        "work_key": f"tv:{1000 + (idx // 40)}:S01E{(idx % 40) + 1:02d}",
        "media_type": "tv",
        "tmdb_id": str(1000 + (idx // 40)),
        "title": f"测试剧集 {idx // 40}",
        "decision": decision,
        "executed": executed,
        "manual_eligible": decision != "KEEP_IN_PACKAGE" or keep_code == "missing_unmatched",
        "probe_verified": True,
        "reason": "命中 P3" if decision == "ADD" else ("库内缺失但未命中优先级规则" if keep_code == "missing_unmatched" else "不优于现库"),
    }
    if keep_code:
        item["keep_reason_code"] = keep_code
    if probed:
        item["probe_info"] = {"width": 3840, "height": 2160, "codec": "hevc", "has_chinese_sub": False}
    return item


class Batch22ScreenPaginationAndCompactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)

    def test_1_66522_items_pagination_payload_under_200kb_and_fast(self) -> None:
        """验收：66,522 项量级合成数据下，jobs/latest 不返回 items，汇总+一页响应体 < 200KB 且耗时极低。"""
        total_n = 66_522
        add_n = 48_826
        unprobed_n = 10_000
        probed_n = total_n - add_n - unprobed_n
        items = (
            [_make_item(i, decision="ADD") for i in range(add_n)]
            + [_make_item(add_n + i, decision="KEEP_IN_PACKAGE", keep_code="missing_unmatched", probed=False) for i in range(unprobed_n)]
            + [_make_item(add_n + unprobed_n + i, decision="KEEP_IN_PACKAGE", keep_code="missing_unmatched", probed=True) for i in range(probed_n)]
        )
        job = core_jobs.create_job(self.store, "package_screen", now=self.now)
        core_jobs.finish_job(
            self.store,
            job["job_id"],
            status="done",
            phase="done",
            progress={"processed_files": total_n, "total_files": total_n},
            result={
                "summary": {"total": total_n, "add": add_n, "upgrade": 0, "executed": 0, "keep_in_package": total_n - add_n},
                "scan": {"scanned_dirs": 800, "video_files": total_n},
                "items": items,
            },
            now=self.now + 1000,
        )

        # 1) jobs/latest(include_items=False) 不包含 items，体积 < 10KB
        t0 = monotonic()
        latest_light = core_jobs.get_latest_done_job(self.store, kind="package_screen", include_items=False)
        self.assertNotIn("items", latest_light["result"])
        self.assertTrue(latest_light["result"]["items_materialized"])
        self.assertEqual(latest_light["result"]["total_items"], total_n)
        latest_bytes = len(json.dumps(latest_light, ensure_ascii=False).encode("utf-8"))
        self.assertLess(latest_bytes, 10 * 1024)

        # 2) 分页查询一页（50条）：总耗时 < 1s，汇总+单页体积 < 200KB
        page_res = core_jobs.query_screen_items_page(self.store, job["job_id"], view="ADD", page=1, page_size=50)
        elapsed = monotonic() - t0
        self.assertEqual(page_res["total"], add_n)
        self.assertEqual(len(page_res["items"]), 50)
        self.assertEqual(page_res["keep_filter_counts"]["KEEP_MISSING_UNPROBED"], unprobed_n)
        self.assertEqual(page_res["keep_filter_counts"]["KEEP_MISSING_PROBED"], probed_n)
        self.assertEqual(page_res["probe_counts"]["unprobed_missing"], unprobed_n)
        self.assertEqual(page_res["probe_counts"]["probed_missing"], probed_n)
        payload_bytes = latest_bytes + len(json.dumps(page_res, ensure_ascii=False).encode("utf-8"))
        self.assertLess(payload_bytes, 200 * 1024)
        self.assertLess(elapsed, 1.0)

    def test_2_compact_history_shrinks_db_and_preserves_latest_probe_cache_and_runs(self) -> None:
        """历史大 result_json 迁移瘦身 + VACUUM 回收空间，且保留探测缓存、执行记录与最新一轮完整结果。"""
        # 写入探测缓存与执行记录，确保瘦身绝不误删
        core_probe.save_cached_probe(self.store, source_path="/pkg/keep.mkv", probe={"width": 3840, "height": 2160, "codec": "hevc"})
        with self.store.write() as db:
            core_executor._ensure_tables(db)
            db.execute(
                "INSERT INTO core_execution_runs(run_id, mode, status, total_steps, done_steps, failed_steps, rolled_back_steps, real_115_writes, created_at, updated_at) VALUES ('run-keep', 'live', 'done', 1, 1, 0, 0, 1, ?, ?)",
                (self.now, self.now),
            )
            for ddl in core_jobs._JOBS_DDL:
                db.execute(ddl)
            # 直接注入 3 轮旧版未落表的大 result_json（模拟老库升级前）
            for r_idx in range(3):
                big_items = [_make_item(i, decision="ADD") for i in range(2500)]
                big_json = json.dumps({
                    "summary": {"total": 2500, "add": 2500, "upgrade": 0, "executed": 0, "keep_in_package": 0},
                    "items": big_items,
                }, ensure_ascii=False)
                db.execute(
                    """
                    INSERT INTO core_jobs(job_id, kind, status, phase, progress_json, result_json, error, created_at, updated_at, finished_at)
                    VALUES (?, 'package_screen', 'done', 'done', '{}', ?, '', ?, ?, ?)
                    """,
                    (f"package_screen-old-{r_idx}", big_json, self.now + r_idx * 1000, self.now + r_idx * 1000, self.now + r_idx * 1000),
                )

        report = core_jobs.compact_core_jobs_history(self.store, run_vacuum=True)
        self.assertTrue(report["migrated_latest"])
        self.assertEqual(report["latest_screen_id"], "package_screen-old-2")
        self.assertEqual(report["latest_screen_items"], 2500)
        self.assertEqual(report["trimmed_screen_jobs"], 2)
        self.assertLess(report["after_bytes"], report["before_bytes"])

        # 最新一轮计数与明细完整
        page = core_jobs.query_screen_items_page(self.store, view="ADD", page=1, page_size=50)
        self.assertEqual(page["total"], 2500)
        self.assertEqual(len(page["items"]), 50)
        # 探测缓存与执行记录毫发无损
        self.assertIsNotNone(core_probe.get_cached_probe(self.store, source_path="/pkg/keep.mkv"))
        runs = core_executor.list_execution_runs(self.store)
        self.assertTrue(any(r["run_id"] == "run-keep" for r in runs))

    def test_3_select_all_filter_matches_explicit_object_ids_and_probe_subfilters(self) -> None:
        """全选按服务端条件筛选与显式 object_ids 100% 等价；未探测与已探测·未命中严格区分。"""
        items = [
            _make_item(1, decision="ADD"),
            _make_item(2, decision="UPGRADE"),
            _make_item(3, decision="ADD", executed=True),
            _make_item(4, decision="KEEP_IN_PACKAGE", keep_code="missing_unmatched", probed=False),
            _make_item(5, decision="KEEP_IN_PACKAGE", keep_code="missing_unmatched", probed=True),
            _make_item(6, decision="KEEP_IN_PACKAGE", keep_code="unrecognized_or_excluded", probed=False),
        ]
        job = core_jobs.create_job(self.store, "package_screen", now=self.now)
        core_jobs.finish_job(
            self.store, job["job_id"], status="done", phase="done",
            progress={"processed_files": 6, "total_files": 6},
            result={"summary": {"total": 6, "add": 1, "upgrade": 1, "executed": 1, "keep_in_package": 3}, "items": items},
            now=self.now + 100,
        )

        # 全选 PENDING 排除 obj-2 -> 仅 obj-1
        selected = core_jobs.select_screen_items_by_filter(
            self.store, job["job_id"], view="PENDING", excluded_object_ids={"obj-2"},
        )
        self.assertEqual([x["object_id"] for x in selected], ["obj-1"])

        # 未探测 vs 已探测·未命中子视图
        p_unprobed = core_jobs.query_screen_items_page(self.store, job["job_id"], view="KEEP_MISSING_UNPROBED")
        p_probed = core_jobs.query_screen_items_page(self.store, job["job_id"], view="KEEP_MISSING_PROBED")
        self.assertEqual([x["object_id"] for x in p_unprobed["items"]], ["obj-4"])
        self.assertEqual([x["object_id"] for x in p_probed["items"]], ["obj-5"])
        self.assertEqual(p_unprobed["probe_counts"]["unprobed_missing"], 1)
        self.assertEqual(p_unprobed["probe_counts"]["probed_missing"], 1)


if __name__ == "__main__":
    unittest.main()
