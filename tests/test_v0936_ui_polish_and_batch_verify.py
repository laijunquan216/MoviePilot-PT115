"""v0.9.36 回归测试：UI 精修、一页紧凑配置与空间清理批量 strict 核验（支持进度、取消与熔断提示）。"""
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


class _NoopCtx:
    def __init__(self, value):
        self._value = value

    def __enter__(self):
        return self._value

    def __exit__(self, exc_type, exc, tb):
        return False


class V0936UiPolishAndBatchVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = plugin.Store(self.root / "pt115.sqlite3")
        self.store.start()
        self.addCleanup(self.store.stop)

    def test_1_verify_pending_tasks_supports_explicit_pipeline_ids_progress_and_cancel(self) -> None:
        target_pids = ["qb:111", "qb:222", "qb:333"]
        progress_events: list[dict] = []
        cancel = Event()

        def fake_verify_one(store, pid, **kwargs):
            self.assertIs(kwargs.get("local_fast"), False)
            self.assertIs(kwargs.get("force_reverify"), True)
            if pid == "qb:222":
                cancel.set()
                return {"pipeline_id": pid, "state": "FAILED", "ledger_synced": 0, "circuit_broken": False}
            return {"pipeline_id": pid, "state": "VERIFIED", "ledger_synced": 1, "circuit_broken": False}

        with patch.object(pt_verifier, "verify_pipeline_task", side_effect=fake_verify_one):
            out = pt_verifier.verify_pending_tasks(
                self.store,
                pipeline_ids=["qb:111", "qb:111", "qb:222", "qb:333"],
                local_fast=False,
                force_reverify=True,
                throttle_seconds=0.0,
                on_progress=progress_events.append,
                cancel_event=cancel,
            )

        # 去重后共 3 项，处理完第 2 项后 cancel 生效，第 3 项被取消跳过
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["checked"], 2)
        self.assertEqual(out["verified"], 1)
        self.assertEqual(out["failed"], 1)
        self.assertTrue(out["cancelled"])
        self.assertEqual(out["real_115_writes"], 0)
        self.assertTrue(any(p.get("verified") == 1 and p.get("failed") == 1 for p in progress_events))

    def test_2_verify_pending_endpoint_forwards_pipeline_ids_and_force_reverify(self) -> None:
        inst = plugin.PT115Orchestrator()
        inst._writable_store = lambda: _NoopCtx(self.store)
        captured: dict = {}

        def fake_verify_pending(store, **kwargs):
            captured.update(kwargs)
            return {"checked": 2, "total": 2, "verified": 2, "failed": 0, "mode": "strict"}

        with patch.object(plugin.pt_verifier, "verify_pending_tasks", side_effect=fake_verify_pending):
            inst.verify_pending_pt_tasks({
                "cloud_verify": True,
                "force_reverify": True,
                "pipeline_ids": ["qb:aaa", "qb:bbb"],
                "async_mode": False,
            })

        self.assertEqual(captured.get("pipeline_ids"), ["qb:aaa", "qb:bbb"])
        self.assertIs(captured.get("local_fast"), False)
        self.assertIs(captured.get("force_reverify"), True)

    def test_3_cleanup_tab_batch_verify_ui_and_every_blocked_item_has_verify_button(self) -> None:
        text = (SRC / "PtCleanupTab.vue").read_text(encoding="utf-8")
        self.assertIn("批量核验全部暂不能清理项", text)
        self.assertIn("verifyAllBlocked", text)
        self.assertIn("cancelBatchVerify", text)
        self.assertIn("取消核验", text)
        self.assertIn("/pt/tasks/verify-pending", text)
        self.assertIn("cloud_verify: true", text)
        self.assertIn("pipeline_ids: targetIds", text)
        # 去掉原先仅 quick_action === 'verify' 才显示去核验的限制，每项暂不能清理均可单独去核验
        self.assertNotIn("v-if=\"item.quick_action === 'verify'\"", text)
        # 熔断与失败明确写入 error.value，绝不静默
        self.assertIn("批量核验触发 115 风控/限流熔断", text)
        self.assertIn("未触发任何删除", text)


if __name__ == "__main__":
    unittest.main()
