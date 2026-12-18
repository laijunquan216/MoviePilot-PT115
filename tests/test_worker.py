"""独立后台的双额度与异常控制，不联网。"""
import json
from pathlib import Path
import tempfile
import sys
import unittest
import inspect
from unittest.mock import patch, call

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools/worker"), *sys.path]):
    import limits
    import worker
    import progress
    from limits import pause_until


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name)
        self.enterContext(patch.object(worker.outbox, "ROOT", self.job / "test-outbox"))
        self.alert = self.enterContext(patch.object(worker, "alert"))
        self.run_task = self.enterContext(patch.object(worker, "execute", return_value=0))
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
        self.signature = self.enterContext(patch.object(worker, "work_signature", return_value="tree"))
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

    def test_stage_boundary_queues_next_stage_instead_of_halt(self):
        self.job = self.job / "stage-job"
        self.job.mkdir()
        worker.advance(self.job, {"status": "queued", "step": 15, "stage": 0})
        state = json.loads((self.job / "state.json").read_text())
        self.assertEqual(state["status"], "queued")
        self.assertEqual((state["step"], state["stage"], state["stage_transition"]), (16, 1, True))

    def test_previous_scope_pause_resumes_after_route_checks(self):
        self.auto_job()
        state = self.tick(dict(step=16, status="paused", checkpoint="abc",
                               scope_paused=True, reason="scope_mismatch"))
        worker.channel.pin.assert_called_once()
        self.run_task.assert_called_once()
        self.assertEqual(state["step"], 17)
        self.alert.assert_any_call("resume", self.job)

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

    def test_manual_hold_survives_reset(self):
        worker.tick(self.job, {"status": "queued", "hold": "manual-approval", "retry": 0})
        self.run_task.assert_not_called()
        self.alert.assert_not_called()

    def test_no_monitor(self):
        self.auto_job()
        with patch.object(limits, "windows", side_effect=AssertionError):
            state = self.tick(dict(status="queued", checkpoint="abc"))
        self.run_task.assert_called_once()
        self.assertEqual(state["status"], "pending_acceptance")

    def test_qwen_optional(self):
        q = worker.qwen
        with patch.object(q, "WORK", self.job/"work"), patch.object(q, "git", return_value="tests/test_package_plan.py"), patch.object(q,"prepare",return_value=("abc",b"")):
            with patch.object(worker.sp, "check_output", side_effect=TimeoutError):
                self.assertEqual(worker.assistant_report(self.job,{}),"")
            report=dict(commit="abc",review=[],tests=["example"],cached=True,usage={})
            with patch.object(worker.sp,"check_output",return_value=json.dumps(report)):
                self.assertIn("example",worker.assistant_report(self.job,dict(checkpoint="abc")))
                self.assertEqual(worker.assistant_report(self.job,dict(checkpoint="other")),"")

    def test_qwen_triage_only_last_unresolved_unittest(self):
        log = self.job / "result-123.jsonl"
        def turn(code):
            item = dict(type="command_execution", command="python3 -m unittest test_package_plan",
                        exit_code=code, aggregated_output="FAIL: test_x (example)\nAssertionError: private\nFAILED (failures=1)")
            return json.dumps(dict(type="item.completed", item=item)) + "\n"
        log.write_text(turn(1))
        report = dict(commit="abc", review=[], tests=["复核输入"], cached=False, usage={}, seconds=3)
        with patch.object(worker.qwen, "WORK", self.job/"work"), patch.object(
                worker.sp, "check_output", return_value=json.dumps(report)) as send:
            result = worker.assistant_report(self.job, dict(checkpoint="abc"))
            self.assertIn("复核输入", result)
            self.assertIn("--log", send.call_args.args[0])
            self.assertEqual(send.call_args.kwargs["input"], b"FAIL: test_x\nAssertionError:")
            send.assert_called_once()
        log.write_text(turn(1) + turn(0))
        self.assertEqual(worker.failed_tests(self.job, {}), b"")
        self.assertEqual(worker.failed_tests(self.job, {"fix":"g7 ['test_custom'] private"}), b"FAIL: test_custom")

    def test_qwen_assist_single_call_and_audit(self):
        report = dict(commit="abc", review=[], tests=["零值"], draft=["self.assertFalse(value)"],
                      note=["校验零值"], refactor=[], cached=True, usage={}, seconds=12)
        with patch.object(worker.qwen, "WORK", self.job/"work"), patch.object(
                worker.qwen, "git", return_value="tests/test_package_plan.py"), patch.object(
                worker.qwen, "prepare", return_value=("abc", b"")), patch.object(
                worker.sp, "check_output", return_value=json.dumps(report)) as send:
            result = worker.assistant_report(self.job, dict(checkpoint="abc"))
            send.assert_called_once()
            self.assertIn("--assist", send.call_args.args[0])
            self.assertIn("非可信", result)
            self.assertIn("self.assertFalse", result)
            audit = json.loads((self.job / "channel.jsonl").read_text())
            self.assertEqual(audit["fields"], ["tests", "draft", "note"])
            self.assertEqual(audit["seconds"], 0)
            self.assertNotIn("self.assertFalse", json.dumps(audit))

    def test_execution_failure(self):
        self.run_task.side_effect = RuntimeError()
        state = self.tick({"status": "queued"})
        self.assertEqual(state["status"], "cooldown")
        self.tick(state)
        self.run_task.assert_called_once()

    def test_interrupted_never_replay(self):
        state = self.tick({"status": "running", "step": 3})
        self.assertEqual((state["reason"], state["step"]), ("interrupted", 3))
        self.tick(state)
        self.run_task.assert_not_called()

    def test_safety_and_transient_failures_are_distinguished(self):
        for reason in ("auth",):
            self.run_task.side_effect = worker.channel.Halt(reason)
            worker.tick(self.job, {"status": "queued", "step": 3})
            saved = json.loads((self.job/"state.json").read_text())
            self.assertEqual((saved["reason"], saved["hold"]), (reason, "manual-approval"))
        for reason in ("model", "limited"):
            self.run_task.side_effect = worker.channel.Halt(reason)
            worker.tick(self.job, {"status": "queued", "step": 3})
            saved = json.loads((self.job/"state.json").read_text())
            self.assertEqual(saved["status"], "cooldown")
        self.assertEqual(self.run_task.call_count, 3)

    def test_route_required(self):
        self.auto_job()
        worker.channel.approved.side_effect = worker.channel.Halt("api_pending")
        state = self.tick({"status":"queued"})
        self.assertEqual(state["reason"], "api_pending")
        self.run_task.assert_not_called()

    def test_noninteractive_command_disables_approval_prompt(self):
        route = worker.channel.Route("cpa", "gpt-test", "subject")
        args = worker.channel.command(route, self.job / "result.txt")
        self.assertIn('approval_policy="never"', args)
        self.assertIn('approvals_reviewer="auto_review"', args)

    def test_prompt_explains_controller_owned_runtime(self):
        job = self.job / "prompt-job"
        job.mkdir()
        (job / "state.json").write_text(json.dumps({"status": "queued"}))
        (job / "task").write_text("测试提示")
        (job / "base").write_text("abc")
        (job / "route.sha256").write_text("x")
        # The path is injected by execute after route validation. Verify the
        # controller-owned runtime guidance remains in the source contract.
        self.assertIn("controller-owned", inspect.getsource(worker.execute))

    def test_route_failure_rebinds_after_worker_restart(self):
        self.auto_job()
        route = worker.channel.Route("cpa", "model", "subject")
        self.enterContext(patch.object(worker.channel, "approved", return_value=route))
        worker.auto_recover_or_skip(self.job, {"status": "queued", "step": 1}, "route", 1)
        state = json.loads((self.job / "state.json").read_text())
        self.assertEqual(state["status"], "queued")
        self.assertTrue((self.job / "route.sha256").read_text())

    def test_signature_includes_staged_unstaged_and_new_files(self):
        work = self.job / "work"
        worker.sp.run(["git", "init", "-q", str(work)], check=True)
        snapshots = [worker.work_signature(self.job)]
        file = work / "test.py"
        file.write_text("one")
        snapshots.append(worker.work_signature(self.job))
        file.write_text("two")
        snapshots.append(worker.work_signature(self.job))
        worker.sp.run(["git", "add", "test.py"], cwd=work, check=True)
        snapshots.append(worker.work_signature(self.job))
        file.write_text("three")
        snapshots.append(worker.work_signature(self.job))
        self.assertEqual(len(set(snapshots)), 5)

    def test_quota_persistent_half_hour_until_success(self):
        self.auto_job()
        limited = worker.channel.Halt("limited")
        self.run_task.side_effect = [limited, worker.gateway.Retryable("limited", 60)] * 4 + [0]
        state = dict(status="queued", checkpoint="abc", step=263)
        for i in range(8):
            now = 10 + i * 1800
            with patch.object(worker.time, "time", return_value=now):
                state = self.tick(state)
            self.assertEqual((state["reason"], state["retry"], state["attempts"]), ("limited", now + 1800, 0))
            self.assertNotIn("hold", state)
            with patch.object(worker.time, "time", return_value=now + 1799):
                state = self.tick(state)
            self.assertEqual(self.run_task.call_count, i + 1)
        with patch.object(worker.time, "time", return_value=state["retry"]):
            state = self.tick(state)
        self.assertEqual(state["status"], "pending_acceptance")
        self.assertNotIn("recovery_tree", state)
        self.assertNotIn("reason", state)

    def test_stream_cycles_and_work_change_hold(self):
        self.auto_job()
        self.run_task.side_effect = worker.channel.Halt("stream")
        state = dict(status="queued", checkpoint="abc", step=263)
        for n in range(1, 10):
            with patch.object(worker.time, "time", return_value=state.get("retry", 10)) as now:
                state = self.tick(state)
                self.assertEqual(state["retry"], now.return_value + 180)
            self.assertEqual(state["attempts"], n % 4)
            self.assertEqual(state["overload_paused"], n % 4 == 0)
            self.assertEqual(state["checkpoint"], "abc")
        self.signature.return_value = "external edit"
        with patch.object(worker.time, "time", return_value=state["retry"]):
            state = self.tick(state)
        self.assertEqual((state["reason"], state["hold"]), ("checkpoint", "manual-approval"))
        self.assertEqual(self.run_task.call_count, 9)

    def test_transition_and_auth_stop(self):
        self.auto_job()
        state = dict(status="queued", checkpoint="abc")
        self.run_task.side_effect = [worker.channel.Halt(r) for r in ("stream","limited","overload","auth")]
        for reason, seconds in (("stream",180),("limited",1800),("overload",180)):
            now = state.get("retry",10)
            with patch.object(worker.time, "time", return_value=now):
                state = self.tick(state)
            self.assertEqual((state["reason"],state["retry"]),(reason,now+seconds))
        with patch.object(worker.time, "time", return_value=state["retry"]):
            self.assertEqual(self.tick(state)["hold"], "manual-approval")

    def test_overload_resume_keeps_context_until_success(self):
        self.auto_job()
        def resume(job):
            running = json.loads((job / "state.json").read_text())
            self.assertEqual(running["reason"], "overload")
            self.assertFalse(running["overload_paused"])
            return 0
        self.run_task.side_effect = resume
        state = self.tick(dict(status="cooldown", checkpoint="abc", retry=10,
                               reason="overload", overload_paused=True, attempts=0))
        self.assertEqual(state["status"], "pending_acceptance")
        self.assertNotIn("reason", state)
        self.assertNotIn("retry", state)

    def test_overload_three_retries_pause_180_then_retries(self):
        self.auto_job()
        run = self.run_task
        run.side_effect = [worker.gateway.Retryable("overload", 360),
                           worker.gateway.Retryable("overload", 360),
                           worker.gateway.Retryable("overload", 360),
                           worker.channel.Halt("overload"),
                           worker.gateway.Retryable("overload", 360)]
        state = dict(step=241, status="queued", checkpoint="abc")
        for number, now in enumerate((10, 190, 370, 550), 1):
            with patch.object(worker.time, "time", return_value=now):
                worker.tick(self.job, state)
                state = json.loads((self.job/"state.json").read_text())
                self.assertEqual(state["status"], "cooldown")
                self.assertEqual(state["reason"], "overload")
                self.assertEqual(state["retry"], now + 180)
                self.assertNotIn("hold", state)
                self.assertEqual(state["attempts"], 0 if number == 4 else number)
                worker.tick(self.job, state)
                self.assertEqual(run.call_count, number)
        self.assertTrue(state["overload_paused"])
        self.assertEqual(state["overload_cycles"], 1)
        notices = list((self.job.parent/"test-outbox").glob("*.json"))
        self.assertEqual(len(notices), 1)
        notice = json.loads(notices[0].read_text())["text"]
        self.assertIn("3 次安全重试", notice)
        self.assertIn("180 秒后继续", notice)
        with patch.object(worker.time, "time", return_value=729):
            worker.tick(self.job, state)
        self.assertEqual(run.call_count, 4)
        self.assertEqual(json.loads((self.job/"state.json").read_text())["status"], "cooldown")
        with patch.object(worker.time, "time", return_value=730):
            worker.tick(self.job, state)
        self.assertEqual(run.call_count, 5)
        state = json.loads((self.job/"state.json").read_text())
        self.assertEqual((state["status"], state["retry"], state["attempts"]), ("cooldown", 910, 1))
        self.assertEqual(state["overload_cycles"], 1)



