import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]/"tools/worker"), *sys.path]):
    import outbox
    import worker


class Acceptance(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        cfg=root/"config"
        cfg.write_text("{}")
        cfg.chmod(0o600)
        self.enterContext(patch.object(outbox.tg,"CONFIG",cfg))
        self.enterContext(patch.object(outbox,"ROOT",root/"queue"))
        self.send=self.enterContext(patch.object(outbox.tg,"deliver"))
        self.job=root/"1-g6auto"
        self.job.mkdir()

    def test_retry_after_restart(self):
        self.send.side_effect=[TimeoutError(),None]
        f=outbox.enqueue("same","safe")
        outbox.flush()
        outbox.enqueue("same","duplicate")
        outbox.flush()
        self.assertNotIn("sent",json.loads(f.read_text()))
        with patch.object(outbox.time,"time",return_value=2000000000):
            outbox.flush()
            outbox.flush()
        self.assertEqual(self.send.call_count,2)
        self.assertTrue(json.loads(f.read_text())["sent"])

    def test_finite(self):
        self.send.side_effect=TimeoutError()
        f=outbox.enqueue("fail","safe")
        for i in range(8):
            with patch.object(outbox.time,"time",return_value=2000000000+i*5000):
                outbox.flush()
        self.assertEqual(self.send.call_count,5)
        self.assertNotIn("sent",json.loads(f.read_text()))

    def test_wait_is_not_dispatchable(self):
        for status in ("pending_acceptance","waiting_authorization","blocked_environment","failed"):
            with patch.object(worker,"execute") as q:
                worker.tick(self.job,{"status":status})
                q.assert_not_called()

    def test_gate_requires_independent_evidence(self):
        import acceptance
        state=dict(status="pending_acceptance",step=97,checkpoint="a"*40,auto_gate=True)
        with patch.object(acceptance,"JOB",self.job.name), patch.object(acceptance,"verify",return_value=["build"]):
            worker.tick(self.job,state)
            self.assertEqual(json.loads((self.job/"state.json").read_text())["status"],"blocked_environment")
        with patch.object(acceptance,"JOB",self.job.name), patch.object(acceptance,"verify",return_value=[]):
            worker.tick(self.job,state)
            self.assertEqual(json.loads((self.job/"state.json").read_text())["status"],"waiting_authorization")
