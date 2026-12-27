"""v0.9.52 第五批需求全量回归测试（覆盖 1~7 项）。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
PT115Orchestrator = _PLUGIN.PT115Orchestrator
core_config = _PLUGIN.core_config
core_executor = _PLUGIN.core_executor
core_jobs = _PLUGIN.core_jobs
pt_pipeline = _PLUGIN.pt_pipeline
pt_cleanup = _PLUGIN.pt_cleanup
collector_mod = _PLUGIN.collector
cfg_mod = _PLUGIN.config

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0952Batch5RegressionTests(unittest.TestCase):
    def test_1_3_4_5_6_frontend_ui_contracts(self) -> None:
        page_vue = (SRC / "Page.vue").read_text(encoding="utf-8")
        self.assertNotIn("辅助/观察", page_vue)
        self.assertNotIn('value="observe"', page_vue)
        self.assertIn('value="library"', page_vue)
        self.assertIn('value="screening"', page_vue)
        self.assertIn('value="config"', page_vue)
        self.assertIn('value="pt_auto"', page_vue)

        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("回到待处理", scr_vue)
        self.assertNotIn("grouped = !grouped", scr_vue)
        self.assertNotIn("平铺全部单集", scr_vue)
        self.assertIn("const grouped = ref(true)", scr_vue)
        self.assertIn("normalizeKeepGroupReason", scr_vue)

        lib_vue = (SRC / "CoreLibraryTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("按作品折叠", lib_vue)
        self.assertNotIn("平铺分集", lib_vue)

        core_loop_js = (SRC / "coreLoop.js").read_text(encoding="utf-8")
        self.assertIn("export function normalizeKeepGroupReason", core_loop_js)
        self.assertIn("蓝光原盘已排除（.iso / !BLU 规则排除），留在原大包", core_loop_js)

        cfg_vue = (SRC / "CoreConfigTab.vue").read_text(encoding="utf-8")
        self.assertNotIn("通用核心配置与路径拓扑", cfg_vue)
        for must_have in (
            "PT115 / 通用配置",
            "从 STRM 助手导入",
            "大包整理 · 存量",
            "PT 追片 · 新增",
            "115 存储实例",
            "115 大包目录",
            "优先级规则组",
            "洗版旧文件目录",
            "入库资源",
            "订阅追片",
            "qBittorrent 下载",
            "资源源文件",
            "硬链接和刮削",
            "115 资源库",
            "本地 STRM 输出",
            "真实执行",
            "保存配置",
        ):
            self.assertIn(must_have, cfg_vue)

    def test_2_auto_cleanup_not_blocked_by_legacy_dry_run_while_preview_remains_safe(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "pt115.sqlite3")
            store.start()
            self.addCleanup(store.stop)

            # 1) 旧配置 cleanup_dry_run=True 在 v0.9.74 升级后默认暂停自动删除，防止误删（T05）
            pt_pipeline.save_pt_config(
                store,
                {
                    "cleanup_timing_policy": "after_verified",
                    "cleanup_dry_run": True,
                    "auto_cleanup_enabled": True,
                    "auto_cleanup_interval_minutes": 5,
                },
            )
            preview_res = pt_cleanup.execute_cleanup(store, phase="full", dry_run=True, now=1_760_000_000_000)
            self.assertEqual(preview_res["mode"], "dry_run")
            self.assertEqual(preview_res["cleaned_count"], 0)
            col_paused = collector_mod.Collector(store, cfg_mod.Settings())
            self.assertEqual(col_paused._maybe_run_auto_cleanup(1_760_000_000_000)["status"], "skipped")

            # 2) 用户重新保存确认（auto_cleanup_enabled=True 且 cleanup_dry_run=False）后，after_verified 正常自动执行
            pt_pipeline.save_pt_config(
                store,
                {
                    "cleanup_timing_policy": "after_verified",
                    "cleanup_dry_run": False,
                    "auto_cleanup_enabled": True,
                    "auto_cleanup_interval_minutes": 5,
                },
            )
            live_auto_res = pt_cleanup.execute_cleanup(
                store, phase="full", dry_run=False, allow_auto=True, intent="auto", now=1_760_000_000_000,
            )
            self.assertEqual(live_auto_res["mode"], "live")

            col = collector_mod.Collector(store, cfg_mod.Settings())
            out = col._maybe_run_auto_cleanup(1_760_000_000_000)
            self.assertEqual(out["status"], "executed")

    def test_7_core_execute_over_100_items_runs_all_batches_and_collects_failed_ids(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = PT115Orchestrator()
            plugin.get_data_path = lambda: root  # type: ignore[method-assign]
            store = Store(root / "pt115.sqlite3")
            store.start()
            self.addCleanup(store.stop)
            plugin._store = store
            plugin._enabled = True

            @contextmanager
            def _reuse_store(*args, **kwargs):
                yield store

            plugin._writable_store = _reuse_store  # type: ignore[method-assign]
            plugin._core_jobs = core_jobs.CoreJobManager(
                write_store_factory=_reuse_store,
                read_store_factory=lambda: store,
            )

            # 预置 250 条大包筛选结果（object_id 唯一）
            total_items = 250
            screen_items = []
            for i in range(1, total_items + 1):
                screen_items.append({
                    "object_id": f"obj_{i:04d}",
                    "provider_id": f"obj_{i:04d}",
                    "pickcode": f"pc{i:04d}",
                    "work_key": f"movie:{10000 + i}",
                    "media_type": "movie",
                    "tmdb_id": str(10000 + i),
                    "title": f"测试电影{i}",
                    "year": 2025,
                    "decision": "ADD",
                    "source_path": f"/大包/Movie_{i:04d}.mkv",
                    "size": 1024,
                    "target": {"target_path": f"/影视资源/电影/华语电影/测试电影{i} (2025)/测试电影{i} (2025).mkv"},
                })

            job_screen = core_jobs.create_job(store, "package_screen", now=1_760_000_000_000)
            core_jobs.finish_job(
                store,
                job_screen["job_id"],
                status="done",
                phase="done",
                progress={"total_files": total_items},
                result={"items": screen_items, "summary": {"total": total_items, "add": total_items}},
                now=1_760_000_001_000,
            )

            # 注入 stub 执行器：验证每次收到 <=100 项，累计执行 250 项，并让第 2 批第 1 项 rolled_back 验证 failed_object_ids 收集
            seen_batch_sizes: list[int] = []
            orig_exec = core_executor.execute_core_tasks

            def fake_exec(st, batch, cfg, adapter, *, dry_run=True, on_progress=None, cancel_event=None, **kw):
                seen_batch_sizes.append(len(batch))
                steps = []
                done_n = 0
                failed_n = 0
                rolled_n = 0
                for idx, t in enumerate(batch, 1):
                    if t["object_id"] == "obj_0101":
                        steps.append({"step_order": idx, "object_id": t["object_id"], "status": "rolled_back", "error": "mock fail"})
                        failed_n += 1
                        rolled_n += 1
                    else:
                        steps.append({"step_order": idx, "object_id": t["object_id"], "status": "done", "error": ""})
                        done_n += 1
                return {
                    "run_id": f"run-b{len(seen_batch_sizes)}",
                    "mode": "dry_run" if dry_run else "live",
                    "status": "completed" if failed_n == 0 else "partial",
                    "real_115_writes": 0,
                    "counts": {"total": len(batch), "done": done_n, "failed": failed_n, "rolled_back": rolled_n},
                    "steps": steps,
                }

            core_executor.execute_core_tasks = fake_exec  # type: ignore[assignment]
            self.addCleanup(setattr, core_executor, "execute_core_tasks", orig_exec)

            submitted = plugin.run_core_execute({
                "object_ids": [it["object_id"] for it in screen_items],
                "dry_run": True,
                "live": False,
                "batch_size": 100,
            })
            jid = submitted["job_id"]
            final_job = None
            for _ in range(100):
                cur = core_jobs.get_job(store, jid)
                if cur and cur["status"] != "running":
                    final_job = cur
                    break
                sleep(0.05)

            self.assertIsNotNone(final_job)
            assert final_job is not None
            self.assertEqual(final_job["status"], "done")
            self.assertEqual(seen_batch_sizes, [100, 100, 50])
            res = final_job["result"]
            self.assertEqual(res["batch_total"], 3)
            self.assertEqual(res["requested_count"], 250)
            self.assertEqual(res["matched_count"], 250)
            self.assertEqual(res["counts"]["total"], 250)
            self.assertEqual(res["counts"]["done"], 249)
            self.assertEqual(res["counts"]["failed"], 1)
            self.assertEqual(res["failed_object_ids"], ["obj_0101"])


if __name__ == "__main__":
    unittest.main()
