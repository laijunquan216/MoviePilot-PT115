"""v0.9.83 第二十五批回归测试：48,826 项真实执行秒级异步启动防 504 + 防重 + 配置密度回调与开关不重叠。"""
from __future__ import annotations

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from unittest.mock import patch

from support import load_plugin


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3/pt115orchestrator/src"
plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_jobs = plugin_mod.core_jobs
core_probe = plugin_mod.core_probe


def _make_item(idx: int) -> dict:
    show = idx // 40
    ep = (idx % 40) + 1
    return {
        "object_id": f"oid-{idx}",
        "source_path": f"/电视剧大包/剧集{show}/S01E{ep:02d}.mkv",
        "work_key": f"tv:{30000 + show}:S01E{ep:02d}",
        "media_type": "tv",
        "tmdb_id": str(30000 + show),
        "title": f"测试剧集 {show}",
        "season": 1,
        "episode": ep,
        "decision": "ADD",
        "executed": False,
        "manual_eligible": True,
        "probe_verified": True,
        "reason": "命中 P3",
        "target": {"target_path": f"/影视资源/电视剧/测试剧集 {show}/Season 1/S01E{ep:02d}.mkv"},
    }


class Batch25AsyncExecuteStartupAndConfigDensityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.instance = plugin_mod.PT115Orchestrator()
        self.instance.get_data_path = lambda: self.root  # type: ignore[method-assign]
        self.instance.get_state = lambda: True  # type: ignore[method-assign]
        self.addCleanup(self.instance.stop_service)
        self.now = int(time() * 1000)
        with self.instance._writable_store() as store:
            core_config.save_core_config(
                store,
                {
                    "u115_storage": "u115",
                    "u115_library_roots": ["/影视资源"],
                    "u115_package_roots": ["/电视剧大包"],
                    "local_strm_root": str(self.root / "strm"),
                    "priority_rule_group": "默认规则",
                    "real_115_write_enabled": True,
                },
            )

    def test_1_48826_items_live_execute_starts_immediately_and_dedupes_repeat_clicks(self) -> None:
        """验收：48,826 量级全选真实执行应在数秒内立即创建 core_execute job 并返回，重复点击防重且透传 pre_exec_probe=True。"""
        total_n = 48_826
        items = [_make_item(i) for i in range(total_n)]
        with self.instance._writable_store() as store:
            scr_job = core_jobs.create_job(store, "package_screen", now=self.now)
            core_jobs.finish_job(
                store,
                scr_job["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": total_n, "total_files": total_n},
                result={
                    "summary": {"total": total_n, "add": total_n, "upgrade": 0, "executed": 0, "keep_in_package": 0},
                    "items": items,
                },
                now=self.now + 500,
            )

        first_batch_started = threading.Event()
        seen_pre_exec_probe: list[bool] = []

        def fake_execute(store, batch, cfg, adapter, **kwargs):
            seen_pre_exec_probe.append(bool(kwargs.get("pre_exec_probe")))
            first_batch_started.set()
            cancel_ev = kwargs.get("cancel_event")
            if cancel_ev is not None:
                cancel_ev.wait(timeout=2.0)
            return {
                "run_id": "run-fake-1",
                "counts": {"done": len(batch), "failed": 0, "rolled_back": 0},
                "real_115_writes": 0,
                "steps": [],
            }

        with patch.object(core_executor, "execute_core_tasks", side_effect=fake_execute), \
             patch.object(self.instance, "_sync_latest_screen_job", return_value=None):
            t0 = monotonic()
            started = self.instance.run_core_execute({
                "select_all_filter": {"job_id": scr_job["job_id"], "view": "PENDING"},
                "live": True,
                "dry_run": False,
                "batch_size": 100,
            })
            startup_elapsed = monotonic() - t0

            # 启动接口必须在 2 秒内返回并立即落库创建 running job（杜绝 60s HTTP 504）
            self.assertLess(startup_elapsed, 2.0)
            self.assertEqual(started["status"], "running")
            self.assertTrue(str(started["job_id"]).startswith("core_execute-"))

            # 立即重复点击必须防重接回同一 job
            dup = self.instance.run_core_execute({
                "select_all_filter": {"job_id": scr_job["job_id"], "view": "PENDING"},
                "live": True,
                "dry_run": False,
            })
            self.assertTrue(dup.get("already_running"))
            self.assertEqual(dup["job_id"], started["job_id"])

            # 等待后台完成 48,826 项准备并进入首批执行，确认 pre_exec_probe=True 仍生效
            self.assertTrue(first_batch_started.wait(timeout=15.0))
            self.assertEqual(seen_pre_exec_probe, [True])

            # 取消并等待任务干净退出
            self.instance._core_jobs.cancel_job(started["job_id"])
            for _ in range(50):
                rs = self.instance._read_store()
                st = core_jobs.get_job(rs, started["job_id"]) if rs else None
                if st and st.get("status") != "running":
                    break
                sleep(0.05)

    def test_2_config_density_balanced_and_live_switch_no_overlap(self) -> None:
        """通用配置回调适中密度，真实执行开关使用 inline 与独立间距避免遮挡文字。"""
        cfg_vue = (SRC / "CoreConfigTab.vue").read_text(encoding="utf-8")
        self.assertIn("--v-input-control-height: 34px", cfg_vue)
        self.assertIn("pt115-live-toggle", cfg_vue)
        self.assertIn("pt115-live-label", cfg_vue)
        self.assertIn("pt115-live-switch", cfg_vue)
        self.assertIn("inline", cfg_vue)


if __name__ == "__main__":
    unittest.main()
