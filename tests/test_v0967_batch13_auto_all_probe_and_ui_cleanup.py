"""v0.9.67 第十三批回归测试：
1. 自动探测范围修正：scope='auto_all' 在单后台任务内先校验待处理项（actionable），再自动探测「库内缺失·未命中规则」未探测项（missing_unmatched），
   沿用缓存、串行限速与熔断自动续探；
2. 探测 UI 精简：CoreScreeningTab.vue 仅保留唯一「停止探测」按钮，子类标签「未识别 / 规则排除」去掉括号后缀。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
import unittest

from support import ROOT, load_plugin

_PLUGIN, _ = load_plugin()
Store = _PLUGIN.store.Store
core_config = _PLUGIN.core_config
core_jobs = _PLUGIN.core_jobs
core_probe = _PLUGIN.core_probe

SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0967Batch13Tests(unittest.TestCase):
    def _new_store(self, root: Path):
        store = Store(root / "pt115.db")
        store.start()
        self.addCleanup(store.stop)
        return store

    def test_1_auto_all_probe_runs_actionable_then_missing_unmatched_with_autorecover(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._new_store(root)
            core_config.save_core_config(store, {
                "u115_storage": "115网盘",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/大包"],
                "priority_rule_group": "PT115",
            })

            plugin = _PLUGIN.PT115Orchestrator()
            plugin.get_data_path = lambda: root  # type: ignore[method-assign]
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

            call_order: list[tuple[str, int]] = []
            orig_check = core_probe.check_ffprobe_available
            orig_act = core_probe.run_actionable_verify_probe
            orig_miss = core_probe.run_safe_batch_probe
            core_probe.check_ffprobe_available = lambda: "ffprobe"  # type: ignore[assignment]
            self.addCleanup(setattr, core_probe, "check_ffprobe_available", orig_check)

            def fake_act(st, cfg, adapter, **kw):
                call_order.append(("actionable", int(kw.get("max_circuit_recoveries") or 0)))
                return {
                    "scope": "actionable", "total_candidates": 2, "probed": 2, "cache_hits": 1,
                    "verified": 2, "demoted": 0, "failed": 0,
                    "circuit_broken": False, "circuit_reason": "", "circuit_recoveries": 0,
                    "stopped": False, "real_115_writes": 0,
                }

            def fake_miss(st, cfg, adapter, **kw):
                call_order.append(("missing_unmatched", int(kw.get("max_circuit_recoveries") or 0)))
                return {
                    "total_candidates": 5, "probed": 5, "cache_hits": 2,
                    "promoted_add": 3, "promoted_upgrade": 0, "moved_excluded": 1,
                    "still_unmatched": 1, "failed": 0,
                    "circuit_broken": False, "circuit_reason": "", "circuit_recoveries": 1,
                    "stopped": False, "real_115_writes": 0,
                }

            core_probe.run_actionable_verify_probe = fake_act  # type: ignore[assignment]
            core_probe.run_safe_batch_probe = fake_miss  # type: ignore[assignment]
            self.addCleanup(setattr, core_probe, "run_actionable_verify_probe", orig_act)
            self.addCleanup(setattr, core_probe, "run_safe_batch_probe", orig_miss)

            started = plugin.start_core_batch_probe({"scope": "auto_all"})
            jid = started["job_id"]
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
            self.assertEqual(
                call_order,
                [
                    ("actionable", core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES),
                    ("missing_unmatched", core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES),
                ],
            )
            res = final_job["result"]
            self.assertEqual(res["scope"], "auto_all")
            self.assertEqual(res["probed"], 7)
            self.assertEqual(res["cache_hits"], 3)
            self.assertEqual(res["verified"], 2)
            self.assertEqual(res["promoted_add"], 3)
            self.assertEqual(res["circuit_recoveries"], 1)

    def test_2_ui_single_stop_button_and_clean_subclass_label(self) -> None:
        scr_vue = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertEqual(scr_vue.count('@click="stopBatchProbe"'), 1)
        self.assertIn("startBatchProbe('auto_all')", scr_vue)

        core_loop_js = (SRC / "coreLoop.js").read_text(encoding="utf-8")
        self.assertIn("未识别 / 规则排除", core_loop_js)
        self.assertNotIn("原盘·杜比", core_loop_js)


if __name__ == "__main__":
    unittest.main()
