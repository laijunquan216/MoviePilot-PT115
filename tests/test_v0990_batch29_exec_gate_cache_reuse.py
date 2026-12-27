"""v0.9.90 第二十九批回归测试：执行探测门禁结果持久化复用（续跑秒级/仅增量、规则/缓存/重算失效、纯 DV P5 守卫不放宽）。"""
from __future__ import annotations

import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from unittest.mock import patch

from support import load_plugin


plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_jobs = plugin_mod.core_jobs
core_probe = plugin_mod.core_probe


def _make_item(idx: int, *, probe_verified: bool = True) -> dict:
    show = idx // 20
    ep = (idx % 20) + 1
    return {
        "object_id": f"oid-{idx}",
        "provider_id": f"oid-{idx}",
        "pickcode": f"pc-{idx}",
        "source_path": f"/电视剧大包/剧集{show}/S01E{ep:02d}.2160p.DV.HDR.mkv",
        "work_key": f"tv:{60000 + show}:S01E{ep:02d}",
        "media_type": "tv",
        "tmdb_id": str(60000 + show),
        "title": f"测试剧集 {show}",
        "year": 2025,
        "season": 1,
        "episode": ep,
        "decision": "ADD",
        "executed": False,
        "manual_eligible": True,
        "probe_verified": probe_verified,
        "reason": "命中 P1",
        "target": {"target_path": f"/影视资源/电视剧/测试剧集 {show}/Season 1/S01E{ep:02d}.mkv"},
    }


class _RuleStubAdapter:
    def __init__(self, rule_def: str = "(!DOLBY | HDR) & CNSUB") -> None:
        self.rule_def = rule_def

    def list_rule_groups(self) -> list[dict]:
        return [{"name": "默认规则", "rule_string": self.rule_def}]

    def evaluate_priority(self, name, *, description="", rule_group="", **kwargs):
        if "HDR" in name or "HDR" in description:
            return {"rule_group": rule_group, "rank": 1, "pri_order": 1, "label": "P1"}
        return None

    def recommend_target(self, source_path, rec, **kwargs):
        return {"target_path": f"/影视资源/电视剧/测试剧集/Season 1/{PurePosixPath(source_path).name}"}


