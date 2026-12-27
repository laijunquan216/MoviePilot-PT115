"""v0.9.33 回归测试：自动清理 strict 核验接线、间隔节流与 after_verified 不绕过 dry-run。"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
collector_mod = plugin.collector
pt_cleanup = plugin.pt_cleanup
pt_pipeline = plugin.pt_pipeline
pt_verifier = plugin.pt_verifier


class V0933AutoCleanupStrictTests(unittest.TestCase):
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

    def _seed_verified_task(self, pid: str, *, verify_detail_json: str, verified_at: int) -> None:
        now = 1_800_000_000_000
        with self.store.write() as db:
            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, downloader, info_hash, title, media_type, state,
                    verified_at, created_at, updated_at
                ) VALUES (?, 'qb-main', ?, 'Demo Movie', 'movie', 'VERIFIED', ?, ?, ?)
                """,
                (pid, pid.split(":")[-1], verified_at, now - 10_000, now - 5_000),
            )
            db.execute(
                """
                INSERT INTO pt_pipeline_files(
                    pipeline_id, file_key, local_src_path, cloud_path, strm_path,
                    verify_status, verify_detail_json, updated_at
                ) VALUES (?, 'f1', '/downloads/demo.mkv', '/115/Movies/Demo.mkv',
                          '/strm/Movies/Demo.strm', 'VERIFIED', ?, ?)
                """,
                (pid, verify_detail_json, now - 5_000),
            )

    def test_1_strict_verify_runs_before_auto_cleanup_and_aborts_on_circuit_break_or_failure(self) -> None:
        pt_pipeline.save_pt_config(
            self.store,
            {
                "cleanup_timing_policy": "after_seed",
                "auto_cleanup_enabled": True,
                "cleanup_dry_run": False,
                "auto_cleanup_interval_minutes": 30,
            },
        )
        col = collector_mod.Collector(self.store, self.settings)
        call_order: list[str] = []

        def fake_verify(store, **kwargs):
            call_order.append(f"verify:local_fast={kwargs.get('local_fast')}")
            return {"checked": 2, "verified": 2, "failed": 0, "circuit_broken": False}

        def fake_cleanup(store, **kwargs):
            call_order.append(f"cleanup:dry_run={kwargs.get('dry_run')}:allow_auto={kwargs.get('allow_auto')}")
            return {"cleaned_count": 1, "eligible_count": 1, "blocked_count": 0}

        self._seed_verified_task(
            "qb-main:" + "9" * 40,
            verify_detail_json='{"evidence_version": 2, "cloud_exists": true, "size_ok": true, "sha1_ok": true}',
            verified_at=1_800_000_000_000 - 60_000,
        )
        with (
            patch.object(collector_mod.pt_verifier, "verify_pending_tasks", side_effect=fake_verify),
            patch.object(collector_mod.pt_cleanup, "evaluate_cleanup_gates", return_value={"eligible": True}),
            patch.object(collector_mod.pt_cleanup, "execute_cleanup", side_effect=fake_cleanup),
            patch.object(collector_mod, "monotonic", return_value=1000.0),
        ):
            res = col._maybe_run_auto_cleanup(1_800_000_000_000)

        self.assertEqual(res["status"], "executed")
        self.assertEqual(
            call_order,
            ["verify:local_fast=False", "cleanup:dry_run=False:allow_auto=True"],
        )

        # 熔断时不执行清理
        col2 = collector_mod.Collector(self.store, self.settings)
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 1, "verified": 0, "failed": 0, "circuit_broken": True, "circuit_reason": "403"},
            ),
            patch.object(collector_mod.pt_cleanup, "execute_cleanup") as mock_cleanup,
            patch.object(collector_mod, "monotonic", return_value=2000.0),
        ):
            res_cb = col2._maybe_run_auto_cleanup(1_800_000_010_000)
        self.assertEqual(res_cb["status"], "aborted_verify")
        mock_cleanup.assert_not_called()

        # 核验存在失败时也不执行清理
        col3 = collector_mod.Collector(self.store, self.settings)
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 1, "verified": 0, "failed": 1, "circuit_broken": False},
            ),
            patch.object(collector_mod.pt_cleanup, "execute_cleanup") as mock_cleanup_fail,
            patch.object(collector_mod, "monotonic", return_value=3000.0),
        ):
            res_fail = col3._maybe_run_auto_cleanup(1_800_000_020_000)
        self.assertEqual(res_fail["status"], "aborted_verify")
        mock_cleanup_fail.assert_not_called()

    def test_2_strict_verify_pending_includes_legacy_local_fast_and_expired_verified(self) -> None:
        now = 1_800_000_000_000
        # 未超期但属于存量 local_fast_skipped 的 VERIFIED 任务
        self._seed_verified_task(
            "qb-main:" + "a" * 40,
            verify_detail_json='{"mode": "local_fast", "local_fast_skipped": true}',
            verified_at=now - 60_000,
        )
        # 超过 7 天超期的 VERIFIED 任务
        self._seed_verified_task(
            "qb-main:" + "b" * 40,
            verify_detail_json='{"cloud_exists": true, "size_ok": true, "sha1_ok": true}',
            verified_at=now - 9 * 86400 * 1000,
        )
        # 近期已通过真实 strict 核验的任务，不应被重复拉入
        self._seed_verified_task(
            "qb-main:" + "c" * 40,
            verify_detail_json='{"evidence_version": 2, "cloud_exists": true, "size_ok": true, "sha1_ok": true}',
            verified_at=now - 60_000,
        )

        seen_pids: list[str] = []

        def fake_verify_one(store, pid, **kwargs):
            seen_pids.append(pid)
            return {"pipeline_id": pid, "state": "VERIFIED", "ledger_synced": 0, "circuit_broken": False}

        with patch.object(pt_verifier, "verify_pipeline_task", side_effect=fake_verify_one):
            out = pt_verifier.verify_pending_tasks(
                self.store,
                local_fast=False,
                throttle_seconds=0.0,
                now=now,
            )

        self.assertEqual(out["mode"], "strict")
        self.assertIn("qb-main:" + "a" * 40, seen_pids)
        self.assertIn("qb-main:" + "b" * 40, seen_pids)
        self.assertNotIn("qb-main:" + "c" * 40, seen_pids)

    def test_3_auto_cleanup_interval_throttling(self) -> None:
        pt_pipeline.save_pt_config(
            self.store,
            {
                "cleanup_timing_policy": "after_seed",
                "auto_cleanup_enabled": True,
                "cleanup_dry_run": False,
                "auto_cleanup_interval_minutes": 30,
            },
        )
        col = collector_mod.Collector(self.store, self.settings)

        self._seed_verified_task(
            "qb-main:" + "8" * 40,
            verify_detail_json='{"evidence_version": 2, "cloud_exists": true, "size_ok": true, "sha1_ok": true}',
            verified_at=1_800_000_000_000 - 60_000,
        )
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 0, "verified": 0, "failed": 0, "circuit_broken": False},
            ) as mock_verify,
            patch.object(collector_mod.pt_cleanup, "evaluate_cleanup_gates", return_value={"eligible": True}),
            patch.object(
                collector_mod.pt_cleanup,
                "execute_cleanup",
                return_value={"cleaned_count": 0},
            ) as mock_cleanup,
        ):
            # 第 1 次触发（t=1000s）
            with patch.object(collector_mod, "monotonic", return_value=1000.0):
                r1 = col._maybe_run_auto_cleanup(1_800_000_000_000)
            self.assertEqual(r1["status"], "executed")
            self.assertEqual(mock_verify.call_count, 1)
            self.assertEqual(mock_cleanup.call_count, 1)
            self.assertEqual(col._last_auto_cleanup_ms, 1_800_000_000_000)

            # 间隔内（+10 分钟 < 30 分钟）：必须被节流，不得重复触发
            with patch.object(collector_mod, "monotonic", return_value=1600.0):
                r2 = col._maybe_run_auto_cleanup(1_800_000_600_000)
            self.assertEqual(r2["status"], "throttled")
            self.assertEqual(mock_verify.call_count, 1)
            self.assertEqual(mock_cleanup.call_count, 1)

            # 超过间隔（+31 分钟 >= 30 分钟）：允许再次触发
            with patch.object(collector_mod, "monotonic", return_value=2860.0):
                r3 = col._maybe_run_auto_cleanup(1_800_001_860_000)
            self.assertEqual(r3["status"], "executed")
            self.assertEqual(mock_verify.call_count, 2)
            self.assertEqual(mock_cleanup.call_count, 2)
            self.assertEqual(col._last_auto_cleanup_ms, 1_800_001_860_000)

    def test_4_after_verified_cannot_bypass_dry_run_protection(self) -> None:
        # v0.9.52 已移除 cleanup_dry_run 全局拦截：自动清理完全由清理策略决定，
        # after_verified 开启时可正常自动执行且仍受节流与 strict 核验约束；manual_only 策略仍阻断自动删除。
        pt_pipeline.save_pt_config(
            self.store,
            {
                "cleanup_timing_policy": "manual_only",
                "cleanup_enabled": False,
                "auto_cleanup_enabled": False,
                "auto_cleanup_interval_minutes": 15,
            },
        )
        with self.assertRaises(PermissionError):
            pt_cleanup.execute_cleanup(
                self.store,
                phase="full",
                dry_run=False,
                allow_auto=True,
            )

        pt_pipeline.save_pt_config(
            self.store,
            {
                "cleanup_timing_policy": "after_verified",
                "auto_cleanup_enabled": True,
                "cleanup_dry_run": False,
                "auto_cleanup_interval_minutes": 15,
            },
        )
        col = collector_mod.Collector(self.store, self.settings)
        captured: dict[str, object] = {}

        def fake_cleanup(store, **kwargs):
            captured.update(kwargs)
            return {"cleaned_count": 0, "mode": "live"}

        self._seed_verified_task(
            "qb-main:" + "7" * 40,
            verify_detail_json='{"evidence_version": 2, "cloud_exists": true, "size_ok": true, "sha1_ok": true}',
            verified_at=1_800_000_000_000 - 60_000,
        )
        with (
            patch.object(
                collector_mod.pt_verifier,
                "verify_pending_tasks",
                return_value={"checked": 0, "verified": 0, "failed": 0, "circuit_broken": False},
            ),
            patch.object(collector_mod.pt_cleanup, "evaluate_cleanup_gates", return_value={"eligible": True}),
            patch.object(collector_mod.pt_cleanup, "execute_cleanup", side_effect=fake_cleanup),
            patch.object(collector_mod, "monotonic", return_value=5000.0),
        ):
            res = col._maybe_run_auto_cleanup(1_800_000_000_000)

        self.assertEqual(res["status"], "executed")
        self.assertFalse(captured.get("dry_run"))
        self.assertTrue(captured.get("allow_auto"))

        # 同样受节流约束
        with patch.object(collector_mod, "monotonic", return_value=5100.0):
            res2 = col._maybe_run_auto_cleanup(1_800_000_100_000)
        self.assertEqual(res2["status"], "throttled")

    def test_5_verify_pending_endpoint_passes_cloud_verify_flag(self) -> None:
        inst = plugin.PT115Orchestrator()
        inst._writable_store = lambda: _NoopCtx(self.store)

        captured_kwargs: dict[str, object] = {}

        def fake_verify_pending(store, **kwargs):
            captured_kwargs.update(kwargs)
            return {"checked": 0, "verified": 0, "failed": 0, "mode": "strict"}

        with patch.object(plugin.pt_verifier, "verify_pending_tasks", side_effect=fake_verify_pending):
            inst.verify_pending_pt_tasks({"cloud_verify": True, "limit": 20})

        self.assertIs(captured_kwargs.get("local_fast"), False)
        self.assertEqual(captured_kwargs.get("limit"), 20)

        captured_kwargs.clear()
        with patch.object(plugin.pt_verifier, "verify_pending_tasks", side_effect=fake_verify_pending):
            inst.verify_pending_pt_tasks({"cloud_verify": False, "limit": 10})
        self.assertIs(captured_kwargs.get("local_fast"), True)

    def test_6_readme_version_matches_package_v3(self) -> None:
        root = Path(__file__).resolve().parents[1]
        pkg = json.loads((root / "package.v3.json").read_text(encoding="utf-8"))
        ver = pkg["PT115Orchestrator"]["version"]
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"v{ver}", readme)


class _NoopCtx:
    def __init__(self, value):
        self._value = value

    def __enter__(self):
        return self._value

    def __exit__(self, exc_type, exc, tb):
        return False


if __name__ == "__main__":
    unittest.main()
