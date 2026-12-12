"""独立后台的双额度与异常控制，不联网。"""
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch, call

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools/worker"), *sys.path]):
    import limits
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

    def auto_job(self):
        self.job = self.job / "1-g6auto"
        self.job.mkdir()
        (self.job / "checkpoint").write_text("abc")
        (self.job / "base").write_text("base")
        self.enterContext(patch.object(worker.channel, "pin"))
        self.enterContext(patch.object(worker.channel, "approved"))
        self.enterContext(patch.object(worker, "check_monitor"))
        self.subject = self.enterContext(patch.object(worker, "check_subject"))
        self.git = self.enterContext(patch.object(worker.sp, "check_output", return_value="abc"))

    def test_round_and_stalled_tree(self):
        self.auto_job()
        self.git.side_effect = ["abc", "", "tree", "", "tests/test.py"]
        worker.advance(self.job, dict(step=15))
        state = json.loads((self.job / "state.json").read_text())
        self.assertEqual((state["step"], state["round_base"], state["status"]), (16, "abc", "queued"))
        self.assertIn("round_sealed", (self.job / "channel.jsonl").read_text())
        self.git.side_effect = ["abc", "", "tree"] * 3
        for _ in range(3):
            worker.advance(self.job, state)
            state = json.loads((self.job / "state.json").read_text())
        self.assertEqual(state["reason"], "no_progress")
        self.assertTrue(state["hold"])

    def test_subject_wait_requires_fresh_quota(self):
        self.auto_job()
        self.subject.side_effect = [worker.channel.Halt("scope_mismatch"), None, None]
        state = self.tick(dict(step=16, status="queued", checkpoint="abc"))
        self.quota.assert_called_once()
        self.run_task.assert_not_called()
        self.assertEqual(state["retry"], 310)
        with patch.object(worker.time, "time", return_value=311):
            self.quota.return_value = 400
            state = self.tick(state)
            self.run_task.assert_not_called()
        with patch.object(worker.time, "time", return_value=411):
            self.quota.return_value = 0
            self.assertEqual(self.tick(state)["status"], "done")
        self.run_task.assert_called_once()

    def test_native_quota_independent_of_second_enabled_identity(self):
        folder = self.job / "pt115-cpa/data/auth"
        folder.mkdir(parents=True)
        for name in ("A", "D"):
            (folder / (name + ".json")).touch()
        def field(path, key):
            return dict(auth_mode="chatgpt", type="codex", plan_type="team",
                        account_id="D" if path.stem == "D" else "A", email=path.stem)[key]
        data = dict(planType="team", limitId="codex", primary=dict(windowDurationMins=300),
                    secondary=dict(windowDurationMins=10080))
        account = dict(type="chatgpt", planType="team", email="A")
        with patch.object(Path, "home", return_value=self.job), patch.object(limits, "metadata", field):
            limits.verify(account, data)
            with self.assertRaises(ValueError):
                limits.verify(dict(account, email="D"), data)

    def test_low_quota_precedes_unverified_route(self):
        self.auto_job()
        self.quota.return_value = pause_until([(0, 60), (98, 70)], 10)
        state = self.tick(dict(step=16, status="paused", checkpoint="abc", scope_paused=True))
        self.assertTrue(state["quota_paused"])
        self.subject.assert_not_called()
        self.run_task.assert_not_called()
        with patch.object(worker.time, "time", return_value=81):
            self.quota.return_value = 0
            self.subject.side_effect = worker.channel.Halt("scope_mismatch")
            self.assertEqual(self.tick(state)["reason"], "scope_mismatch")
            self.run_task.assert_not_called()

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
        self.assertEqual(self.alert.call_args_list, [call("pause", self.job), call("resume", self.job), call("done", self.job)])

    def test_unknown_then_failure(self):
        self.quota.side_effect = [TimeoutError(), 0]
        self.assertEqual(self.tick({"status": "queued"})["status"], "unknown")
        self.run_task.assert_not_called()
        self.run_task.side_effect = RuntimeError()
        state = self.tick({"status": "queued"})
        self.assertEqual(state["status"], "blocked")
        self.tick(state)
        self.run_task.assert_called_once()
        self.alert.assert_called_with("alert", self.job)

    def test_inflight_pause(self):
        self.run_task.return_value = 123
        self.assertEqual(self.tick({"status": "queued"})["retry"], 133)
        self.alert.assert_called_once_with("pause", self.job)
        with self.assertRaises(ValueError):
            pause_until([(1, 0), (3, 10)], 5)

    def test_interrupted_never_replay(self):
        state = self.tick({"status": "running", "step": 3})
        self.assertEqual((state["reason"], state["step"]), ("interrupted", 3))
        self.tick(state)
        self.run_task.assert_not_called()
        self.quota.assert_not_called()

    def test_pause_backoff(self):
        for msg, reason in [('401 Unauthorized', 'auth'), ('model_not_found', 'model'),
                            ('429 rate limit', 'limited'), ('server_is_overloaded', 'overload')]:
            self.run_task.side_effect = worker.channel.failure(msg + ' retry-after: 364')
            state = self.tick({"status": "queued", "step": 3})
            self.assertEqual((state["reason"], state["step"], state["retry"]), (reason, 3, 375))
            self.assertEqual(state["hold"], "manual-approval")
            self.tick(state)
            self.alert.assert_called_with("alert", self.job)
        self.assertEqual(self.run_task.call_count, 4)

    def test_route_required(self):
        self.quota.side_effect = worker.channel.Halt("api_pending")
        state = self.tick({"status": "queued"})
        self.assertEqual(state["reason"], "api_pending")
        self.run_task.assert_not_called()


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.result = self.path / "result"
        self.result.write_text("PT115_DONE")

    def test_unapproved_or_api_no_official_probe(self):
        with patch.object(worker.channel, "BASE", self.path), patch.object(worker.sp, "check_output") as probe:
            with self.assertRaisesRegex(worker.channel.Halt, "unapproved"):
                worker.quota()
            config = self.path / "approved.json"
            config.write_text('{"provider":"pt115_api","model":"test","subject":"fixture"}')
            config.chmod(0o600)
            with self.assertRaisesRegex(worker.channel.Halt, "api_pending"):
                worker.quota()
            probe.assert_not_called()

    def test_missing_end_or_failure_after_success(self):
        for events, reason in [([], "stream"), (['{"type":"response.failed"}'], "stream"),
                               (['{"type":"turn.completed","usage":{}}',
                                 '{"type":"error","message":"502 overloaded"}'], "overload")]:
            with self.assertRaisesRegex(worker.channel.Halt, reason):
                worker.channel.outcome(events, "", self.result, 0, {})

    def test_reject_credential_or_route_change(self):
        channel = worker.channel
        route = channel.Route("openai", "test", "user")
        fp = self.path / "route.sha256"
        fp.write_text(route.stamp())
        fp.chmod(0o600)
        channel.pin(self.path, route)
        with self.assertRaisesRegex(channel.Halt, "route"):
            channel.pin(self.path, channel.Route("openai", "test", "other"))
        fp.chmod(0o644)
        with self.assertRaisesRegex(channel.Halt, "permissions"):
            channel.pin(self.path, route)
        with patch.dict("os.environ", {"CPA_API_KEY":"fixture","OPENAI_API_KEY":"fixture"}):
            self.assertFalse({"OPENAI_API_KEY", "CPA_API_KEY"} & channel.environment(self.path).keys())

    def test_cli_errors_and_marker(self):
        for text, reason in [("Missing environment variable: CPA_API_KEY", "auth"),
                             ("model is not supported", "model")]:
            with self.assertRaisesRegex(worker.channel.Halt, reason):
                worker.channel.outcome([], text, self.result, 1, {})
        self.result.write_text("")
        with self.assertRaisesRegex(worker.channel.Halt, "marker"):
            worker.channel.outcome(['{"type":"turn.completed","usage":{}}'], "", self.result, 0, {})

    def test_approved_official_subject_and_job_pin(self):
        import hashlib
        channel = worker.channel
        subject = hashlib.sha256(b"example").hexdigest()
        config = self.path / "approved.json"
        config.write_text(json.dumps(dict(provider="openai", model="test", subject=subject)))
        config.chmod(0o600)
        auth = self.path / ".codex/auth.json"
        auth.parent.mkdir()
        auth.write_text('{"auth_mode":"chatgpt","tokens":{"account_id":"example"}}')
        auth.chmod(0o600)
        with patch.object(channel, "BASE", self.path), patch.object(Path, "home", return_value=self.path):
            route = channel.approved()
            self.assertIn('model_provider="openai"', channel.command(route, self.result))
            with self.assertRaisesRegex(channel.Halt, "route"):
                channel.pin(self.path, route)
            auth.write_text('{"auth_mode":"chatgpt","tokens":{"account_id":"another"}}')
            with self.assertRaisesRegex(channel.Halt, "subject"):
                channel.approved()

    def test_accounting_excludes_model_messages(self):
        audit = {}
        events = ['{"type":"item.completed","text":"private"}',
                  '{"type":"turn.completed","usage":{"input_tokens":17,"other":"private"}}']
        self.assertEqual(worker.channel.outcome(events, "", self.result, 0, audit), 0)
        self.assertEqual(audit, dict(exit=0, usage=dict(input_tokens=17)))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.gateway = worker.gateway
        self.job = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(self.gateway, 'CPA', self.job))
        (self.job/'secrets').mkdir()
        self.key = self.job/'secrets/client'
        self.key.write_text('fixture-key-only-for-tests')
        self.key.chmod(0o600)
        self.route, _ = self.gateway.route_and_key()
        (self.job/'logs').mkdir()
        self.log = self.job/'logs/main.log'
        self.log.touch()
        self.pos = self.gateway.position()
        self.path = self.job/'result'
        self.alert = self.enterContext(patch.object(worker, "alert"))

    def test_gateway_only(self):
        with patch.object(worker.channel, 'BASE', self.job), patch.object(worker.sp, 'check_output') as probe:
            config = self.job/'approved.json'
            config.write_text(json.dumps(vars(self.route)))
            config.chmod(0o600)
            probe.return_value = b"[[20, 4102444800], [98, 4102444900]]"
            with patch.object(worker, "QUEUE", self.job):
                self.assertEqual(worker.quota(), 4102444900)
            self.assertIn("--verified", probe.call_args.args[0])
            probe.reset_mock()
            args, env = self.gateway.setup(self.job, self.route, self.path)
            self.assertIn('model_provider="cpa"', args)
            self.assertIn('model_providers.cpa.base_url="http://127.0.0.1:8317/v1"', args)
            self.assertIn("model_providers.cpa.request_max_retries=0", args)
            self.assertIn("model_providers.cpa.stream_max_retries=0", args)
            self.assertNotIn(self.key.read_text(), str(args))
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertFalse((Path(env['CODEX_HOME'])/'auth.json').exists())
            self.key.write_text('another-fixture-key-for-tests')
            with self.assertRaisesRegex(worker.channel.Halt,'route'):
                worker.quota()
            probe.assert_not_called()

    def test_cooldown_bound_and_resume(self):
        state = dict(status='queued', step=5)
        with patch.object(worker, 'quota', return_value=0), patch.object(worker, 'execute') as run:
            run.side_effect = self.gateway.Retryable('overload', 327)
            for i in range(3):
                now = 1000+i*330
                with patch.object(worker.time,'time',return_value=now):
                    worker.tick(self.job,state)
                    state = json.loads((self.job/'state.json').read_text())
                    self.assertEqual(state['step'],5)
                    worker.tick(self.job,state)
                    self.assertEqual(run.call_count,i+1)
            self.assertEqual(state['hold'],'manual-approval')
            self.alert.assert_called_once()

    def test_200_with_upstream_error_never_replay_tool(self):
        import io
        self.log.write_text('[2026-12-13 03:39:51] [061df4e5] [warn ] 502 | upstream execution failed: server_is_overloaded "retry-after":"327"\n'
                            '[2026-12-13 03:39:51] [061df4e5] [info ] 200 | POST "/v1/responses"\n')
        line=b'{"type":"turn.failed","error":{"message":"at capacity"}}\n'
        with self.assertRaises(self.gateway.Retryable) as retried:
            self.gateway.outcome(self.pos,io.BytesIO(line),'',self.path,1,{})
        self.assertEqual(retried.exception.delay,327)
        with self.assertRaises(worker.channel.Halt) as halted:
            self.gateway.outcome(self.pos,io.BytesIO(b'{"type":"item.started"}\n'+line),'',self.path,1,{})
        self.assertNotIsInstance(halted.exception,self.gateway.Retryable)
        self.assertEqual(halted.exception.delay,327)

    def test_gateway_usage(self):
        import io
        self.log.write_text('[2026-12-13 03:50:43] [5f35bb52] [info ] 200 | POST "/v1/responses"\n')
        self.path.write_text("PT115_DONE")
        audit = {}
        self.assertEqual(self.gateway.outcome(self.pos,io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":8}}\n'),
                                              '',self.path,0,audit),0)
        self.assertEqual(audit['window_id'],'5f35bb52')