class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.result = self.path / "result"
        self.result.write_text("PT115_DONE")

    def test_unapproved_or_api_no_official_probe(self):
        with patch.object(worker.channel, "BASE", self.path), patch.object(worker.sp, "check_output") as probe:
            with self.assertRaisesRegex(worker.channel.Halt, "unapproved"):
                worker.channel.approved()
            config = self.path / "approved.json"
            config.write_text('{"provider":"pt115_api","model":"test","subject":"fixture"}')
            config.chmod(0o600)
            with self.assertRaisesRegex(worker.channel.Halt, "api_pending"):
                worker.channel.approved()
            probe.assert_not_called()

    def test_transient_classification(self):
        for text, reason in (("stream disconnected before completion: idle timeout waiting for SSE","stream"),
                             ("HTTP 429 Retry-After: 401","limited"), ("usage_limit_reached","limited"),
                             ("HTTP 403 quota exceeded","auth"), ("connection reset by peer","stream"),
                             ("upstream model error","upstream"), ("502 retry-after: 429","overload")):
            self.assertEqual(worker.channel.failure(text).reason, reason)
        events = ['{"type":"error","message":"stream disconnected"}',
                  '{"type":"turn.failed","error":"usage_limit_reached"}']
        with self.assertRaisesRegex(worker.channel.Halt, "limited"):
            worker.channel.outcome(events, "", self.result, 1, {})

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
                worker.channel.approved()
            probe.assert_not_called()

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

    def test_stream_with_single_gateway_429_after_tool(self):
        import io
        self.log.write_text('[2026-12-13 03:39:51] [061df4e5] [warn ] 429 | upstream execution failed: rate_limit\n'
                            '[2026-12-13 03:39:51] [061df4e5] [info ] 200 | POST "/v1/responses"\n')
        line=b'{"type":"item.started"}\n{"type":"turn.failed","error":"idle timeout"}\n'
        with self.assertRaisesRegex(worker.channel.Halt, "limited") as halted:
            self.gateway.outcome(self.pos,io.BytesIO(line),'',self.path,1,{})
        self.assertNotIsInstance(halted.exception,self.gateway.Retryable)

    def test_completed_turn_after_quota_warning(self):
        import io
        prefix = '[2026-12-16 04:22:42] [db71943d] '
        warning = prefix + '[warn ] [source] 429 | upstream execution failed: usage_limit_reached\n'
        success = prefix + '[info ] [source] 200 | POST "/v1/responses"\n'
        other = success.replace("db71943d", "43314d1a")
        completed = b'{"type":"item.started"}\n{"type":"turn.completed","usage":{"input_tokens":8}}\n'
        for marker, expected in (("PT115_NEXT", -2), ("PT115_DONE", 0)):
            self.path.write_text(marker)
            for posts in (success, success + other):
                audit = {}
                self.log.write_text(warning + posts)
                self.assertEqual(self.gateway.outcome(self.pos, io.BytesIO(completed), "", self.path, 0, audit), expected)
                self.assertTrue(audit["quota_continued"])
                self.assertEqual(audit["window_errors"], ["429"])
        for bad in (warning + success.replace("200 |", "429 |") + other,
                    warning + success + success,
                    warning + warning.replace("429 |", "403 |") + success):
            self.log.write_text(bad)
            with self.assertRaisesRegex(worker.channel.Halt, "audit_gap"):
                self.gateway.outcome(self.pos, io.BytesIO(completed), "", self.path, 0, {})

    def test_quota_http_200_does_not_override_failed_turn(self):
        import io
        self.log.write_text('[2026-12-16 04:22:42] [db71943d] [warn ] 429 | upstream execution failed: usage_limit_reached\n'
                            '[2026-12-16 04:22:52] [db71943d] [info ] 200 | POST "/v1/responses"\n')
        self.path.write_text("PT115_NEXT")
        for code, events, reason in (
                (1, b'{"type":"item.started"}\n{"type":"turn.failed","error":"usage_limit_reached"}\n', "limited"),
                (0, b'{"type":"turn.failed","error":"unauthorized"}\n', "auth"),
                (0, b'{"type":"item.started"}\n', "limited")):
            audit = {}
            with self.assertRaisesRegex(worker.channel.Halt, reason):
                self.gateway.outcome(self.pos, io.BytesIO(events), "", self.path, code, audit)
            self.assertNotIn("quota_continued", audit)

    def test_strict_protocol_replay(self):
        import io, json
        prefix = '[2026-12-16 04:22:42] [db71943d] '
        warning = prefix + '[warn ] upstream execution failed: stream error: stream ID 1; PROTOCOL_ERROR; received from peer\n'
        success = prefix + '[info ] 200 | POST "/v1/responses"\n'
        events = [{'type':'thread.started'}, {'type':'turn.started'},
                  {'type':'item.completed','item':{'type':'agent_message','text':'PT115_DONE'}},
                  {'type':'turn.completed','usage':{'output_tokens':7}}]
        self.path.write_text("PT115_DONE")
        def replay(rows, data=events):
            self.log.write_text(rows)
            raw = b''.join(json.dumps(e).encode()+b'\n' for e in data)
            return self.gateway.outcome(self.pos,io.BytesIO(raw),'',self.path,0,{})
        self.assertEqual(replay(warning+success),0)
        for bad in [warning,success+warning,warning*2+success,warning+success*2,
                    warning+success.replace("200","401"), warning.replace("db71943d","bad")+success,
                    warning.replace("PROTOCOL_ERROR","unknown")+success]:
            with self.assertRaises(worker.channel.Halt):
                replay(bad)
        for bad in [events[:-1],events[1:],events[:2]+events[3:]]:
            with self.assertRaises(worker.channel.Halt):
                replay(warning+success,bad)
        self.path.write_text('PT115_NEXT')
        with self.assertRaises(worker.channel.Halt):
            replay(warning+success)

    def test_repair_budget(self):
        history={}
        for i in range(3):
            self.assertTrue(worker.recovery.plan(history,'build',bytes([i])))
            self.assertIsNone(worker.recovery.plan(history,'build',bytes([i])))
        self.assertIsNone(worker.recovery.plan(history,'build',b'four'))
        self.assertTrue(worker.recovery.plan(history,'database',b'four'))

    def test_gateway_usage(self):
        import io
        self.log.write_text('[2026-12-13 03:50:43] [5f35bb52] [info ] 200 | POST "/v1/responses"\n')
        self.path.write_text("PT115_DONE")
        audit = {}
        self.assertEqual(self.gateway.outcome(self.pos,io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":8}}\n'),
                                              '',self.path,0,audit),0)
        self.assertEqual(audit['window_id'],'5f35bb52')

class FiniteProgressTests(unittest.TestCase):
    def test_next_dispatches_real_checks(self):
        for marker in ('PT115_NEXT', 'PT115_DONE'):
            self.assertEqual(progress.action(3, marker, True, True), 'verify')
            self.assertEqual(progress.action(4, marker, True, False), 'partial')
            self.assertEqual(progress.action(4, marker, False, True), 'idle')
        with self.assertRaises(ValueError):
            progress.action(3, 'unknown', True, True)

    def test_unique_evidence_and_no_progress_cutoff(self):
        high, idle = {}, 0
        for fixed in range(1,4):
            high, gained, idle = progress.assess(high, {'baseline_fixed': fixed}, idle)
            self.assertEqual(gained, ['baseline_fixed'])
            self.assertEqual(idle, 0)
        for _ in range(3):
            high, gained, idle = progress.assess(high, {'baseline_fixed':3, 'commits':8, 'tests':101}, idle)
            self.assertFalse(gained)
        self.assertEqual(idle, 3)
        high, gained, idle = progress.assess(high, {'native':1,'objects':51,'included':36}, idle)
        self.assertEqual(idle, 0)
        self.assertEqual(set(gained), {'native','objects','included'})
