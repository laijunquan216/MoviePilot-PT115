"""只用合成差异和模拟 HTTP，无需真实 Qwen。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.worker import qwen


def response():
    return {"choices": [{"finish_reason": "stop", "message": {
        "content": '{"review":[],"tests":["位置晚于核验时间应拒绝"]}'}}],
        "usage": {"prompt_tokens": 87, "completion_tokens": 30}}


class QwenTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(qwen, "CACHE", Path(root) / "cache"))

    def test_files(self):
        with patch.object(qwen, "git") as git:
            for p in ("../settings", "runtime/test.py", "tests/test_package_../x.py", ".env"):
                with self.assertRaises(ValueError):
                    qwen.prepare([p])
            git.assert_not_called()

    def test_skip(self):
        for diff in ("", "+password='x'", "+x = '/home/me/data'", "x"*16001,
                     "new file mode 120000\n+../../data", "Binary files differ"):
            with patch.object(qwen, "git", side_effect=["rev", diff]), self.assertRaises(ValueError):
                qwen.prepare(["tests/test_package_plan.py"])

    def test_request_cache(self):
        with patch.object(qwen, "git", side_effect=["rev", "+value = 120000"]):
            rev, body = qwen.prepare(["tests/test_package_plan.py"])
        with patch.object(qwen.http.client, "HTTPConnection") as connection:
            client = connection.return_value
            res = client.getresponse.return_value
            res.status = 200
            res.read.side_effect = [json.dumps(v).encode() for v in (
                {"data": [{"id": qwen.MODEL}]}, response())]
            result = qwen.review(18080, rev, body)
            self.assertFalse(result["cached"])
            self.assertEqual(result["usage"]["prompt_tokens"], 87)
            self.assertTrue(qwen.review(18080, rev, body)["cached"])
            self.assertEqual(connection.call_count, 2)
            self.assertEqual(connection.call_args.args, ("127.0.0.1", 18080))
            self.assertEqual(client.request.call_args.args[:3], ("POST", "/v1/chat/completions", body))
            self.assertNotIn("120000", next(qwen.CACHE.glob("*.json")).read_text())

    def test_unknown_model(self):
        with patch.object(qwen, "api", return_value={"data": []}) as api:
            with self.assertRaises(ValueError):
                qwen.review(8080, "rev", b"diff")
            api.assert_called_once_with(8080, "models")

    def test_bad_reply(self):
        for text in ("{}", "bad", '{"review":[],"tests":[]}', '{"review":[],"tests":["a\\nb"]}'):
            data = response()
            data["choices"][0]["message"]["content"] = text
            with self.assertRaises(ValueError):
                qwen.parse(data)

    def test_truncation(self):
        data = response()
        data["choices"][0]["finish_reason"] = "length"
        with patch.object(qwen, "api", side_effect=[{"data": [{"id": qwen.MODEL}]}, data]):
            with self.assertRaises(ValueError):
                qwen.review(8080, "rev", b"diff")
        self.assertFalse(list(qwen.CACHE.glob("*.json")))

    def test_redirect(self):
        with patch.object(qwen.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value.status = 307
            with self.assertRaises(ValueError):
                qwen.check(8080)
            self.assertEqual(conn.call_count, 1)

    def test_log_summary(self):
        log = (b'FAIL: test_example (module.name)\n'
               b'  File "/home/user/package_compare.py", line 7, in compare\n'
               b'AssertionError: private media information\nCookie: abc\n')
        with patch.object(qwen, "git", return_value="rev"):
            _, body = qwen.prepare_log(log)
        request = json.loads(body)
        self.assertEqual(request["messages"][1]["content"],
                         "FAIL test_example\npackage_compare.py 7 compare\nAssertionError")
        self.assertEqual(request["max_tokens"], 768)
        self.assertEqual(request["model"], "qwen4-35b-a3b")

    def test_reject_raw_logs(self):
        for data in (b"x"*65537, b"Cookie: abc", b"ERROR: test_secret"):
            with self.assertRaises(ValueError):
                qwen.prepare_log(data)

    def test_assist_compact_and_validate_all(self):
        with patch.object(qwen, "git", side_effect=["rev", "+x = 1"]):
            _, body = qwen.prepare(["tests/test_package_plan.py"], assist=True)
        request = json.loads(body)
        self.assertIn("draft", request["messages"][0]["content"])
        self.assertEqual(request["max_tokens"], 768)
        data = response()
        values = dict(review=[], tests=["输入零", "输入一"], draft=["self.assertEqual(x, 0)"],
                      refactor=[], note=["限制输入范围"])
        def parse():
            data["choices"][0]["message"]["content"] = json.dumps(values)
            return qwen.parse(data, assist=True)
        self.assertEqual(parse()["tests"], ["输入零"])
        values["draft"] = "self.assertEqual(x, 0)"
        self.assertEqual(parse()["draft"], [values["draft"]])
        values["draft"] = "Cookie: private"
        with self.assertRaises(ValueError):
            parse()
        values["draft"] = ["self.assertEqual(x, 0) # 输入一"]
        self.assertEqual(parse()["draft"], [])
        values["tests"].append("Cookie: private")
        with self.assertRaises(ValueError):
            parse()
        values["tests"] = ["输入零"]
        values["command"] = []
        with self.assertRaises(ValueError):
            parse()

    def test_summary_roundtrip(self):
        raw = (b'ERROR: test_example (module.name)\n'
               b'  File "/home/private/package_plan.py", line 7, in check\n'
               b'ValueError: Cookie: private')
        cleaned = qwen.log_excerpt(raw).encode()
        self.assertNotIn(b"private", cleaned)
        self.assertEqual(qwen.log_excerpt(raw, compact=True),
                         qwen.log_excerpt(cleaned, compact=True))
