"""v0.9.37 回归测试：strict 核验提速（按需 SHA1 + 账本缓存零 sleep）、后台 job 去重/中断恢复、collector 自动核验与指数退避。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from support import load_plugin


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "plugins.v3" / "pt115orchestrator" / "src"

plugin, _ = load_plugin()
pt_verifier = plugin.pt_verifier
collector_mod = plugin.collector
core_jobs = plugin.core_jobs


class V0937VerifyJobPerfAndAutoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)
        self.settings = plugin.Settings(
            enabled=True,
            history_enabled=False,
            qb_enabled=False,
            upload_enabled=False,
        )

    def test_1_skip_local_sha1_when_cloud_uses_size_fallback_and_zero_sleep_on_cache(self) -> None:
        local_file = self.root / "movie.mkv"
        local_file.write_bytes(b"M" * 4096)
        strm_file = self.root / "movie.strm"
        strm_file.write_text("http://127.0.0.1:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc123", encoding="utf-8")
        (self.root / "movie.nfo").write_text("<movie><title>Demo</title></movie>", encoding="utf-8")
        (self.root / "poster.jpg").write_bytes(b"JPG")

        # 写入资源库账本缓存（无 cloud_sha1，走 size_fallback；0 次 115 API 请求）
        now = 1_800_000_000_000
        with self.store.write() as db:
            plugin.core_ledger.ensure_ledger_schema(db)
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, cloud_path, object_id, provider_id, pickcode,
                    size, sha1, updated_at
                ) VALUES ('movie:1', 'movie', '1', 'Demo', '/115/Movies/movie.mkv',
                          'fid-1', 'u115', 'pc123', 4096, '', ?)
                """,
                (now,),
            )

        with patch.object(pt_verifier, "compute_file_sha1") as mock_sha1:
            vr = pt_verifier.verify_pipeline_file(
                self.store,
                {
                    "local_src_path": str(local_file),
                    "cloud_path": "/115/Movies/movie.mkv",
                    "strm_path": str(strm_file),
                    "size": 4096,
                },
                cloud_lookup=lambda _p: {"exists": True, "size": 4096, "sha1": "", "pickcode": "pc123"},
                enable_ffprobe=False,
            )

        # v0.9.75 19A（R13）：云端未返回 SHA1 时不计算无谓本地 SHA1，存在+精确大小+STRM pickcode 精确匹配走 pickcode_size 强证据
        mock_sha1.assert_not_called()
        self.assertEqual(vr["verify_status"], "VERIFIED")
        self.assertEqual(vr["detail"]["sha1_mode"], "pickcode_size")

    def test_2_pt_verify_job_dedup_and_restart_interrupted_status(self) -> None:
        gate = Event()

        def slow_runner(report, cancel):
            report("verifying", {"processed_files": 1, "total_files": 10, "verified": 1, "failed": 0})
            gate.wait(timeout=3.0)
            return {"checked": 1, "verified": 1, "failed": 0}, {"processed_files": 1, "total_files": 10}

        mgr = core_jobs.CoreJobManager(
            write_store_factory=lambda: _NoopCtx(self.store),
            read_store_factory=lambda: self.store,
        )
        j1 = mgr.submit("pt_verify", slow_runner)
        j2 = mgr.submit("pt_verify", slow_runner)
        try:
            self.assertEqual(j1["job_id"], j2["job_id"])
            self.assertTrue(j2.get("already_running"))
        finally:
            gate.set()
            mgr.stop(timeout=3.0)

        # 模拟重启前遗留的 running job，重启后应明确标记为 interrupted
        stale = core_jobs.create_job(self.store, "pt_verify", message="stale running")
        changed = core_jobs.mark_stale_running_jobs_interrupted(self.store)
        self.assertGreaterEqual(changed, 1)
        after = core_jobs.get_job(self.store, stale["job_id"])
        self.assertEqual(after["status"], "interrupted")

    def test_3_collector_auto_strict_verify_and_exponential_backoff(self) -> None:
        col = collector_mod.Collector(self.store, self.settings)

        # 首次触发熔断 -> 失败计数=1，记录 gap，下次退避 2x（1200s）
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 1, "verified": 0, "failed": 0, "circuit_broken": True, "circuit_reason": "403"},
            ) as mock_v,
            patch.object(collector_mod.pt_cleanup, "execute_cleanup") as mock_clean,
            patch.object(collector_mod, "monotonic", return_value=1000.0),
        ):
            r1 = col._maybe_auto_verify_uploaded(1_800_000_000_000, base_interval_seconds=600.0)
        self.assertEqual(r1["status"], "circuit_broken")
        self.assertEqual(r1["failures"], 1)
        self.assertEqual(mock_v.call_count, 1)
        mock_clean.assert_not_called()

        # +700s（超过基础 600s 但小于 2x 退避 1200s）-> 必须继续节流
        with (
            patch.object(collector_mod.pt_verifier, "verify_pending_tasks") as mock_v2,
            patch.object(collector_mod, "monotonic", return_value=1700.0),
        ):
            r2 = col._maybe_auto_verify_uploaded(1_800_000_700_000, base_interval_seconds=600.0)
        self.assertEqual(r2["status"], "throttled")
        mock_v2.assert_not_called()

        # +1250s（超过 2x 退避 1200s）-> 恢复执行成功并清零退避计数
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 2, "verified": 2, "failed": 0, "circuit_broken": False},
            ) as mock_v3,
            patch.object(collector_mod, "monotonic", return_value=2250.0),
        ):
            r3 = col._maybe_auto_verify_uploaded(1_800_001_250_000, base_interval_seconds=600.0)
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(r3["failures"], 0)
        self.assertEqual(mock_v3.call_count, 1)

    def test_4_cleanup_tab_restores_running_verify_job_and_handles_dedup(self) -> None:
        text = (SRC / "PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("restoreLatestVerifyJob", text)
        self.assertIn("/core/jobs/latest", text)
        self.assertIn("kind: 'pt_verify'", text)
        self.assertIn("already_running", text)
        self.assertIn("job?.status === 'interrupted'", text)
        self.assertIn("batchVerifyProgress.currentPath", text)


class _NoopCtx:
    def __init__(self, value):
        self._value = value

    def __enter__(self):
        return self._value

    def __exit__(self, exc_type, exc, tb):
        return False


if __name__ == "__main__":
    unittest.main()
