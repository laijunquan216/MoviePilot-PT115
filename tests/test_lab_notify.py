"""只用模拟 Telegram 消息，不接触实验室密钥。"""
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
