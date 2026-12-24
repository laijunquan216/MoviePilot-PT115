"""v0.9.48 回归测试：大包执行改后端持久分批 job（轻量 object_ids 防 413、切页不中断、防重复提交、可取消、失败项可重试不重提已完成）。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep, time
import unittest

from support import load_plugin

plugin_mod, _ = load_plugin()
core_config = plugin_mod.core_config
core_jobs = plugin_mod.core_jobs
store_mod = plugin_mod.store

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"


class V0948BackendBatchExecJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.plugin = plugin_mod.PT115Orchestrator()
        self.plugin.get_data_path = lambda: self.root  # type: ignore[method-assign]
        self.plugin.get_state = lambda: True  # type: ignore[method-assign]
        self.now = int(time() * 1000)

        with self.plugin._writable_store() as store:
            core_config.save_core_config(store, {
                "u115_storage": "u115",
                "u115_library_roots": ["/115/影视"],
                "u115_package_roots": ["/115/大包"],
                "local_strm_root": str(self.root / "strm"),
                "real_115_write_enabled": False,
            })
            # 构造一个含 25 项的已持久化大包筛选结果
            screen_job = core_jobs.create_job(store, "package_screen", now=self.now - 5000)
            items = [
                {
                    "object_id": f"oid-{i}",
                    "provider_id": f"fid-{i}",
                    "pickcode": f"pc-{i}",
                    "work_key": f"movie:{1000 + i}",
                    "media_type": "movie",
                    "tmdb_id": str(1000 + i),
                    "title": f"影片{i}",
                    "year": "2025",
                    "decision": "ADD",
                    "source_path": f"/115/大包/Movie{i}.mkv",
                    "target": {"target_path": f"/115/影视/电影/影片{i} (2025)/影片{i} (2025).mkv"},
                    "size": 1024,
                }
                for i in range(25)
            ]
            core_jobs.finish_job(
                store,
                screen_job["job_id"],
                status="done",
                phase="done",
                result={"items": items, "summary": {"total": 25, "add": 25, "upgrade": 0, "keep_in_package": 0}},
                progress={"total_files": 25, "processed_files": 25},
                now=self.now - 4000,
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time() + timeout
        while time() < deadline:
            job = self.plugin.read_core_job(job_id)
            if job["status"] != "running":
                return job
            sleep(0.05)
        raise TimeoutError(f"job {job_id} did not finish")

    def test_1_object_ids_submit_runs_backend_chunked_batches_and_persists_progress(self) -> None:
        """仅提交轻量 object_ids，后端按 batch_size=10 串行跑完 3 批并持久化进度与汇总结果。"""
        ids = [f"oid-{i}" for i in range(25)]
        started = self.plugin.run_core_execute({
            "object_ids": ids,
            "live": False,
            "dry_run": True,
            "batch_size": 10,
        })
        self.assertIn("job_id", started)
        finished = self._wait_job(started["job_id"])
        self.assertEqual(finished["status"], "done")
        res = finished["result"]
        self.assertEqual(res["batch_total"], 3)
        self.assertEqual(len(res["run_ids"]), 3)
        self.assertEqual(res["counts"]["total"], 25)
        self.assertEqual(res["counts"]["done"], 25)
        self.assertEqual(res["counts"]["failed"], 0)
        self.assertEqual(res["real_115_writes"], 0)
        self.assertEqual(finished["progress"]["batch_total"], 3)
        self.assertEqual(finished["progress"]["done"], 25)

    def test_2_frontend_uses_object_ids_restores_exec_job_and_supports_cancel_and_retry(self) -> None:
        text = (SRC / "CoreScreeningTab.vue").read_text(encoding="utf-8")
        self.assertIn("object_ids: objectIds", text)
        self.assertIn("restoreLatestExecJob", text)
        self.assertIn("cancelExecJob", text)
        self.assertIn("retryFailedExecItems", text)
        self.assertIn("仅重试失败项", text)


if __name__ == "__main__":
    unittest.main()