class Batch29ExecGateCacheReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.instance = plugin_mod.PT115Orchestrator()
        self.instance.get_data_path = lambda: self.root  # type: ignore[method-assign]
        self.instance.get_state = lambda: True  # type: ignore[method-assign]
        self.addCleanup(self.instance.stop_service)
        self.now = int(time() * 1000)
        with self.instance._writable_store() as st:
            core_config.save_core_config(
                st,
                {
                    "u115_storage": "u115",
                    "u115_library_roots": ["/影视资源"],
                    "u115_package_roots": ["/电视剧大包"],
                    "local_strm_root": str(self.root / "strm"),
                    "priority_rule_group": "默认规则",
                    "real_115_write_enabled": True,
                },
            )

    def _run_and_wait(self, scr_job_id: str, adapter: _RuleStubAdapter) -> dict:
        def _fake_exec(store, batch, cfg, adp, **kwargs):
            return {
                "run_id": "run-noop",
                "counts": {"done": 0, "failed": 0, "rolled_back": 0},
                "real_115_writes": 0,
                "steps": [],
            }

        with patch.object(plugin_mod.core_mp_adapter, "MPNativeAdapter", return_value=adapter), \
             patch.object(core_executor, "execute_core_tasks", side_effect=_fake_exec), \
             patch.object(core_jobs, "mark_screen_items_executed_incremental", return_value=True):
            started = self.instance.run_core_execute({
                "select_all_filter": {"job_id": scr_job_id, "view": "PENDING"},
                "live": True,
                "dry_run": False,
                "batch_size": 200,
            })
            for _ in range(120):
                rs = self.instance._read_store()
                st = core_jobs.get_job(rs, started["job_id"]) if rs else None
                if st and st.get("status") != "running":
                    return st
                sleep(0.02)
            self.fail("core_execute job did not finish in time")

    def test_1_resume_reuses_gate_cache_and_only_checks_delta_or_invalidated_items(self) -> None:
        """验收：首次全量校验持久化门禁缓存；续跑秒级全复用（0 次 _apply_probe_to_item）；规则变更/探测缓存改纯 P5 精确失效重验。"""
        items = [_make_item(i) for i in range(60)]
        ok_probe = {
            "width": 3840, "height": 2160, "codec": "hevc",
            "dolby_vision": True, "hdr": True, "dv_profile": 8,
            "dv_bl_signal_compatibility_id": 1, "pure_dv": False,
            "has_chinese_sub": True,
        }
        with self.instance._writable_store() as st:
            for it in items:
                core_probe.save_cached_probe(st, pickcode=it["pickcode"], source_path=it["source_path"], probe=ok_probe)
            scr_job = core_jobs.create_job(st, "package_screen", now=self.now)
            core_jobs.finish_job(
                st,
                scr_job["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": len(items), "total_files": len(items)},
                result={"summary": {"total": len(items), "add": len(items), "upgrade": 0, "executed": 0, "keep_in_package": 0}, "items": items},
                now=self.now + 100,
            )

        orig_apply = core_probe._apply_probe_to_item
        apply_calls: list[str] = []

        def _counting_apply(store, item, *args, **kwargs):
            apply_calls.append(str(item.get("object_id") or ""))
            return orig_apply(store, item, *args, **kwargs)

        adapter = _RuleStubAdapter("(!DOLBY | HDR) & CNSUB")
        with patch.object(core_probe, "_apply_probe_to_item", side_effect=_counting_apply):
            # 1) 首次冷启动：校验全部 60 项并持久化门禁缓存
            j1 = self._run_and_wait(scr_job["job_id"], adapter)
            self.assertEqual(j1["status"], "done")
            self.assertEqual(len(apply_calls), 60)

            # 2) 续跑（同筛选轮次、无变化）：0 次 _apply_probe_to_item，全部秒级复用
            apply_calls.clear()
            t0 = monotonic()
            j2 = self._run_and_wait(scr_job["job_id"], adapter)
            resume_elapsed = monotonic() - t0
            self.assertEqual(j2["status"], "done")
            self.assertEqual(len(apply_calls), 0)
            self.assertLess(resume_elapsed, 1.0)

            # 3) 单项探测缓存变为纯 DV P5：仅重验该 1 项并严格拦截降回大包（其余 59 项仍复用）
            p5_probe = {
                "width": 3840, "height": 2160, "codec": "hevc",
                "dolby_vision": True, "hdr": False, "dv_profile": 5,
                "dv_bl_signal_compatibility_id": 0, "pure_dv": True,
                "has_chinese_sub": True,
            }
            with self.instance._writable_store() as st:
                core_probe.save_cached_probe(st, pickcode=items[5]["pickcode"], source_path=items[5]["source_path"], probe=p5_probe)
            apply_calls.clear()
            j3 = self._run_and_wait(scr_job["job_id"], adapter)
            self.assertEqual(j3["status"], "done")
            self.assertEqual(apply_calls, ["oid-5"])
            self.assertEqual(j3["result"]["counts"]["total"], 59)

            # 4) 规则组定义变更：指纹全失效，剩余 59 项全部重新校验
            apply_calls.clear()
            adapter_v2 = _RuleStubAdapter("(!DOLBY | HDR) & CNSUB & 2160p")
            j4 = self._run_and_wait(scr_job["job_id"], adapter_v2)
            self.assertEqual(j4["status"], "done")
            self.assertEqual(len(apply_calls), 59)

    def test_2_unverified_item_never_reuses_gate_cache_and_stays_blocked(self) -> None:
        """未校验且无探测缓存的条目绝不命中门禁缓存，始终保持拦截不可执行。"""
        items = [_make_item(0, probe_verified=False)]
        with self.instance._writable_store() as st:
            scr_job = core_jobs.create_job(st, "package_screen", now=self.now)
            core_jobs.finish_job(
                st,
                scr_job["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": 1, "total_files": 1},
                result={"summary": {"total": 1, "add": 1, "upgrade": 0, "executed": 0, "keep_in_package": 0}, "items": items},
                now=self.now + 100,
            )
            # 即使人工注入一条伪造的门禁缓存，probe_verified=False 且无探测缓存仍必须拦截
            core_probe.save_exec_gate_cache(st, scr_job["job_id"], {"oid-0": "fake"})

        j = self._run_and_wait(scr_job["job_id"], _RuleStubAdapter())
        self.assertEqual(j["status"], "failed")
        self.assertIn("尚未完成媒体流探测校验", j["error"])


if __name__ == "__main__":
    unittest.main()
