"""v0.9.86 第二十七批回归与压测验收：方案 B（按季批量移动 + 半成功补偿/异常降级 + 抽样探测复用防重复直链探测）。"""
from __future__ import annotations

import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from tests.test_v0984_batch26_plan_a_request_optimization import (
    _CountingFakeU115Client,
    _StubAdapter,
    _make_season_tasks,
    core_config,
    core_executor,
    plugin_mod,
)


core_probe = plugin_mod.core_probe


class Batch27PlanBBatchMoveAndSampledProbeReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)
        self.cfg = core_config.CoreLoopConfig(
            u115_storage="u115-test",
            u115_library_roots=("/影视资源",),
            u115_package_roots=("/电视剧大包",),
            local_strm_root=str(self.root / "strm"),
            u115_staging_root="/PT115洗版暂存",
            priority_rule_group="默认规则",
            strm_helper_origin="http://127.0.0.1:3000",
            strm_url_format="pickcode",
            real_115_write_enabled=True,
        )

    def test_1_plan_b_partial_move_on_false_response_recovers_moved_and_degrades_rest(self) -> None:
        """半成功补偿（批移返回 False 但前 2 集已移入目标）：识别已移入 2 集直接改名核验收尾，其余 3 集降级单文件成功，台账与 STRM 5/5 完整。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        orig_req = client._request_api

        def _partial_batch_move(method: str, endpoint: str, **kwargs):
            data = kwargs.get("data") or {}
            raw_fids = str(data.get("file_ids") or "")
            if endpoint == "/open/ufile/move" and "," in raw_fids:
                client.calls["move"] += 1
                fids = [x.strip() for x in raw_fids.split(",") if x.strip()]
                to_cid = str(data.get("to_cid"))
                dest_path = client.dir_by_id[to_cid]
                # 仅移动前 2 个文件，随后返回 state=False（模拟半成功）
                for fid in fids[:2]:
                    f = client.files_by_id[fid]
                    f.parent_cid = to_cid
                    f.path = f"{dest_path.rstrip('/')}/{f.name}"
                return {"state": False}
            return orig_req(method, endpoint, **kwargs)

        client._request_api = _partial_batch_move  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
        )
        self.assertEqual(res["counts"]["done"], 5)
        self.assertEqual(res["counts"]["failed"], 0)
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt, 5)
        for step in res["steps"]:
            self.assertEqual(step["status"], "done")
            self.assertTrue(Path(step["strm_path"]).is_file())

    def test_2_plan_b_silent_skip_in_batch_move_rolls_back_only_missing_and_retries_cleanly(self) -> None:
        """半成功补偿（批移返回 True 但 115 静默漏移第 3 集）：核验捕获第 3 集标记 rolled_back，其余 4 集完成；续跑仅重跑第 3 集并成功。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        orig_req = client._request_api
        skip_once = {"done": False}

        def _silent_skip_ep3(method: str, endpoint: str, **kwargs):
            data = kwargs.get("data") or {}
            raw_fids = str(data.get("file_ids") or "")
            if endpoint == "/open/ufile/move" and "," in raw_fids and not skip_once["done"]:
                skip_once["done"] = True
                client.calls["move"] += 1
                fids = [x.strip() for x in raw_fids.split(",") if x.strip()]
                to_cid = str(data.get("to_cid"))
                dest_path = client.dir_by_id[to_cid]
                for fid in fids:
                    if fid == "500003":
                        continue  # 静默漏移
                    f = client.files_by_id[fid]
                    f.parent_cid = to_cid
                    f.path = f"{dest_path.rstrip('/')}/{f.name}"
                return {"state": True}
            return orig_req(method, endpoint, **kwargs)

        client._request_api = _silent_skip_ep3  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res1 = core_executor.execute_core_tasks(
                self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
            )
        self.assertEqual(res1["counts"]["done"], 4)
        self.assertEqual(res1["counts"]["failed"], 1)
        by_oid = {s["object_id"]: s["status"] for s in res1["steps"]}
        self.assertEqual(by_oid["500003"], "rolled_back")

        # 续跑：按 list_live_executed_map 过滤后仅剩第 3 集，单文件补移成功
        by_obj, by_src = core_executor.list_live_executed_map(self.store)
        remaining = [t for t in tasks if t["object_id"] not in by_obj and t["source_path"] not in by_src]
        self.assertEqual([t["object_id"] for t in remaining], ["500003"])
        res2 = core_executor.execute_core_tasks(
            self.store, remaining, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now + 100,
        )
        self.assertEqual(res2["counts"]["done"], 1)
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt, 5)

    def test_3_plan_b_batch_move_exception_degrades_to_single_item_path(self) -> None:
        """批移接口抛异常（例如不支持逗号分隔多 ID）时，自动无损降级为逐项单文件旧路径，5/5 全部成功。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        orig_req = client._request_api

        def _reject_multi_id(method: str, endpoint: str, **kwargs):
            data = kwargs.get("data") or {}
            if endpoint == "/open/ufile/move" and "," in str(data.get("file_ids") or ""):
                raise RuntimeError("115 rejected comma file_ids")
            return orig_req(method, endpoint, **kwargs)

        client._request_api = _reject_multi_id  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
        )
        self.assertEqual(res["counts"]["done"], 5)
        self.assertEqual(res["counts"]["failed"], 0)
        self.assertEqual(client.calls["move"], 5)

    def test_4_verify_task_before_live_execute_reuses_sampled_probe_info_and_keeps_p5_guard(self) -> None:
        """抽样推导分集已有有效 probe_info 时不重复发 115 探测，但纯 DV P5 硬守卫仍严格拦截。"""
        class _RuleAdapter:
            def evaluate_priority(self, name, *, description="", rule_group="", **kwargs):
                if "HDR" in name or "HDR" in description:
                    return {"rule_group": rule_group, "rank": 1, "pri_order": 1, "label": "P1"}
                return None

            def recommend_target(self, source_path, rec, **kwargs):
                return {"target_path": f"/影视资源/电视剧/测试剧/Season 1/{PurePosixPath(source_path).name}"}

        # A) 抽样 P8.1（DV+HDR）直接复用 task.probe_info，0 次远程探测，放行
        ok_task = {
            "object_id": "ep-ok",
            "work_key": "tv:50001:S01E02",
            "media_type": "tv",
            "tmdb_id": "50001",
            "title": "测试剧",
            "year": 2025,
            "season": 1,
            "episode": 2,
            "decision": "ADD",
            "source_path": "/电视剧大包/测试剧/S01E02.2160p.DV.HDR.mkv",
            "probe_verified": True,
            "probe_method": "sampled",
            "probe_info": {
                "width": 3840, "height": 2160, "codec": "hevc",
                "dolby_vision": True, "hdr": True, "dv_profile": 8,
                "dv_bl_signal_compatibility_id": 1, "pure_dv": False,
                "has_chinese_sub": True,
            },
        }
        with patch.object(core_probe, "_probe_single_media_payload", side_effect=AssertionError("不得重复发 115 探测")):
            ok, reason, _ = core_probe.verify_task_before_live_execute(
                self.store, ok_task, self.cfg, _RuleAdapter(),
                ledger_by_work={}, rule_exclusions={"dolby_pure"},
            )
        self.assertTrue(ok, reason)

        # B) 抽样纯 DV P5 即使 probe_verified=True，纯 DV P5 硬守卫仍必须拦截
        p5_task = {
            **ok_task,
            "object_id": "ep-p5",
            "work_key": "tv:50001:S01E03",
            "probe_info": {
                "width": 3840, "height": 2160, "codec": "hevc",
                "dolby_vision": True, "hdr": False, "dv_profile": 5,
                "dv_bl_signal_compatibility_id": 0, "pure_dv": True,
                "has_chinese_sub": True,
            },
        }
        with patch.object(core_probe, "_probe_single_media_payload", side_effect=AssertionError("不得重复发 115 探测")):
            ok2, reason2, _ = core_probe.verify_task_before_live_execute(
                self.store, p5_task, self.cfg, _RuleAdapter(),
                ledger_by_work={}, rule_exclusions={"dolby_pure"},
            )
        self.assertFalse(ok2)
        self.assertIn("杜比", reason2)

    def test_5_cancel_before_flush_does_not_move_pending_season_items(self) -> None:
        """v0.9.87 取消语义：主循环中途 cancel 时，已攒批未移动的整季项绝不触发移动，直接标记 cancelled。"""
        import threading

        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        cancel_ev = threading.Event()
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        orig_exists = storage.exists
        seen = {"n": 0}

        def _exists_then_cancel(path, **kwargs):
            ok = orig_exists(path, **kwargs)
            seen["n"] += 1
            if seen["n"] == 3:
                cancel_ev.set()
            return ok

        storage.exists = _exists_then_cancel  # type: ignore[method-assign]
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(),
            storage=storage, dry_run=False, now=self.now, cancel_event=cancel_ev,
        )
        # 绝不发起任何移动或重命名
        self.assertEqual(client.calls["move"], 0)
        self.assertEqual(client.calls["rename"], 0)
        self.assertEqual(res["counts"]["done"], 0)
        with self.store.read() as db:
            dangling = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='pending_move'").fetchone()[0])
            cancelled_cnt = int(db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='cancelled'").fetchone()[0])
        self.assertEqual(dangling, 0)
        self.assertEqual(cancelled_cnt, 3)

    def test_6_cancel_during_rename_stops_renaming_finalizes_done_and_returns_rest(self) -> None:
        """v0.9.87 取消语义：rename 循环中途 cancel 时停止继续改名，已改名项正常核验收尾入账，未改名项归位原目录并可续跑。"""
        import threading

        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        cancel_ev = threading.Event()
        orig_rename = client.rename

        def _rename_then_cancel(file_item, new_name):
            ok = orig_rename(file_item, new_name)
            if client.calls["rename"] == 2:
                cancel_ev.set()
            return ok

        client.rename = _rename_then_cancel  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res1 = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(),
            storage=storage, dry_run=False, now=self.now, cancel_event=cancel_ev,
        )
        # 第 2 集改名后即停止，不再对第 3-5 集改名
        self.assertEqual(client.calls["rename"], 2)
        self.assertEqual(res1["counts"]["done"], 2)
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt, 2)

        # 续跑：按已执行过滤后仅剩第 3-5 集（已归位原目录），可顺利完成全部 5 集
        client.rename = orig_rename  # type: ignore[method-assign]
        by_obj, by_src = core_executor.list_live_executed_map(self.store)
        remaining = [t for t in tasks if t["object_id"] not in by_obj and t["source_path"] not in by_src]
        self.assertEqual(len(remaining), 3)
        res2 = core_executor.execute_core_tasks(
            self.store, remaining, self.cfg, _StubAdapter(),
            storage=core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0),
            dry_run=False, now=self.now + 100,
        )
        self.assertEqual(res2["counts"]["done"], 3)
        with self.store.read() as db:
            ledger_cnt2 = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt2, 5)


if __name__ == "__main__":
    unittest.main()
