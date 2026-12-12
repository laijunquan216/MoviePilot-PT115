"""仅测试新增首请求保护，不访问网络或真实凭据。"""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools/worker"), *sys.path]):
    import project_probe as probe


class ProbeTest(unittest.TestCase):
    def test_terminal(self):
        delta = dict(type="response.output_text.delta", delta="PT115_OK")
        end = dict(type="response.completed", response=dict(status="completed", model=probe.MODEL,
                   usage=dict(input_tokens=12, output_tokens=4)))
        def stream(*events):
            return io.BytesIO(b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events))
        report = {}
        probe.consume(stream(delta, end), report)
        self.assertEqual(report["output_tokens"], 4)
        for events in ((delta,), (delta, dict(type="response.failed")), (delta, end, end), (end,)):
            with self.assertRaises(ValueError):
                probe.consume(stream(*events), {})

    def test_no_authorization(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(probe.http.client, "HTTPSConnection") as conn:
            with self.assertRaises((ValueError, KeyError)):
                probe.main()
            conn.assert_not_called()

    def test_one_attempt_even_after_429(self):
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CREDENTIALS_DIRECTORY":tmp}), \
                patch.object(probe, "restrict_tcp"), patch.object(probe.http.client, "HTTPSConnection") as conn:
            root = Path(tmp)
            fake = "sk-dummy-not-valid"
            (root/"probe-key").write_text(fake)
            (root/"approval.json").write_text(json.dumps(dict(model=probe.MODEL, host=probe.HOST,
                key_sha256=probe.hashlib.sha256(fake.encode()).hexdigest(),
                expires=probe.time.time()+100, scope="one-responses-request")))
            for f in root.iterdir():
                f.chmod(0o600)
            response = conn.return_value.getresponse.return_value
            response.status = 429
            response.getheader.side_effect = {"retry-after":"305"}.get
            with patch.object(Path, "cwd", return_value=root):
                with self.assertRaises(ValueError):
                    probe.main()
                with self.assertRaises(FileExistsError):
                    probe.main()
            conn.return_value.request.assert_called_once()
            log = (root/"attempt.jsonl").read_text()
            self.assertNotIn(fake, log)
            self.assertEqual(json.loads(log.splitlines()[-1])["retry-after"], "305")
