"""只用模拟 Telegram 消息，不接触实验室密钥。"""
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = spec_from_file_location("lab_notify", Path(__file__).resolve().parents[1] / "tools/lab/notify.py")
notify = module_from_spec(spec)
spec.loader.exec_module(notify)


class LabNotifyTest(unittest.TestCase):
    def test_only_matching_private_sender(self):
        def message(kind, sender, text):
            return {"message": {"chat": {"type": kind, "id": 123}, "from": {"id": sender}, "text": text}}
        updates = [message("group", 123, "code"), message("private", 124, "code"),
                   message("private", 123, "wrong")]
        self.assertIsNone(notify.recipient(updates, "code"))
        self.assertEqual(notify.recipient(updates + [message("private", 123, "code")], "code"), 123)

    def test_only_fixed_text(self):
        with patch.object(notify, "call", return_value={"chat": {"id": 123}}) as api:
            notify.send("mock", 123, "approval", "live")
            self.assertEqual(api.call_args.kwargs, {"chat_id": 123, "text": "PT115 · 真实网页\n需要你在 Codex 中确认操作权限"})
            with self.assertRaises(KeyError):
                notify.send("mock", 123, "approval", "raw log")
            api.assert_called_once()

    def test_failed_delivery_does_not_bind(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(notify, "CONFIG", Path(tmp) / "config"), \
                patch.object(notify.sys.stdin, "isatty", return_value=True), \
                patch.object(notify.getpass, "getpass", return_value="mock"), \
                patch.object(notify, "recipient", return_value=123), patch("builtins.print"), \
                patch.object(notify, "call", side_effect=[{"username": "mock"}, {}, [], TimeoutError()]):
            with self.assertRaises(TimeoutError):
                notify.pair()
            self.assertFalse(notify.CONFIG.exists())


class MilestoneTests(unittest.TestCase):
    def setUp(self):
        self.job = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.job / "work/docs/BACKGROUND_PROGRESS.md"
        self.path.parent.mkdir(parents=True)
        self.path.write_text("## 2026-12-12 · G4 第一步 · 跨页\n403 项全部通过\n私有数据不发送")
        self.send = self.enterContext(patch.object(notify, "deliver"))

    def test_one_per_stage(self):
        notify.deliver_worker(self.job, "summary", {})
        self.path.write_text(self.path.read_text() + "\n## G4 第二步 · 正式库\n")
        notify.deliver_worker(self.job, "passed", {})
        self.send.assert_called_once()
        self.path.write_text(self.path.read_text() + "\n## G5 第一步 · 未知文本\n")
        notify.deliver_worker(self.job, "passed", {})
        notify.deliver_worker(self.job, "passed", {})
        self.assertEqual(self.send.call_count, 2)
        text = self.send.call_args.kwargs["text"]
        for word in ("G4", "G5", "403", "正式库"):
            self.assertIn(word, text)
        for word in ("私有数据", "未知文本"):
            self.assertNotIn(word, text)

    def test_failure_does_not_consume_stage(self):
        self.send.side_effect = [TimeoutError, None]
        with self.assertRaises(TimeoutError):
            notify.deliver_worker(self.job, "passed", {})
        notify.deliver_worker(self.job, "passed", {})
        self.assertEqual(self.send.call_count, 2)

    def test_silent_intermediate_events_and_separate_block(self):
        with patch.object(notify, "CONFIG", self.job / "absent"), patch.object(notify.os, "umask"):
            for name in ("working", "start", "pause", "resume"):
                self.assertIsNone(notify.main([name, "worker"]))
        notify.deliver_worker(self.job, "passed", {})
        (self.job / "state.json").write_text('{"status":"blocked","reason":"TimeoutError"}')
        for _ in range(2):
            notify.deliver_worker(self.job, "alert", {})
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("30 分钟", self.send.call_args.kwargs["text"])

    def test_channel_alarm_is_redacted_and_deduplicated(self):
        for reason in ("auth", "overload", "overload", "route"):
            (self.job / "state.json").write_text(json.dumps(dict(status="blocked", reason=reason,
                                                                 retry=1797101048, raw="私有数据")))
            notify.deliver_worker(self.job, "alert", {})
        self.assertEqual(self.send.call_count, 3)
        for sent in self.send.call_args_list:
            self.assertIn("已保留工作副本", sent.kwargs["text"])
            self.assertNotIn("私有数据", sent.kwargs["text"])
