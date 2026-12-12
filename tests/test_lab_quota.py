"""额度保护的边界与缺测情形，不读取真实会话。"""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
import unittest

spec = spec_from_file_location("quota", Path(__file__).resolve().parents[1] / "tools/lab/quota.py")
quota = module_from_spec(spec)
spec.loader.exec_module(quota)


class QuotaTests(unittest.TestCase):
    def result(self, primary, secondary, now=1000):
        sample = ("1970-01-01T00:16:40Z",
                  {"primary": dict(used_percent=primary, resets_at=2000),
                   "secondary": dict(used_percent=secondary, resets_at=5000)})
        with redirect_stdout(StringIO()) as out:
            code = quota.check(sample, now)
        return code, out.getvalue()

    def test_threshold(self):
        self.assertEqual(self.result(97.9, 97)[0], 0)
        for primary, secondary, reset in [(98, 70, 2000), (0, 98, 5000), (99, 100, 5000)]:
            code, out = self.result(primary, secondary)
            self.assertEqual(code, 75)
            self.assertIn(f"pause_until {reset}", out)

    def test_no_assumption_of_reset(self):
        self.assertEqual(quota.check(None, 1000), 2)
        self.assertEqual(self.result(10, 20, now=1400)[0], 2)
        self.assertEqual(self.result(98, 20, now=2000)[0], 2)
