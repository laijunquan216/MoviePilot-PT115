"""v0.9.76 第19批B回归测试：T19/T20/T21/T23/T15/T16/T01/T28。"""
from __future__ import annotations

import ast
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
core_config = plugin.core_config
core_executor = plugin.core_executor
core_jobs = plugin.core_jobs
core_ledger = plugin.core_ledger
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier
qb = plugin.qb


class Batch19BConsistencyAndUxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.now = int(time() * 1000)

    def test_1_t19_strm_write_file_not_found_rolls_back_cloud_move_and_isolates_staging(self) -> None:
        """T19: 写本地 STRM 抛 FileNotFoundError 不得误标 source_missing，必须回滚云端文件并计失败；洗版暂存按步骤 ID 分目录。"""
        class FakeReal(core_executor.SandboxCloudStorage):
            is_real_storage = True

        fake = FakeReal({"/pack/a.mkv": {"pickcode": "pc1", "object_id": "obj1"}})
        cfg = core_config.CoreLoopConfig(
            local_strm_root=str(self.root),
            real_115_write_enabled=True,
            u115_library_roots=("/lib",),
            strm_helper_origin="http://localhost",
        )
        task = {
            "work_key": "movie:300",
            "object_id": "obj1",
            "source_path": "/pack/a.mkv",
            "target": {"target_path": "/lib/a.mkv"},
            "decision": "ADD",
        }
        with patch.object(core_executor, "write_local_strm", side_effect=FileNotFoundError("local mount missing")):
            res = core_executor.execute_core_tasks(
                self.store, [task], cfg, SimpleNamespace(), storage=fake, dry_run=False,
            )
        self.assertEqual(res["steps"][0]["status"], "rolled_back")
        self.assertEqual(res["counts"]["failed"], 1)
        self.assertEqual(res["counts"]["source_missing"], 0)
        self.assertIn("/pack/a.mkv", fake.files)
        self.assertNotIn("/lib/a.mkv", fake.files)

        # 洗版暂存路径按步骤 ID 分目录且旧 STRM 备份提前持久化
        old_strm = self.root / "old.strm"
        old_strm.write_text("http://localhost/redirect_url?pickcode=oldpc", encoding="utf-8")
        fake2 = FakeReal({
            "/lib/old.mkv": {"pickcode": "oldpc", "object_id": "old1"},
            "/pack/new.mkv": {"pickcode": "newpc", "object_id": "new1"},
        })
        task_up = {
            "work_key": "movie:301",
            "object_id": "new1",
            "source_path": "/pack/new.mkv",
            "target": {"target_path": "/lib/new.mkv"},
            "decision": "UPGRADE",
            "existing": {"cloud_path": "/lib/old.mkv", "object_id": "old1", "pickcode": "oldpc"},
        }
        res2 = core_executor.execute_core_tasks(
            self.store, [task_up], cfg, SimpleNamespace(scrape_strm=lambda *_a, **_k: {"scraped": True}),
            storage=fake2, dry_run=False,
        )
        self.assertEqual(res2["steps"][0]["status"], "done")
        self.assertIn("/step_", res2["steps"][0]["staging_path"])
        with self.store.read() as db:
            row = db.execute("SELECT old_strm_content, staging_path FROM core_execution_steps WHERE work_key='movie:301'").fetchone()
        self.assertIn("oldpc", row["old_strm_content"])
        self.assertIn("/step_", row["staging_path"])

    def test_2_t20_multi_root_cancel_preserves_complete_queue_and_resumes_all_dirs(self) -> None:
        """T20: 多根扫描中途取消只在一处保存完整队列（含当前根子目录与未访根），续扫覆盖完整集合。"""
        def folder(p):
            return SimpleNamespace(path=p, type="dir", fileid=p)

        def contents(obj):
            return [folder("/A/sub")] if obj.path == "/A" else []

        cancel = threading.Event()
        kw = dict(
            storage="test",
            roots=["/A", "/B"],
            checkpoint_store=self.store,
            checkpoint_key="library_scan",
            get_item_fn=lambda sid, p: folder(str(p)),
            list_files_fn=contents,
            throttle_seconds=0,
        )
        _, stats1 = core_ledger.scan_115_roots_live(**kw, cancel_event=cancel, on_progress=lambda _p: cancel.set())
        self.assertFalse(stats1["complete"])
        self.assertEqual(stats1["stop_reason"], "cancelled")
        ckpt = core_ledger.load_scan_checkpoint(self.store, "library_scan")
        self.assertEqual(ckpt["pending_dirs"], ["/A/sub", "/B"])

        visited = []
        _, stats2 = core_ledger.scan_115_roots_live(**kw, on_progress=lambda x: visited.append(x["current_path"]))
        self.assertTrue(stats2["resumed"])
        self.assertTrue(stats2["complete"])
        self.assertEqual(visited, ["/A/sub", "/B"])
        self.assertEqual(stats2["failed_dirs"], [])

    def test_3_t21_resumed_scan_uses_per_run_quota_and_makes_progress(self) -> None:
        """T21: 单轮配额 max_dirs 与累计 scanned_dirs 分开，续扫每轮都能继续推进直至完成。"""
        def folder(p):
            return SimpleNamespace(path=p, type="dir", fileid=p)

        kw = dict(
            storage="test",
            roots=["/A"],
            checkpoint_store=self.store,
            checkpoint_key="library_scan",
            get_item_fn=lambda sid, p: folder(str(p)),
            list_files_fn=lambda obj: [folder("/A/sub")] if obj.path == "/A" else [],
            throttle_seconds=0,
            max_dirs=1,
        )
        _, a = core_ledger.scan_115_roots_live(**kw)
        self.assertTrue(a["truncated"])
        self.assertEqual(a["scanned_dirs"], 1)
        self.assertEqual(a["run_scanned_dirs"], 1)
        self.assertEqual(a["failed_dirs"], [])

        _, b = core_ledger.scan_115_roots_live(**kw)
        self.assertTrue(b["resumed"])
        self.assertFalse(b["truncated"])
        self.assertTrue(b["complete"])
        self.assertEqual(b["scanned_dirs"], 2)
        self.assertEqual(b["run_scanned_dirs"], 1)

    def test_4_t23_resolve_missing_pickcode_joins_cloud_paths_and_revisions_validly(self) -> None:
        """T23: core_ledger / pt_verifier 所有 cloud_objects 相关 SQL 均合法可执行，且能按 cloud_paths+cloud_revisions 查出 pickcode。"""
        with self.store.write() as db:
            db.execute("INSERT INTO cloud_scopes(storage) VALUES ('u115')")
            scope_id = db.execute("SELECT id FROM cloud_scopes").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_objects(scope_id, provider_id, kind, original_path, first_seen, last_seen) VALUES (?, 'fid1', 'file', '/lib/a.mkv', 1, 1)",
                (scope_id,),
            )
            obj_id = db.execute("SELECT id FROM cloud_objects").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_revisions(object_id, fingerprint, size, pickcode, observed_at) VALUES (?, 'fp1', 100, 'pc_from_rev', 10)",
                (obj_id,),
            )
            rev_id = db.execute("SELECT id FROM cloud_revisions").fetchone()[0]
            db.execute(
                "INSERT INTO cloud_paths(object_id, revision_id, path, name, since, until) VALUES (?, ?, '/lib/a.mkv', 'a.mkv', 10, NULL)",
                (obj_id, rev_id),
            )

        self.assertEqual(core_ledger._resolve_missing_pickcode(self.store, "/lib/a.mkv"), "pc_from_rev")

        # AST 校验：所有 FROM cloud_objects 查询都能通过 SQLite EXPLAIN
        failed = []
        with self.store.read() as db:
            for mod in (pt_verifier, core_ledger):
                for node in ast.walk(ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))):
                    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "execute" and node.args:
                        if isinstance(node.args[0], ast.Constant) and "FROM cloud_objects" in str(node.args[0].value):
                            try:
                                db.execute("EXPLAIN " + str(node.args[0].value), ("/a",))
                            except Exception as exc:
                                failed.append((Path(mod.__file__).name, node.lineno, str(exc)))
        self.assertEqual(failed, [])

    def test_5_t15_pt_verify_dedupe_rejects_different_target_instead_of_reusing_wrong_job(self) -> None:
        """T15: task-A 核验运行中，请求核验 task-B 必须返回 409 忙冲突，绝不复用 task-A 的 job_id。"""
        inst = plugin.PT115Orchestrator()
        inst.test_data_path = self.root
        inst._collector = SimpleNamespace(store=self.store)
        inst._settings = plugin.Settings()
        inst._core_jobs = core_jobs.CoreJobManager(
            write_store_factory=inst._writable_store,
            read_store_factory=inst._read_store,
        )
        release = threading.Event()
        started = threading.Event()

        def hold(report, _cancel):
            report("verifying", {"pipeline_id": "task-A"})
            started.set()
            release.wait(5)
            return {"pipeline_id": "task-A"}, {}

        try:
            first = inst._core_jobs.submit("pt_verify", hold, dedupe_key="single:task-A:strict:no")
            self.assertTrue(started.wait(5))
            # 同目标同模式可幂等复用
            same = inst._core_jobs.submit("pt_verify", hold, dedupe_key="single:task-A:strict:no")
            self.assertEqual(same["job_id"], first["job_id"])
            self.assertTrue(same["already_running"])
            # 不同目标 task-B 必须抛 HTTPException 409，绝不返回 task-A 的 job
            with self.assertRaises(plugin.HTTPException) as ctx:
                inst.verify_pt_task("task-B", {"cloud_verify": True})
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            release.set()
            inst._core_jobs.stop()

    def test_6_t01_t28_local_fast_and_cloud_verified_counts_are_separated(self) -> None:
        """T01/T28: local_fast 本地匹配与 strict 云端核实分别计数，local_fast 不计入 verified_files。"""
        src = self.root / "movie.mkv"
        src.write_bytes(b"12345678")
        strm = self.root / "movie.strm"
        strm.write_text("http://127.0.0.1:3000/redirect_url?pickcode=pc1", encoding="utf-8")
        ih = "a" * 40
        pid = f"pt:qb:{ih}"
        with self.store.write() as db:
            qb.observe(db, "qb", ih, {
                "name": "movie.mkv", "state": "stalledUP", "size": 8, "completed": 8, "amount_left": 0,
            }, (qb.TorrentFile("id:0", "movie.mkv", str(src), 8, True, True),), self.now)
            tid = db.execute("SELECT id FROM torrent_tasks WHERE info_hash=?", (ih,)).fetchone()[0]
            db.execute("UPDATE torrent_tasks SET status='COMPLETE' WHERE id=?", (tid,))
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, torrent_task_id, downloader, info_hash, title, media_type,
                    state, total_bytes, created_at, updated_at
                ) VALUES (?, ?, 'qb', ?, 'Demo', 'movie', 'UPLOADED', 8, ?, ?)
                """,
                (pid, tid, ih, self.now, self.now),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, task_id, file_key, local_src_path, cloud_path, strm_path,
                    size, upload_status, verify_status, verify_detail_json, state, updated_at
                ) VALUES (?, ?, 'id:0', ?, '/lib/movie.mkv', ?, 8, 'SUCCESS', 'PENDING', '{}', 'UPLOADED', ?)
                """,
                (pid, tid, str(src), str(strm), self.now),
            )

        fast = pt_verifier.verify_pipeline_task(self.store, pid, local_fast=True, now=self.now)
        self.assertEqual(fast["local_matched_files"], 1)
        self.assertEqual(fast["cloud_verified_files"], 0)
        self.assertEqual(fast["verified_files"], 0)
        self.assertEqual(fast["ledger_synced"], 0)
        self.assertIn("本地匹配 1/1", fast["ready_summary"])

        # T16: 前端 ptJobPoll.js 包含 interrupted 终态判断
        poll_src = Path("plugins.v3/pt115orchestrator/src/ptJobPoll.js").read_text(encoding="utf-8")
        self.assertIn("job?.status === 'interrupted'", poll_src)


if __name__ == "__main__":
    unittest.main()
