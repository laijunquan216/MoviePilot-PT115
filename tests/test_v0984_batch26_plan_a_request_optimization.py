"""v0.9.84 第二十六批回归与压测验收：方案 A（去重查询 + 按季批查/批核验 + 跨批目录缓存）请求降幅 ~70% 与续跑不重复。"""
from __future__ import annotations

import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import sleep, time
from types import SimpleNamespace
from unittest.mock import patch

from support import load_plugin


plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_jobs = plugin_mod.core_jobs


class _CountingFakeU115Client:
    """精确统计每次 115 API 调用的仿真 U115Pan 客户端（模拟真实目录树、move、rename、list）。"""

    def __init__(self, *, fail_verify_fid: str = "") -> None:
        self.calls: dict[str, int] = {
            "get_item_strict": 0,
            "list": 0,
            "create_folder": 0,
            "move": 0,
            "rename": 0,
        }
        self._next_id = 10000
        self.dirs_by_path: dict[str, SimpleNamespace] = {
            "/": SimpleNamespace(fileid="0", path="/", name="/", type="dir"),
            "/影视资源": SimpleNamespace(fileid="100", path="/影视资源", name="影视资源", type="dir"),
            "/影视资源/电视剧": SimpleNamespace(fileid="101", path="/影视资源/电视剧", name="电视剧", type="dir"),
            "/电视剧大包": SimpleNamespace(fileid="200", path="/电视剧大包", name="电视剧大包", type="dir"),
        }
        self.dir_by_id: dict[str, str] = {v.fileid: k for k, v in self.dirs_by_path.items()}
        self.files_by_id: dict[str, SimpleNamespace] = {}
        self.fail_verify_fid = fail_verify_fid
        self.move_payloads: list[dict] = []

    def add_src_file(self, src_path: str, fid: str, pc: str) -> None:
        p = PurePosixPath(src_path)
        parent = str(p.parent)
        if parent not in self.dirs_by_path:
            self._next_id += 1
            did = str(self._next_id)
            self.dirs_by_path[parent] = SimpleNamespace(fileid=did, path=parent, name=p.parent.name, type="dir")
            self.dir_by_id[did] = parent
        parent_cid = self.dirs_by_path[parent].fileid
        self.files_by_id[fid] = SimpleNamespace(
            fileid=fid,
            name=p.name,
            pickcode=pc,
            size=1024 * 1024,
            type="file",
            parent_cid=parent_cid,
            path=src_path,
        )

    @property
    def total_calls(self) -> int:
        return sum(self.calls.values())

    def get_item_strict(self, path: Path):
        self.calls["get_item_strict"] += 1
        pstr = str(path)
        if pstr in self.dirs_by_path:
            return self.dirs_by_path[pstr]
        for f in self.files_by_id.values():
            if f.path == pstr:
                if self.fail_verify_fid and f.fileid == self.fail_verify_fid and pstr.startswith("/影视资源"):
                    return None
                return f
        return None

    def list(self, dir_item):
        self.calls["list"] += 1
        did = str(getattr(dir_item, "fileid", ""))
        dpath = self.dir_by_id.get(did, "")
        out = []
        for f in self.files_by_id.values():
            if str(PurePosixPath(f.path).parent) == dpath:
                if self.fail_verify_fid and f.fileid == self.fail_verify_fid and dpath.startswith("/影视资源"):
                    continue
                out.append(f)
        return out

    def create_folder(self, parent_item, name: str):
        self.calls["create_folder"] += 1
        p_path = self.dir_by_id.get(str(parent_item.fileid), "/")
        new_path = f"{p_path.rstrip('/')}/{name}"
        if new_path in self.dirs_by_path:
            return self.dirs_by_path[new_path]
        self._next_id += 1
        did = str(self._next_id)
        item = SimpleNamespace(fileid=did, path=new_path, name=name, type="dir")
        self.dirs_by_path[new_path] = item
        self.dir_by_id[did] = new_path
        return item

    def _request_api(self, method: str, endpoint: str, **kwargs):
        if endpoint == "/open/ufile/move":
            self.calls["move"] += 1
            data = kwargs.get("data") or {}
            self.move_payloads.append(dict(data))
            raw_fids = str(data.get("file_ids") or "")
            fids = [x.strip() for x in raw_fids.split(",") if x.strip()]
            to_cid = str(data.get("to_cid"))
            dest_path = self.dir_by_id.get(to_cid)
            if not fids or not dest_path:
                return {"state": False}
            for fid in fids:
                f = self.files_by_id.get(fid)
                if not f:
                    return {"state": False}
                f.parent_cid = to_cid
                f.path = f"{dest_path.rstrip('/')}/{f.name}"
            return {"state": True}
        return {"state": False}

    def rename(self, file_item, new_name: str) -> bool:
        self.calls["rename"] += 1
        f = self.files_by_id.get(str(file_item.fileid))
        if not f:
            return False
        parent = str(PurePosixPath(f.path).parent)
        f.name = new_name
        f.path = f"{parent.rstrip('/')}/{new_name}"
        return True


