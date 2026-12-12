"""独立后台的双额度与异常控制，不联网。"""
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch, call

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools/worker"), *sys.path]):
    import worker
    from limits import pause_until


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name)
        self.alert = self.enterContext(patch.object(worker, "alert"))
        self.run_task = self.enterContext(patch.object(worker, "execute", return_value=0))
        self.quota = self.enterContext(patch.object(worker, "quota", return_value=0))
        self.enterContext(patch.object(worker.time, "time", return_value=10))

    def tick(self, state):
        worker.tick(self.job, state)
        return json.loads((self.job / "state.json").read_text())

    def test_manual_hold_survives_reset(self):
        worker.tick(self.job, {"status": "queued", "hold": "manual-approval", "retry": 0})
        self.quota.assert_not_called()
        self.run_task.assert_not_called()
        self.alert.assert_not_called()

    def test_suspend_recheck_and_resume(self):
        self.quota.return_value = pause_until([(98, 21), (99, 50)], 10)
        state = self.tick({"status": "queued"})
        self.assertEqual(state["retry"], 60)
        self.tick(state)
        self.run_task.assert_not_called()
        self.quota.return_value = 0
        with patch.object(worker.time, "time", return_value=61):
            self.assertEqual(self.tick(state)["status"], "done")
        self.assertEqual(self.alert.call_args_list, [call("done", self.job)])

    def test_unknown_then_failure(self):
        self.quota.side_effect = [TimeoutError(), 0]
        self.assertEqual(self.tick({"status": "queued"})["status"], "unknown")
        self.run_task.assert_not_called()
        self.run_task.side_effect = RuntimeError()
        state = self.tick({"status": "running"})
        self.assertEqual(state["status"], "blocked")
        self.tick(state)
        self.run_task.assert_called_once()
        self.alert.assert_called_with("alert", self.job)

    def test_inflight_pause(self):
        self.run_task.return_value = 123
        self.assertEqual(self.tick({"status": "queued"})["retry"], 133)
        self.alert.assert_not_called()
        with self.assertRaises(ValueError):
            pause_until([(1, 0), (3, 10)], 5)
