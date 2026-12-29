"""v0.9.94 第三十二批回归测试：
A.1 目标文件名 NFC+大小写碰撞预检（标 blocked 不移入）；
A.2 prefetch_dst_dir 失败退避重试与仍失败暂缓阻断；
A.3/A.4 改名捕获真实 115 错误码+短重试+重名标 blocked+双路 app.log.logger；
B.5 _compensate_move 2 次退避重试 + 身份核验异常重试；
C.6 Store 线程内连接复用与干净关闭；
C.7 O(1) 增量筛选同步与全量聚合 100% 精确等价；
C.8/C.9 批末耗时分解字典与有界缓存。
"""
from __future__ import annotations

import json
import sys
import types
import unicodedata
import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import patch

from support import load_plugin


plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_executor = plugin_mod.core_executor
core_jobs = plugin_mod.core_jobs
core_ledger = plugin_mod.core_ledger
core_probe = plugin_mod.core_probe


class _RealisticU115Client:
    """模拟真实 MoviePilot U115Pan（含 accepted_codes 参数、真实业务码返回与可注入瞬时故障）。"""

    def __init__(self) -> None:
        self._next_id = 10000
        self.dirs_by_path: dict[str, SimpleNamespace] = {
            "/": SimpleNamespace(fileid="0", path="/", name="/", type="dir"),
            "/影视资源": SimpleNamespace(fileid="100", path="/影视资源", name="影视资源", type="dir"),
            "/电视剧大包": SimpleNamespace(fileid="200", path="/电视剧大包", name="电视剧大包", type="dir"),
        }
        self.dir_by_id: dict[str, str] = {"0": "/", "100": "/影视资源", "200": "/电视剧大包"}
        self.files_by_id: dict[str, SimpleNamespace] = {}
        self.move_calls = 0
        self.move_back_calls = 0
        self.rename_calls = 0
        self.list_calls = 0
        self.get_item_calls = 0
        # 可注入钩子
        self.on_list = None
        self.on_rename = None
        self.on_move_back = None
        self.on_get_item = None

    def ensure_dir_path(self, dir_path: str) -> SimpleNamespace:
        cur = PurePosixPath("/")
        for part in PurePosixPath(dir_path).parts[1:]:
            cur = cur / part
            ps = str(cur)
            if ps not in self.dirs_by_path:
                self._next_id += 1
                did = str(self._next_id)
                item = SimpleNamespace(fileid=did, path=ps, name=part, type="dir")
                self.dirs_by_path[ps] = item
                self.dir_by_id[did] = ps
        return self.dirs_by_path[dir_path]

    def add_file(self, full_path: str, fid: str, pc: str = "") -> SimpleNamespace:
        p = PurePosixPath(full_path)
        parent_item = self.ensure_dir_path(str(p.parent))
        item = SimpleNamespace(
            fileid=str(fid),
            path=full_path,
            name=p.name,
            pickcode=pc or f"pc{fid}",
            size=1024,
            type="file",
            parent_cid=parent_item.fileid,
        )
        self.files_by_id[str(fid)] = item
        return item

    def get_item_strict(self, path: Path):
        self.get_item_calls += 1
        ps = path.as_posix()
        if callable(self.on_get_item):
            res = self.on_get_item(ps, self.get_item_calls)
            if res is not None:
                return res
        if ps in self.dirs_by_path:
            return self.dirs_by_path[ps]
        for f in self.files_by_id.values():
            if f.path == ps:
                return f
        return None

    def create_folder(self, parent_item, name: str):
        p_path = self.dir_by_id.get(str(parent_item.fileid), "/")
        return self.ensure_dir_path(f"{p_path.rstrip('/')}/{name}")

    def list(self, dir_item):
        self.list_calls += 1
        dpath = self.dir_by_id.get(str(getattr(dir_item, "fileid", "")), "")
        if callable(self.on_list):
            custom = self.on_list(dpath, self.list_calls)
            if custom is not None:
                return custom
        did = str(getattr(dir_item, "fileid", ""))
        return [f for f in self.files_by_id.values() if str(f.parent_cid) == did]

    def _request_api(self, method: str, endpoint: str, result_key=None, *, accepted_codes=(0,), **kwargs):
        data = kwargs.get("data") or {}
        if endpoint == "/open/ufile/move":
            fids = [x.strip() for x in str(data.get("file_ids") or "").split(",") if x.strip()]
            to_cid = str(data.get("to_cid") or "")
            dest_path = self.dir_by_id.get(to_cid)
            is_back = bool(dest_path and dest_path.startswith("/电视剧大包"))
            if is_back:
                self.move_back_calls += 1
                if callable(self.on_move_back):
                    custom = self.on_move_back(fids, to_cid, self.move_back_calls)
                    if custom is not None:
                        return custom
            else:
                self.move_calls += 1
            if not fids or not dest_path:
                return {"state": False, "code": 400001, "message": "无效目标目录"}
            for fid in fids:
                f = self.files_by_id.get(fid)
                if not f:
                    return {"state": False, "code": 20004, "message": "文件不存在"}
                f.parent_cid = to_cid
                f.path = f"{dest_path.rstrip('/')}/{f.name}"
            return {"state": True, "code": 0, "message": ""}

        if endpoint == "/open/ufile/update":
            self.rename_calls += 1
            fid = str(data.get("file_id") or "")
            new_name = str(data.get("file_name") or "")
            if callable(self.on_rename):
                custom = self.on_rename(fid, new_name, self.rename_calls)
                if custom is not None:
                    return custom
            f = self.files_by_id.get(fid)
            if not f:
                return {"state": False, "code": 20004, "message": "文件不存在"}
            parent = str(PurePosixPath(f.path).parent)
            f.name = new_name
            f.path = f"{parent.rstrip('/')}/{new_name}"
            return {"state": True, "code": 0, "message": ""}

        return {"state": False, "code": 50000, "message": f"unsupported:{endpoint}"}

    def rename(self, file_item, new_name: str) -> bool:
        resp = self._request_api(
            "POST",
            "/open/ufile/update",
            accepted_codes=(0,),
            data={"file_id": int(file_item.fileid), "file_name": new_name},
        )
        return bool(isinstance(resp, dict) and resp.get("state"))


