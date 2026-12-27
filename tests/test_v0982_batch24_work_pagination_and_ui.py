"""v0.9.82 第二十四批回归测试：探测失败横幅可关闭、筛选按作品/分组分页、通用配置一屏紧凑布局。"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time

from support import load_plugin


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3/pt115orchestrator/src"
plugin, _ = load_plugin()
core_jobs = plugin.core_jobs


def _make_tv_ep(show_idx: int, ep_idx: int, *, decision: str = "ADD") -> dict:
    tmdb = 20000 + show_idx
    return {
        "object_id": f"tv-{show_idx}-e{ep_idx}",
        "source_path": f"/电视剧大包/剧集{show_idx}/S01E{ep_idx:02d}.mkv",
        "work_key": f"tv:{tmdb}:S01E{ep_idx:02d}",
        "media_type": "tv",
        "tmdb_id": str(tmdb),
        "title": f"测试剧集 {show_idx}",
        "season": 1,
        "episode": ep_idx,
        "decision": decision,
        "executed": False,
        "manual_eligible": True,
        "probe_verified": True,
        "reason": "命中 P3",
    }


def _make_movie(movie_idx: int, *, decision: str = "ADD") -> dict:
    tmdb = 90000 + movie_idx
    return {
        "object_id": f"mv-{movie_idx}",
        "source_path": f"/电影大包/电影{movie_idx}.mkv",
        "work_key": f"movie:{tmdb}",
        "media_type": "movie",
        "tmdb_id": str(tmdb),
        "title": f"测试电影 {movie_idx}",
        "decision": decision,
        "executed": False,
        "manual_eligible": True,
        "probe_verified": True,
        "reason": "命中 P3",
    }


class Batch24WorkPaginationAndUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)

    def test_1_work_based_pagination_groups_tv_and_keeps_select_all_equivalent(self) -> None:
        """按作品分页时，120 部 10 集剧集 + 5 部电影（共 1205 项）每页 50 部仅 3 页，剧集不被跨页拆分。"""
        items: list[dict] = []
        for s in range(120):
            for e in range(1, 11):
                items.append(_make_tv_ep(s, e))
        for m in range(5):
            items.append(_make_movie(m))

        job = core_jobs.create_job(self.store, "package_screen", now=self.now)
        core_jobs.finish_job(
            self.store,
            job["job_id"],
            status="done",
            phase="done",
            progress={"processed_files": len(items), "total_files": len(items)},
            result={
                "summary": {"total": len(items), "add": len(items), "upgrade": 0, "executed": 0, "keep_in_package": 0},
                "items": items,
            },
            now=self.now + 500,
        )

        t0 = monotonic()
        p1 = core_jobs.query_screen_items_page(
            self.store, job["job_id"], view="PENDING", page=1, page_size=50, group_by_work=True,
        )
        elapsed = monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(p1["total"], 1205)
        self.assertEqual(p1["total_groups"], 125)
        self.assertEqual(p1["page_groups"], 50)
        self.assertEqual(p1["total_pages"], 3)
        # 第 1 页 50 部剧 × 10 集 = 500 项，无任何一部剧被跨页切断
        self.assertEqual(len(p1["items"]), 500)
        p1_shows = {it["tmdb_id"] for it in p1["items"]}
        self.assertEqual(len(p1_shows), 50)

        p3 = core_jobs.query_screen_items_page(
            self.store, job["job_id"], view="PENDING", page=3, page_size=50, group_by_work=True,
        )
        # 第 3 页剩余 20 部剧（200 集）+ 5 部电影 = 25 部，205 项
        self.assertEqual(p3["page_groups"], 25)
        self.assertEqual(len(p3["items"]), 205)
        p3_shows = {it["tmdb_id"] for it in p3["items"]}
        self.assertTrue(p1_shows.isdisjoint(p3_shows))

        # 全选执行语义不变
        all_selected = core_jobs.select_screen_items_by_filter(self.store, job["job_id"], view="PENDING")
        self.assertEqual(len(all_selected), 1205)

    def test_2_ui_dismissible_probe_fail_banner_work_pager_and_one_screen_config(self) -> None:
        """验证探测失败横幅可关闭、分页文案按部数展示、通用配置一屏紧凑布局保留全部配置项。"""
        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("PROBE_FAIL_DISMISS_KEY", scr_vue)
        self.assertIn("showProbeFailBanner", scr_vue)
        self.assertIn("dismissProbeFailBanner", scr_vue)
        self.assertIn('aria-label="关闭探测失败提示"', scr_vue)
        self.assertIn("group_by_work", scr_vue)
        self.assertIn("共 {{ pagedDisplay.total }} 部", scr_vue)
        self.assertIn("{{ sz }} 部", scr_vue)

        cfg_vue = (SRC / "CoreConfigTab.vue").read_text(encoding="utf-8")
        self.assertIn("pt115-swimlanes", cfg_vue)
        self.assertIn("pt115-node-head", cfg_vue)
        self.assertIn("--v-input-control-height: 30px", cfg_vue)
        # 确保所有原有配置字段与按钮均完整保留
        for required in (
            "form.u115_storage",
            "form.u115_package_roots_text",
            "form.priority_rule_group",
            "form.u115_staging_root",
            "form.u115_library_roots_text",
            "form.local_strm_root",
            "form.strm_helper_origin",
            "form.strm_url_format",
            "form.real_115_write_enabled",
            "saveConfig",
        ):
            self.assertIn(required, cfg_vue)


if __name__ == "__main__":
    unittest.main()