class _StubAdapter:
    def scrape_strm(self, strm_path: str, payload: dict) -> dict:
        return {"scraped": True}


def _make_season_tasks(client: _CountingFakeU115Client, *, shows: int, eps_per_show: int) -> list[dict]:
    tasks: list[dict] = []
    fid_seq = 500000
    for s in range(1, shows + 1):
        for e in range(1, eps_per_show + 1):
            fid_seq += 1
            fid = str(fid_seq)
            pc = f"pc{fid}"
            src = f"/电视剧大包/剧集{s}/Season 1/Show{s}.S01E{e:02d}.2160p.mkv"
            dst = f"/影视资源/电视剧/剧集{s} (2025)/Season 1/剧集{s} - S01E{e:02d} - 第 {e} 集.mkv"
            client.add_src_file(src, fid, pc)
            tasks.append({
                "object_id": fid,
                "provider_id": fid,
                "pickcode": pc,
                "work_key": f"tv:{40000 + s}:S01E{e:02d}",
                "media_type": "tv",
                "tmdb_id": str(40000 + s),
                "title": f"剧集{s}",
                "year": 2025,
                "season": 1,
                "episode": e,
                "decision": "ADD",
                "executed": False,
                "manual_eligible": True,
                "probe_verified": True,
                "source_path": src,
                "target": {"target_path": dst},
                "size": 1024 * 1024,
            })
    return tasks


