"""v0.9.81 第二十三批回归测试：探测失败持久化与去死循环、去掉全部视图默认待处理、标签规整。"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace

from support import load_plugin


plugin, _ = load_plugin()
core_config = plugin.core_config
core_jobs = plugin.core_jobs
core_probe = plugin.core_probe


class Batch23ProbeFailAndScreeningUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)

    def test_1_dyna_51_eps_probe_failure_persists_reason_and_breaks_infinite_loop(self) -> None:
        """戴拿奥特曼 51 集探测失败后，持久化 probe_failed+原因并与真未探测区分，二次补跑不再死循环。"""
        items = [
            {
                "object_id": f"dyna-{ep:02d}",
                "source_path": f"/电视剧大包/日韩剧/196x-199x/戴拿奥特曼 (1997)/Season 1/戴拿奥特曼 - S01E{ep:02d} .mkv",
                "name": f"戴拿奥特曼 - S01E{ep:02d} .mkv",
                "work_key": f"tv:1997:S01E{ep:02d}",
                "media_type": "tv",
                "tmdb_id": "1997",
                "title": "戴拿奥特曼",
                "year": 1997,
                "season": 1,
                "episode": ep,
                "decision": "KEEP_IN_PACKAGE",
                "keep_reason_code": "missing_unmatched",
                "executed": False,
                "manual_eligible": True,
                "reason": "库内缺失但未命中优先级规则",
            }
            for ep in range(1, 52)
        ]
        job = core_jobs.create_job(self.store, "package_screen", now=self.now)
        core_jobs.finish_job(
            self.store, job["job_id"], status="done", phase="done",
            progress={"processed_files": 51, "total_files": 51},
            result={"summary": {"total": 51, "add": 0, "upgrade": 0, "executed": 0, "keep_in_package": 51}, "items": items},
            now=self.now + 100,
        )

        cfg = core_config.CoreLoopConfig(u115_storage="u115", priority_rule_group="default")
        calls = []

        def failing_stream(_sid, path, _pc):
            calls.append(path)
            raise RuntimeError("U115Pan 获取文件直链返回空响应（文件可能已移动或格式异常）")

        r1 = core_probe.run_safe_batch_probe(
            self.store, cfg, SimpleNamespace(),
            interval_seconds=0,
            stream_url_fn=failing_stream,
            ffprobe_fn=lambda _u, _h: {},
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(r1["failed"], 1)
        self.assertEqual(len(r1["failed_groups"]), 1)
        self.assertIn("戴拿奥特曼 - S01E01 .mkv", r1["failed_groups"][0]["sample_name"])
        self.assertIn("U115Pan 获取文件直链返回空响应", r1["failed_groups"][0]["reason"])

        # 汇总计数：真未探测归 0，探测失败为 51，并带失败样本摘要
        page = core_jobs.query_screen_items_page(self.store, job["job_id"], view="KEEP_MISSING_PROBE_FAILED")
        self.assertEqual(page["total"], 51)
        self.assertEqual(page["probe_counts"]["unprobed_missing"], 0)
        self.assertEqual(page["probe_counts"]["probe_failed_missing"], 51)
        self.assertEqual(len(page["probe_counts"]["failed_samples"]), 1)
        self.assertIn("U115Pan 获取文件直链返回空响应", page["probe_counts"]["failed_samples"][0]["reason"])

        # 二次补跑：不再重复探测已标 probe_failed 的 51 项，彻底打破死循环
        calls.clear()
        r2 = core_probe.run_safe_batch_probe(
            self.store, cfg, SimpleNamespace(),
            interval_seconds=0,
            stream_url_fn=failing_stream,
            ffprobe_fn=lambda _u, _h: {},
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(r2["total_candidates"], 0)
        self.assertEqual(calls, [])

    def test_2_screening_ui_defaults_to_pending_and_removes_all_view(self) -> None:
        """筛选页去掉「全部」视图并默认展示「待处理」，展示探测失败提示与右对齐规整标签。"""
        vue_src = Path("plugins.v3/pt115orchestrator/src/CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("const decisionFilter = ref('PENDING')", vue_src)
        self.assertIn("probeFailedMissingCount", vue_src)
        self.assertIn("KEEP_MISSING_PROBE_FAILED", vue_src)
        self.assertIn("toggleSingleExpand", vue_src)


if __name__ == "__main__":
    unittest.main()