class _StubAdapter:
    def scrape_strm(self, strm_path: str, payload: dict) -> dict:
        return {"scraped": True}


def _make_task(fid: str, src: str, dst: str, *, show_id: int = 70001, ep: int = 1) -> dict:
    return {
        "object_id": fid,
        "provider_id": fid,
        "pickcode": f"pc{fid}",
        "work_key": f"tv:{show_id}:S01E{ep:02d}",
        "media_type": "tv",
        "tmdb_id": str(show_id),
        "title": "测试剧集",
        "year": 2025,
        "season": 1,
        "episode": ep,
        "decision": "ADD",
        "executed": False,
        "manual_eligible": True,
        "probe_verified": True,
        "source_path": src,
        "target": {"target_path": dst},
        "size": 1024,
    }


class Batch32HardeningAndPerfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin_mod.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.cfg = core_config.CoreLoopConfig(
            u115_storage="u115-test",
            u115_library_roots=["/影视资源"],
            local_strm_root=str(self.root / "strm"),
            strm_helper_origin="http://127.0.0.1:8000",
            priority_rule_group="默认规则",
            real_115_write_enabled=True,
        )
        self.now = int(time() * 1000)

    def test_a1_batch_move_target_name_collision_with_case_and_unicode_nfc(self) -> None:
        """A.1：目标目录存在大小写或 Unicode NFD/NFC 等价同名目标文件、或同批目标重名时，直接标 blocked 留在大包且 0 移动。"""
        client = _RealisticU115Client()
        dst_dir = "/影视资源/电视剧/国产剧/天下第一 (2005)/Season 1"
        # 目标目录预先存在：E01 为大写扩展名/字母变体，E02 为 Unicode NFD 变体（Cafe\u0301 vs Café）
        client.add_file(f"{dst_dir}/天下第一 - S01E01 - 第 1 集 - 2160P.H265.MP4", "99001")
        nfd_name = unicodedata.normalize("NFD", "Café - S01E02 - 2160p.mp4")
        nfc_name = unicodedata.normalize("NFC", "Café - S01E02 - 2160p.mp4")
        client.add_file(f"{dst_dir}/{nfd_name}", "99002")

        src_dir = "/电视剧大包/天下第一 (2005)/Season 1"
        client.add_file(f"{src_dir}/ep1.mp4", "60001")
        client.add_file(f"{src_dir}/ep2.mp4", "60002")
        client.add_file(f"{src_dir}/ep3_a.mp4", "60003")
        client.add_file(f"{src_dir}/ep3_b.mp4", "60004")  # 同批与 ep3_a 撞目标名
        client.add_file(f"{src_dir}/ep4.mp4", "60005")    # 正常集

        tasks = [
            _make_task("60001", f"{src_dir}/ep1.mp4", f"{dst_dir}/天下第一 - S01E01 - 第 1 集 - 2160p.H265.mp4", ep=1),
            _make_task("60002", f"{src_dir}/ep2.mp4", f"{dst_dir}/{nfc_name}", ep=2),
            _make_task("60003", f"{src_dir}/ep3_a.mp4", f"{dst_dir}/天下第一 - S01E03 - 2160p.mp4", ep=3),
            _make_task("60004", f"{src_dir}/ep3_b.mp4", f"{dst_dir}/天下第一 - S01E03 - 2160p.mp4", ep=3),
            _make_task("60005", f"{src_dir}/ep4.mp4", f"{dst_dir}/天下第一 - S01E04 - 2160p.mp4", ep=4),
        ]

        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res = core_executor.execute_core_tasks(
                self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
            )

        by_oid = {s["object_id"]: s for s in res["steps"]}
        # 碰撞的 3 项直接 blocked，未移出大包
        for blk_oid in ("60001", "60002", "60004"):
            self.assertEqual(by_oid[blk_oid]["status"], "blocked", by_oid[blk_oid])
            self.assertTrue(client.files_by_id[blk_oid].path.startswith(src_dir))
        # 正常 2 项（ep3_a 与 ep4）通过 1 次批量移动成功入库
        self.assertEqual(by_oid["60003"]["status"], "done")
        self.assertEqual(by_oid["60005"]["status"], "done")
        self.assertEqual(res["counts"]["rolled_back"], 0)
        self.assertEqual(res["counts"]["blocked"], 3)
        self.assertEqual(client.move_calls, 1)
        self.assertEqual(client.rename_calls, 2)

    def test_a2_prefetch_dst_dir_retries_and_blocks_on_persistent_failure(self) -> None:
        """A.2：已存在目标目录 list 失败时先重试 2 次；仍失败时整季标 blocked 暂缓移动（0 移动），重试恢复时正常执行。"""
        # 场景 1：持久失败 → 3 次尝试后整季 blocked，0 次移动
        c1 = _RealisticU115Client()
        dst_dir = "/影视资源/电视剧/国产剧/以家人之名 (2020)/Season 1"
        c1.ensure_dir_path(dst_dir)
        src_dir = "/电视剧大包/以家人之名 (2020)/Season 1"
        tasks1 = []
        for ep in range(1, 4):
            fid = str(61000 + ep)
            src = f"{src_dir}/S01E{ep:02d}.mp4"
            dst = f"{dst_dir}/以家人之名 - S01E{ep:02d}.mp4"
            c1.add_file(src, fid)
            tasks1.append(_make_task(fid, src, dst, ep=ep))

        dst_list_attempts = {"n": 0}

        def _always_fail_dst_list(dpath, _n):
            if dpath == dst_dir:
                dst_list_attempts["n"] += 1
                raise FileNotFoundError("115 目标目录 list 失败")
            return None

        c1.on_list = _always_fail_dst_list
        s1 = core_executor.MPStorageAdapter("u115-test", client=c1, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res1 = core_executor.execute_core_tasks(
                self.store, tasks1, self.cfg, _StubAdapter(), storage=s1, dry_run=False, now=self.now,
            )
        self.assertEqual(dst_list_attempts["n"], 3)
        self.assertEqual(res1["counts"]["blocked"], 3)
        self.assertEqual(res1["counts"]["rolled_back"], 0)
        self.assertEqual(c1.move_calls, 0)

        # 场景 2：前 2 次失败、第 3 次成功 → 正常批移入库
        c2 = _RealisticU115Client()
        c2.ensure_dir_path(dst_dir)
        tasks2 = []
        for ep in range(1, 4):
            fid = str(62000 + ep)
            src = f"{src_dir}/S01E{ep:02d}.mp4"
            dst = f"{dst_dir}/以家人之名 - S01E{ep:02d}.mp4"
            c2.add_file(src, fid)
            tasks2.append(_make_task(fid, src, dst, show_id=70002, ep=ep))

        flaky_attempts = {"n": 0}

        def _flaky_dst_list(dpath, _n):
            if dpath == dst_dir:
                flaky_attempts["n"] += 1
                if flaky_attempts["n"] <= 2:
                    raise FileNotFoundError("115 transient list error")
            return None

        c2.on_list = _flaky_dst_list
        s2 = core_executor.MPStorageAdapter("u115-test", client=c2, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res2 = core_executor.execute_core_tasks(
                self.store, tasks2, self.cfg, _StubAdapter(), storage=s2, dry_run=False, now=self.now,
            )
        self.assertEqual(res2["counts"]["done"], 3)
        self.assertEqual(res2["counts"]["blocked"], 0)
        self.assertEqual(c2.move_calls, 1)

    def test_a3_a4_rename_error_capture_retry_conflict_classification_and_mp_logger(self) -> None:
        """A.3/A.4：改名失败短重试 1 次、保留真实 115 code/message、重名类标 blocked、关键日志同步写入 app.log.logger。"""
        client = _RealisticU115Client()
        src_dir = "/电视剧大包/测试剧/Season 1"
        dst_dir = "/影视资源/电视剧/国产剧/测试剧 (2025)/Season 1"
        # 3 集分别验证：63001 首次瞬时失败重试成功；63002 确定性重名冲突标 blocked；63003 非重名业务错误标 rolled_back 且保留原话
        tasks = []
        for ep in range(1, 4):
            fid = str(63000 + ep)
            src = f"{src_dir}/S01E{ep:02d}.mp4"
            dst = f"{dst_dir}/测试剧 - S01E{ep:02d}.mp4"
            client.add_file(src, fid)
            tasks.append(_make_task(fid, src, dst, show_id=70003, ep=ep))

        per_fid_attempts: dict[str, int] = {}

        def _custom_rename(fid, new_name, _total):
            per_fid_attempts[fid] = per_fid_attempts.get(fid, 0) + 1
            if fid == "63001" and per_fid_attempts[fid] == 1:
                return {"state": False, "code": 50001, "message": "服务瞬时繁忙"}
            if fid == "63002":
                return {"state": False, "code": 400008, "message": "目标文件名已存在"}
            if fid == "63003":
                return {"state": False, "code": 990001, "message": "文件名包含违禁词"}
            return None

        client.on_rename = _custom_rename
        captured_mp_logs: list[str] = []
        fake_app_log = types.ModuleType("app.log")
        fake_app_log.logger = SimpleNamespace(
            info=lambda m: captured_mp_logs.append(f"INFO:{m}"),
            warning=lambda m: captured_mp_logs.append(f"WARN:{m}"),
            error=lambda m: captured_mp_logs.append(f"ERR:{m}"),
        )
        fake_app = types.ModuleType("app")
        fake_app.log = fake_app_log

        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        with patch.dict(sys.modules, {"app": fake_app, "app.log": fake_app_log}), \
             patch.object(core_executor, "sleep", return_value=None):
            res = core_executor.execute_core_tasks(
                self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
            )

        by_oid = {s["object_id"]: s for s in res["steps"]}
        self.assertEqual(by_oid["63001"]["status"], "done")
        self.assertEqual(per_fid_attempts["63001"], 2)

        self.assertEqual(by_oid["63002"]["status"], "blocked")
        self.assertIn("code=400008", by_oid["63002"]["error"])
        self.assertIn("目标文件名已存在", by_oid["63002"]["error"])
        self.assertIn("moved_back", by_oid["63002"]["error"])
        self.assertEqual(per_fid_attempts["63002"], 2)

        self.assertEqual(by_oid["63003"]["status"], "rolled_back")
        self.assertIn("code=990001", by_oid["63003"]["error"])
        self.assertIn("文件名包含违禁词", by_oid["63003"]["error"])
        self.assertIn("moved_back", by_oid["63003"]["error"])
        self.assertEqual(per_fid_attempts["63003"], 2)

        # 验证 app.log.logger 收到批末耗时与改名失败原话
        joined_logs = "\n".join(captured_mp_logs)
        self.assertIn("PT115 批次执行完成", joined_logs)
        self.assertIn("code=990001", joined_logs)
        self.assertIn("code=400008", joined_logs)

    def test_b5_compensate_move_back_retries_and_verify_exception_retries(self) -> None:
        """B.5：移回失败退避重试 2 次成功避免 move_back_failed；核验遇 StorageQueryError 先退避重试再判失败。"""
        # 1) _compensate_move 前 2 次失败、第 3 次成功
        c1 = _RealisticU115Client()
        src_dir = "/电视剧大包/神雕侠侣/Season 1"
        dst_dir = "/影视资源/电视剧/国产剧/神雕侠侣 (1995)/Season 1"
        c1.add_file(f"{src_dir}/S01E01.mp4", "64001")
        c1.add_file(f"{src_dir}/S01E02.mp4", "64002")
        tasks1 = [
            _make_task("64001", f"{src_dir}/S01E01.mp4", f"{dst_dir}/神雕侠侣 - S01E01.mp4", show_id=70004, ep=1),
            _make_task("64002", f"{src_dir}/S01E02.mp4", f"{dst_dir}/神雕侠侣 - S01E02.mp4", show_id=70004, ep=2),
        ]
        c1.on_rename = lambda fid, _n, _c: {"state": False, "code": 50002, "message": "内部错误"} if fid == "64001" else None
        c1.on_move_back = lambda _fids, _cid, n: {"state": False, "code": 50003, "message": "瞬时抖动"} if n <= 2 else None

        s1 = core_executor.MPStorageAdapter("u115-test", client=c1, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res1 = core_executor.execute_core_tasks(
                self.store, tasks1, self.cfg, _StubAdapter(), storage=s1, dry_run=False, now=self.now,
            )
        by_oid1 = {s["object_id"]: s for s in res1["steps"]}
        self.assertEqual(by_oid1["64001"]["status"], "rolled_back")
        self.assertIn("moved_back", by_oid1["64001"]["error"])
        self.assertNotIn("move_back_failed", by_oid1["64001"]["error"])
        self.assertEqual(c1.move_back_calls, 3)
        self.assertTrue(c1.files_by_id["64001"].path.startswith(src_dir))
        self.assertEqual(by_oid1["64002"]["status"], "done")

        # 2) verify_moved_batch 的 list 异常 + _verify_moved_target 的 get_item_strict 前 2 次抛异常、第 3 次成功
        c2 = _RealisticU115Client()
        c2.add_file(f"{src_dir}/S01E03.mp4", "64003")
        c2.add_file(f"{src_dir}/S01E04.mp4", "64004")
        tasks2 = [
            _make_task("64003", f"{src_dir}/S01E03.mp4", f"{dst_dir}/神雕侠侣 - S01E03.mp4", show_id=70005, ep=3),
            _make_task("64004", f"{src_dir}/S01E04.mp4", f"{dst_dir}/神雕侠侣 - S01E04.mp4", show_id=70005, ep=4),
        ]
        # 模拟核验阶段 list 抛异常，且单文件 get_item_strict 对 E03 前 2 次抛「无法确认文件状态」、第 3 次成功
        verify_err_counts = {"e03": 0}

        def _flaky_list(dpath, _n):
            if dpath == dst_dir and c2.rename_calls >= 2:
                raise FileNotFoundError("115 检索出错")
            return None

        def _flaky_get_item(ps, _n):
            if ps.endswith("神雕侠侣 - S01E03.mp4"):
                verify_err_counts["e03"] += 1
                if verify_err_counts["e03"] <= 2:
                    raise RuntimeError("【115】无法确认文件状态（请求失败或接口错误）")
            return None

        c2.on_list = _flaky_list
        c2.on_get_item = _flaky_get_item
        s2 = core_executor.MPStorageAdapter("u115-test", client=c2, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res2 = core_executor.execute_core_tasks(
                self.store, tasks2, self.cfg, _StubAdapter(), storage=s2, dry_run=False, now=self.now,
            )
        self.assertEqual(res2["counts"]["done"], 2)
        self.assertEqual(res2["counts"]["rolled_back"], 0)
        self.assertEqual(verify_err_counts["e03"], 3)

    def test_c6_store_connection_pooling_and_clean_stop(self) -> None:
        """C.6：Store 线程内复用长连接、WAL 下使用 synchronous=NORMAL、嵌套读安全、stop() 彻底关闭连接。"""
        with self.store.read() as db1:
            id1 = id(db1)
            # 嵌套读自动回退短连接不冲突
            with self.store.read() as db_nested:
                self.assertNotEqual(id(db_nested), id1)
                self.assertEqual(db_nested.execute("SELECT 1").fetchone()[0], 1)
        with self.store.read() as db2:
            self.assertEqual(id(db2), id1)

        with self.store.write() as w1:
            wid1 = id(w1)
            sync_mode = int(w1.execute("PRAGMA synchronous").fetchone()[0])
            self.assertEqual(sync_mode, 1)  # NORMAL == 1
        with self.store.write() as w2:
            self.assertEqual(id(w2), wid1)

        self.assertEqual(len(self.store._pooled_conns), 2)
        self.store.stop()
        self.assertEqual(len(self.store._pooled_conns), 0)
        # 重新启动供 tearDown 清理
        self.store.start()

    def test_c7_o1_incremental_screen_sync_exact_equivalence_and_speed(self) -> None:
        """C.7：O(1) 索引增量同步与全表聚合 SQL 在所有文件数/部数/keep/probe 计数上 100% 精确一致，且万行下毫秒级完成。"""
        job = core_jobs.create_job(self.store, "package_screen")
        jid = job["job_id"]
        # 构造混合样本：3 部剧集（含 ADD/UPGRADE/KEEP）、2 部电影、1 项未识别 + 10,000 行背景噪声
        rows = []
        order = 0

        def _add_row(oid, wk, mt, dec, ex, kc, pr, pv):
            nonlocal order
            ij = json.dumps({
                "object_id": oid, "work_key": wk, "media_type": mt,
                "decision": dec, "executed": bool(ex), "keep_reason_code": kc,
            })
            rows.append((jid, order, oid, f"/pkg/{oid}.mkv", wk, mt, oid, dec, ex, kc, pr, pv, 0, oid, ij))
            order += 1

        # TV1: 3 集全 ADD（其中 1 集 probe_verified=0）
        _add_row("tv1_e1", "tv:101:S01E01", "tv", "ADD", 0, "", 1, 1)
        _add_row("tv1_e2", "tv:101:S01E02", "tv", "ADD", 0, "", 1, 0)
        _add_row("tv1_e3", "tv:101:S01E03", "tv", "ADD", 0, "", 1, 1)
        # TV2: 1 集 ADD + 1 集 UPGRADE + 1 集 KEEP(missing_unmatched, probed=0)
        _add_row("tv2_e1", "tv:102:S01E01", "tv", "ADD", 0, "", 1, 1)
        _add_row("tv2_e2", "tv:102:S01E02", "tv", "UPGRADE", 0, "", 1, 1)
        _add_row("tv2_e3", "tv:102:S01E03", "tv", "KEEP_IN_PACKAGE", 0, "missing_unmatched", 0, 1)
        # Movie1 ADD, Movie2 KEEP(not_better)
        _add_row("mov1", "movie:201", "movie", "ADD", 0, "", 1, 1)
        _add_row("mov2", "movie:202", "movie", "KEEP_IN_PACKAGE", 0, "not_better_than_library", 1, 1)
        # 未识别 1 项
        _add_row("unrec1", "", "movie", "KEEP_IN_PACKAGE", 0, "unrecognized_or_excluded", 0, 1)
        # 10,000 行背景剧集，测试 O(1) 速度
        for i in range(10_000):
            s = i // 40
            e = (i % 40) + 1
            _add_row(f"bg_{i}", f"tv:{50000+s}:S01E{e:02d}", "tv", "ADD", 0, "", 1, 1)

        with self.store.write() as db:
            core_jobs._ensure_jobs_ddl(db, self.store)
            db.executemany("INSERT INTO core_screen_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.execute(
                "UPDATE core_jobs SET status='done', result_json=? WHERE job_id=?",
                (json.dumps({"items_materialized": True, "summary": {}, "keep_filter_counts": {}, "probe_counts": {}}), jid),
            )

        def _full_sql_ground_truth() -> dict:
            work_id_expr = """(
                CASE
                  WHEN work_key = '' THEN NULL
                  WHEN media_type = 'tv' AND work_key LIKE 'tv:%' AND instr(substr(work_key, 4), ':') > 0
                    THEN substr(work_key, 1, instr(substr(work_key, 4), ':') + 2)
                  ELSE work_key
                END
            )"""
            with self.store.read() as db:
                a = db.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN executed=1 THEN 1 ELSE 0 END) AS executed,
                        SUM(CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END) AS add_c,
                        SUM(CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END) AS upgrade,
                        SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END) AS keep_in_package,
                        SUM(CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') AND probe_verified=0 THEN 1 ELSE 0 END) AS pending_verify,
                        SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' THEN 1 ELSE 0 END) AS keep_missing_no_rule,
                        SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=0 THEN 1 ELSE 0 END) AS unprobed_missing,
                        SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='not_better_than_library' THEN 1 ELSE 0 END) AS keep_not_better,
                        COUNT(DISTINCT {work_id_expr}) AS total_works,
                        COUNT(DISTINCT CASE WHEN executed=1 THEN {work_id_expr} END) AS executed_works,
                        COUNT(DISTINCT CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN {work_id_expr} END) AS pending_works,
                        COUNT(DISTINCT CASE WHEN executed=0 AND decision='ADD' THEN {work_id_expr} END) AS add_works,
                        COUNT(DISTINCT CASE WHEN executed=0 AND decision='UPGRADE' THEN {work_id_expr} END) AS upgrade_works,
                        COUNT(DISTINCT CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN {work_id_expr} END) AS keep_works
                    FROM core_screen_items WHERE job_id=?
                    """,
                    (jid,),
                ).fetchone()
            return dict(a)

        def _assert_matches_ground_truth():
            j = core_jobs.get_job(self.store, jid, include_items=False)
            sm = j["result"]["summary"]
            gt = _full_sql_ground_truth()
            self.assertEqual(sm["total"], gt["total"])
            self.assertEqual(sm["executed"], gt["executed"])
            self.assertEqual(sm["add"], gt["add_c"])
            self.assertEqual(sm["upgrade"], gt["upgrade"])
            self.assertEqual(sm["keep_in_package"], gt["keep_in_package"])
            self.assertEqual(sm["pending_verify"], gt["pending_verify"])
            self.assertEqual(sm["keep_missing_no_rule"], gt["keep_missing_no_rule"])
            self.assertEqual(sm["keep_not_better"], gt["keep_not_better"])
            self.assertEqual(sm["total_works"], gt["total_works"])
            self.assertEqual(sm["executed_works"], gt["executed_works"])
            self.assertEqual(sm["pending_works"], gt["pending_works"])
            self.assertEqual(sm["add_works"], gt["add_works"])
            self.assertEqual(sm["upgrade_works"], gt["upgrade_works"])
            self.assertEqual(sm["keep_works"], gt["keep_works"])
            self.assertEqual(j["result"]["keep_filter_counts"]["KEEP_MISSING_UNPROBED"], gt["unprobed_missing"])

        # 批次 1（建立基线）：执行 tv1_e1（TV1 部分完成）
        core_jobs.mark_screen_items_executed_incremental(
            self.store, [{"object_id": "tv1_e1", "status": "done"}], run_id="r1", job_id=jid,
        )
        _assert_matches_ground_truth()

        # 批次 2（走 O(1) 路径）：完成 TV1 剩余 2 集 + TV2 的 ADD/UPGRADE/KEEP + mov1 + 重复 tv1_e1（幂等）
        t0 = monotonic()
        core_jobs.mark_screen_items_executed_incremental(
            self.store,
            [
                {"object_id": "tv1_e1", "status": "done"},  # 已执行幂等重放
                {"object_id": "tv1_e2", "status": "done"},
                {"object_id": "tv1_e3", "status": "done"},
                {"object_id": "tv2_e1", "status": "done"},
                {"object_id": "tv2_e2", "status": "done"},
                {"object_id": "tv2_e3", "status": "done"},
                {"object_id": "mov1", "status": "done"},
            ],
            run_id="r2",
            job_id=jid,
        )
        elapsed = monotonic() - t0
        _assert_matches_ground_truth()
        self.assertLess(elapsed, 0.2, f"O(1) 增量筛选同步耗时过高: {elapsed:.3f}s")

    def test_c8_c9_timing_breakdown_and_bounded_caches(self) -> None:
        """C.8/C.9：返回完整分项耗时字典且缓存受上限约束不无限增长。"""
        client = _RealisticU115Client()
        src_dir = "/电视剧大包/短剧/Season 1"
        dst_dir = "/影视资源/电视剧/国产剧/短剧 (2025)/Season 1"
        tasks = []
        for ep in range(1, 3):
            fid = str(65000 + ep)
            src = f"{src_dir}/S01E{ep:02d}.mp4"
            dst = f"{dst_dir}/短剧 - S01E{ep:02d}.mp4"
            client.add_file(src, fid)
            tasks.append(_make_task(fid, src, dst, show_id=70006, ep=ep))

        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        res = core_executor.execute_core_tasks(
            self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
        )
        timing = res.get("timing") or {}
        for key in ("total_s", "batch_init_s", "pre_probe_s", "move_s", "rename_s", "verify_s", "db_write_s", "strm_io_s", "scrape_pending"):
            self.assertIn(key, timing)

        # 验证有界缓存不会超过上限
        cache: dict[str, int] = {}
        for i in range(250):
            core_executor._bounded_cache_set(cache, f"k{i}", i, limit=100)
        self.assertLessEqual(len(cache), 100)
        self.assertIn("k249", cache)

    def test_r1_code_20004_never_classified_as_name_conflict(self) -> None:
        """复核项1：115 错误码 20004 表示文件不存在，绝不可误分类为重名冲突 blocked；无实测依据的硬编码错误码已移除，靠关键词兜底。"""
        self.assertFalse(core_executor._is_115_name_conflict(20004, "文件不存在"))
        self.assertFalse(core_executor._is_115_name_conflict(20004, "记录已存在"))
        self.assertFalse(core_executor._is_115_name_conflict(430004, "路径不存在"))
        self.assertFalse(core_executor._is_115_name_conflict(400008, ""))
        self.assertFalse(core_executor._is_115_name_conflict(40008, "未知业务错"))
        self.assertTrue(core_executor._is_115_name_conflict(400008, "目标文件名已存在"))
        self.assertTrue(core_executor._is_115_name_conflict(None, "duplicate file name"))

        # 端到端验证：改名返回 20004 必须标 rolled_back（绝非 blocked）并保留 code=20004
        client = _RealisticU115Client()
        src_dir = "/电视剧大包/测试20004/Season 1"
        dst_dir = "/影视资源/电视剧/国产剧/测试20004 (2025)/Season 1"
        client.add_file(f"{src_dir}/S01E01.mp4", "66001")
        client.add_file(f"{src_dir}/S01E02.mp4", "66002")
        tasks = [
            _make_task("66001", f"{src_dir}/S01E01.mp4", f"{dst_dir}/测试20004 - S01E01.mp4", show_id=70007, ep=1),
            _make_task("66002", f"{src_dir}/S01E02.mp4", f"{dst_dir}/测试20004 - S01E02.mp4", show_id=70007, ep=2),
        ]
        client.on_rename = lambda fid, _n, _c: (
            {"state": False, "code": 20004, "message": "文件不存在"} if fid == "66001" else None
        )
        storage = core_executor.MPStorageAdapter("u115-test", client=client, min_interval_seconds=0.0)
        with patch.object(core_executor, "sleep", return_value=None):
            res = core_executor.execute_core_tasks(
                self.store, tasks, self.cfg, _StubAdapter(), storage=storage, dry_run=False, now=self.now,
            )
        by_oid = {s["object_id"]: s for s in res["steps"]}
        self.assertEqual(by_oid["66001"]["status"], "rolled_back")
        self.assertIn("code=20004", by_oid["66001"]["error"])
        self.assertEqual(res["counts"]["blocked"], 0)
        self.assertEqual(res["counts"]["rolled_back"], 1)
        self.assertEqual(by_oid["66002"]["status"], "done")

    def test_r2_deterministic_conflict_clears_pending_and_transient_defer_stays_pending(self) -> None:
        """复核项2：确定性重名冲突 blocked 清出待处理（降级 KEEP_IN_PACKAGE 且原因可见），暂缓类 blocked 留在待处理，O(1) 同步与全表聚合等价。"""
        job = core_jobs.create_job(self.store, "package_screen")
        jid = job["job_id"]
        items_seed = [
            ("warm0", "tv:800:S01E01", "tv", "ADD"),
            ("a_e1", "tv:801:S01E01", "tv", "ADD"),  # 目标已存在碰撞 -> not_better_than_library
            ("a_e2", "tv:801:S01E02", "tv", "ADD"),  # 同批目标重名碰撞 -> duplicate_in_package
            ("a_e3", "tv:801:S01E03", "tv", "ADD"),  # 正常 done
            ("b_e1", "tv:802:S01E01", "tv", "ADD"),  # prefetch 失败暂缓 -> 保留待处理
            ("b_e2", "tv:802:S01E02", "tv", "ADD"),  # prefetch 失败暂缓 -> 保留待处理
            ("c_e1", "tv:803:S01E01", "tv", "ADD"),  # probe_gate blocked -> 维持原语义
        ]
        rows = []
        for idx, (oid, wk, mt, dec) in enumerate(items_seed):
            ij = json.dumps({
                "object_id": oid,
                "work_key": wk,
                "media_type": mt,
                "decision": dec,
                "executed": False,
                "manual_eligible": True,
                "source_path": f"/电视剧大包/{oid}.mp4",
                "target": {"target_path": f"/影视资源/电视剧/{oid}.mp4"},
                "reason": "命中 P1",
            }, ensure_ascii=False)
            rows.append((jid, idx, oid, f"/电视剧大包/{oid}.mp4", wk, mt, oid, dec, 0, "", 1, 1, 1, oid, ij))

        with self.store.write() as db:
            core_jobs._ensure_jobs_ddl(db, self.store)
            db.executemany("INSERT INTO core_screen_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.execute(
                "UPDATE core_jobs SET status='done', result_json=? WHERE job_id=?",
                (json.dumps({"items_materialized": True, "summary": {}, "keep_filter_counts": {}, "probe_counts": {}}), jid),
            )

        # 第 1 步先建立基线
        core_jobs.mark_screen_items_executed_incremental(
            self.store, [{"object_id": "warm0", "status": "done"}], run_id="r-warm", job_id=jid,
        )

        # 第 2 步走 O(1) 增量路径，同时处理 done + 两类确定性重名冲突 + 暂缓类 + 探测门
        steps = [
            {
                "object_id": "a_e1",
                "status": "blocked",
                "block_kind": "name_conflict",
                "demote_keep_code": "not_better_than_library",
                "error": "115 目标目录已存在同名目标文件（已拦截留在大包，避免移入后改名失败回滚）: /影视资源/电视剧/a_e1.mp4",
            },
            {
                "object_id": "a_e2",
                "status": "blocked",
                "block_kind": "name_conflict",
                "demote_keep_code": "duplicate_in_package",
                "error": "同批次目标文件名重复碰撞（已拦截留在大包，避免移入后改名失败回滚）: /影视资源/电视剧/a_e2.mp4",
            },
            {"object_id": "a_e3", "status": "done", "target_path": "/影视资源/电视剧/a_e3.mp4"},
            {
                "object_id": "b_e1",
                "status": "blocked",
                "block_kind": "transient_defer",
                "error": "115 目标目录列举失败（已重试），暂缓移动以避免同名碰撞漏检: /影视资源/电视剧/b",
            },
            {
                "object_id": "b_e2",
                "status": "blocked",
                "block_kind": "transient_defer",
                "error": "115 目标目录列举失败（已重试），暂缓移动以避免同名碰撞漏检: /影视资源/电视剧/b",
            },
            {
                "object_id": "c_e1",
                "status": "blocked",
                "block_kind": "probe_gate",
                "error": "执行前探测门拦截：不优于现库",
            },
        ]
        core_jobs.mark_screen_items_executed_incremental(self.store, steps, run_id="r-mix", job_id=jid)

        # 1) 验证 PENDING 视图：确定性冲突项（a_e1/a_e2）、探测门拦截项（c_e1）与 done（a_e3）均已清出待处理；暂缓项（b_e1/b_e2）仍在待处理
        pending = core_jobs.query_screen_items_page(self.store, jid, view="PENDING", page=1, page_size=50)
        pending_oids = {it["object_id"] for it in pending["items"]}
        self.assertNotIn("a_e1", pending_oids)
        self.assertNotIn("a_e2", pending_oids)
        self.assertNotIn("a_e3", pending_oids)
        self.assertNotIn("c_e1", pending_oids)
        self.assertIn("b_e1", pending_oids)
        self.assertIn("b_e2", pending_oids)

        # 2) 验证确定性拦截项落在 KEEP_IN_PACKAGE 且原因可见、manual_eligible=False、文件未标 executed
        keep = core_jobs.query_screen_items_page(self.store, jid, view="KEEP_IN_PACKAGE", page=1, page_size=50)
        keep_by_oid = {it["object_id"]: it for it in keep["items"]}
        self.assertEqual(set(keep_by_oid.keys()), {"a_e1", "a_e2", "c_e1"})
        self.assertEqual(keep_by_oid["a_e1"]["keep_reason_code"], "not_better_than_library")
        self.assertIn("目标目录已存在同名目标文件", keep_by_oid["a_e1"]["reason"])
        self.assertFalse(keep_by_oid["a_e1"]["manual_eligible"])
        self.assertFalse(keep_by_oid["a_e1"]["executed"])
        self.assertEqual(keep_by_oid["a_e2"]["keep_reason_code"], "duplicate_in_package")
        self.assertIn("同批次目标文件名重复碰撞", keep_by_oid["a_e2"]["reason"])
        self.assertEqual(keep_by_oid["c_e1"]["keep_reason_code"], "not_better_than_library")
        self.assertIn("不优于现库", keep_by_oid["c_e1"]["reason"])
        self.assertFalse(keep_by_oid["c_e1"]["manual_eligible"])

        # 3) 验证 O(1) 同步后的所有计数与全表 SQL 聚合 100% 等价
        j = core_jobs.get_job(self.store, jid, include_items=False)
        sm = j["result"]["summary"]
        kc = j["result"]["keep_filter_counts"]
        self.assertEqual(sm["total"], 7)
        self.assertEqual(sm["executed"], 2)         # warm0 + a_e3
        self.assertEqual(sm["add"], 2)              # b_e1 + b_e2（仅暂缓类留在待处理）
        self.assertEqual(sm["keep_in_package"], 3)  # a_e1 + a_e2 + c_e1
        self.assertEqual(sm["keep_not_better"], 2)
        self.assertEqual(sm["keep_intra_dup"], 1)
        self.assertEqual(kc["KEEP_NOT_BETTER"], 2)
        self.assertEqual(kc["KEEP_INTRA_DUP"], 1)
        self.assertEqual(sm["executed_works"], 2)   # tv:800 + tv:801
        self.assertEqual(sm["pending_works"], 1)    # 仅 tv:802（tv:801 与 tv:803 全部清出待处理！）
        self.assertEqual(sm["add_works"], 1)
        self.assertEqual(sm["keep_works"], 2)       # tv:801 + tv:803

        # 4) 验证重复同步幂等，不重复扣减
        core_jobs.mark_screen_items_executed_incremental(self.store, steps, run_id="r-mix", job_id=jid)
        j2 = core_jobs.get_job(self.store, jid, include_items=False)
        self.assertEqual(j2["result"]["summary"], sm)
        self.assertEqual(j2["result"]["keep_filter_counts"], kc)

        # 5) 验证全量回退路径 enrich_screening_with_executions 对持久化 core_execution_steps 行为一致
        with self.store.write() as db:
            core_executor._ensure_tables(db)
            db.execute(
                "INSERT INTO core_execution_runs(run_id, mode, status, total_steps, done_steps, failed_steps, rolled_back_steps, real_115_writes, created_at, updated_at) VALUES ('run-live-1','live','partial',2,0,2,0,0,1,1)"
            )
            db.execute(
                "INSERT INTO core_execution_steps(run_id, step_order, object_id, work_key, decision, status, source_path, target_path, staging_path, old_cloud_path, strm_path, scraped, error, old_ledger_json, new_ledger_json, old_strm_path, old_strm_content, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("run-live-1", 1, "a_e1", "tv:801:S01E01", "ADD", "blocked", "/电视剧大包/a_e1.mp4", "/影视资源/电视剧/a_e1.mp4", "", "", "", 0, "115 目标目录已存在同名目标文件（已拦截留在大包）: /影视资源/电视剧/a_e1.mp4", "", "", "", "", 1),
            )
            db.execute(
                "INSERT INTO core_execution_steps(run_id, step_order, object_id, work_key, decision, status, source_path, target_path, staging_path, old_cloud_path, strm_path, scraped, error, old_ledger_json, new_ledger_json, old_strm_path, old_strm_content, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("run-live-1", 2, "b_e1", "tv:802:S01E01", "ADD", "blocked", "/电视剧大包/b_e1.mp4", "/影视资源/电视剧/b_e1.mp4", "", "", "", 0, "115 目标目录列举失败（已重试），暂缓移动以避免同名碰撞漏检: /影视资源/电视剧/b", "", "", "", "", 1),
            )
        enriched = core_executor.enrich_screening_with_executions(
            self.store,
            {
                "items": [
                    {"object_id": "a_e1", "work_key": "tv:801:S01E01", "decision": "ADD", "source_path": "/电视剧大包/a_e1.mp4"},
                    {"object_id": "b_e1", "work_key": "tv:802:S01E01", "decision": "ADD", "source_path": "/电视剧大包/b_e1.mp4"},
                ],
                "summary": {},
            },
        )
        e_by_oid = {it["object_id"]: it for it in enriched["items"]}
        self.assertEqual(e_by_oid["a_e1"]["decision"], "KEEP_IN_PACKAGE")
        self.assertEqual(e_by_oid["a_e1"]["keep_reason_code"], "not_better_than_library")
        self.assertFalse(e_by_oid["a_e1"]["manual_eligible"])
        self.assertEqual(e_by_oid["b_e1"]["decision"], "ADD")


if __name__ == "__main__":
    unittest.main()