class Batch26PlanARequestOptimizationTests(unittest.TestCase):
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

    def test_1_plan_a_reduces_115_requests_by_around_70_percent_across_batches(self) -> None:
        """验收：10 部 × 40 集（400 项，分 4 批 × 100 项）跨批复用缓存 + 按季批查/批核验，每项 115 请求从 7+ 次降至 <=2.3 次（降幅 ~70%），写接口仍为单文件 move+rename。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=10, eps_per_show=40)
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        adapter = _StubAdapter()

        total_done = 0
        for start in range(0, len(tasks), 100):
            res = core_executor.execute_core_tasks(
                self.store,
                tasks[start:start + 100],
                self.cfg,
                adapter,
                storage=storage,
                dry_run=False,
                now=self.now,
            )
            self.assertEqual(res["counts"]["failed"], 0)
            total_done += res["counts"]["done"]

        self.assertEqual(total_done, 400)
        per_item = client.total_calls / 400.0
        # 方案 A+B 后每项应 <= 1.25 次（降幅 > 82%）
        self.assertLessEqual(per_item, 1.25, f"calls={client.calls}, per_item={per_item:.2f}")
        # 方案 B 批量移动：400 集仅需 ~12 次批量 move，逐集重命名仍为 400 次
        self.assertLessEqual(client.calls["move"], 20)
        self.assertEqual(client.calls["rename"], 400)

        # 台账全部写入 400 条
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt, 400)

    def test_2_resume_after_partial_run_skips_completed_items_with_zero_requests(self) -> None:
        """验收：已执行完成的 40 项在暂停后再次全选续跑时，靠台账/执行记录直接跳过不重复执行，仅执行剩余 40 项。"""
        resume_root = self.root / "resume_inst"
        resume_root.mkdir(parents=True, exist_ok=True)
        instance = plugin_mod.PT115Orchestrator()
        instance.get_data_path = lambda: resume_root  # type: ignore[method-assign]
        instance.get_state = lambda: True  # type: ignore[method-assign]
        self.addCleanup(instance.stop_service)

        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=2, eps_per_show=40)
        with instance._writable_store() as st:
            core_config.save_core_config(st, {
                "u115_storage": "u115-test",
                "u115_library_roots": ["/影视资源"],
                "u115_package_roots": ["/电视剧大包"],
                "local_strm_root": str(self.root / "strm"),
                "priority_rule_group": "默认规则",
                "real_115_write_enabled": True,
            })
            scr_job = core_jobs.create_job(st, "package_screen", now=self.now)
            core_jobs.finish_job(
                st,
                scr_job["job_id"],
                status="done",
                phase="done",
                progress={"processed_files": 80, "total_files": 80},
                result={"summary": {"total": 80, "add": 80, "upgrade": 0, "executed": 0, "keep_in_package": 0}, "items": tasks},
                now=self.now + 100,
            )
            # 先执行前 40 项（第 1 部剧）
            storage1 = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
            res1 = core_executor.execute_core_tasks(
                st, tasks[:40], self.cfg, _StubAdapter(), storage=storage1, dry_run=False, now=self.now + 200,
            )
            self.assertEqual(res1["counts"]["done"], 40)

        moves_after_first = client.calls["move"]
        self.assertLessEqual(moves_after_first, 2)
        self.assertEqual(client.calls["rename"], 40)

        # 续跑：全选 PENDING（共 80 项），自动跳过已执行的 40 项，仅执行剩余 40 项
        with patch.object(core_executor.MPStorageAdapter, "_get_client", return_value=client), \
             patch.object(core_executor.MPStorageAdapter, "_pace", return_value=None), \
             patch.object(plugin_mod.core_mp_adapter, "MPNativeAdapter", return_value=_StubAdapter()), \
             patch.object(core_executor, "_PRE_EXEC_PROBE_HOOK", None), \
             patch.object(instance, "_sync_latest_screen_job", return_value=None):
            job2 = instance.run_core_execute({
                "select_all_filter": {"job_id": scr_job["job_id"], "view": "PENDING"},
                "live": True,
                "dry_run": False,
                "batch_size": 100,
            })
            for _ in range(100):
                rs = instance._read_store()
                st_job = core_jobs.get_job(rs, job2["job_id"]) if rs else None
                if st_job and st_job.get("status") != "running":
                    break
                sleep(0.05)
            self.assertEqual(st_job["status"], "done", st_job.get("error"))
            self.assertEqual(st_job["result"]["skipped_executed_count"], 40)
            self.assertEqual(st_job["result"]["counts"]["done"], 40)
        # 续跑仅多执行了剩余 40 项（已完成的 40 项零重复请求）
        self.assertEqual(client.calls["rename"], 80)

    def test_3_batch_verify_failure_rolls_back_only_failed_episode(self) -> None:
        """验收：同季批量核验若单集核验失败，仅对该单集补偿回滚，其余分集正常落账本与 STRM。"""
        client = _CountingFakeU115Client(fail_verify_fid="500003")
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res = core_executor.execute_core_tasks(
                self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
            )
        self.assertEqual(res["counts"]["done"], 4)
        self.assertEqual(res["counts"]["failed"], 1)
        self.assertEqual(res["counts"]["rolled_back"], 1)
        by_oid = {s["object_id"]: s["status"] for s in res["steps"]}
        self.assertEqual(by_oid["500003"], "rolled_back")
        for ok_oid in ("500001", "500002", "500004", "500005"):
            self.assertEqual(by_oid[ok_oid], "done")

    def test_4_verify_batch_list_exception_falls_back_to_per_item_verify_and_finalizes_all(self) -> None:
        """v0.9.85 复核修复：U115Pan.list 在批量核验抛 FileNotFoundError 时，整季降级逐项 _verify_moved_target 收尾，台账与 STRM 完整不丢。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)
        orig_list = client.list

        def _list_raises_on_dst(dir_item):
            dpath = client.dir_by_id.get(str(getattr(dir_item, "fileid", "")), "")
            if dpath.startswith("/影视资源"):
                raise FileNotFoundError(f"115 list failed: {dpath}")
            return orig_list(dir_item)

        client.list = _list_raises_on_dst  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
        )
        self.assertEqual(res["counts"]["done"], 5)
        self.assertEqual(res["counts"]["failed"], 0)
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
            dangling_moved = int(
                db.execute("SELECT COUNT(*) FROM core_execution_steps WHERE status='moved'").fetchone()[0]
            )
        self.assertEqual(ledger_cnt, 5)
        self.assertEqual(dangling_moved, 0)
        for step in res["steps"]:
            self.assertEqual(step["status"], "done")
            self.assertTrue(Path(step["strm_path"]).is_file())

    def test_5_prefetch_list_exception_degrades_to_single_item_path_and_succeeds(self) -> None:
        """v0.9.85 复核修复：prefetch_src_dir/prefetch_dst_dir 的 list 抛 FileNotFoundError 时静默降级走逐项旧路径，整季全部成功。"""
        client = _CountingFakeU115Client()
        tasks = _make_season_tasks(client, shows=1, eps_per_show=5)

        def _always_fail_list(_dir_item):
            raise FileNotFoundError("115 list unavailable")

        client.list = _always_fail_list  # type: ignore[method-assign]
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
        )
        self.assertEqual(res["counts"]["done"], 5)
        self.assertEqual(res["counts"]["failed"], 0)
        with self.store.read() as db:
            ledger_cnt = int(db.execute("SELECT COUNT(*) FROM core_library_ledger").fetchone()[0])
        self.assertEqual(ledger_cnt, 5)


if __name__ == "__main__":
    unittest.main()
