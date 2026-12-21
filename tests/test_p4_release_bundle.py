import hashlib
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BUILDER_PATH = ROOT / "tools" / "build-v040-candidate.py"


def load_builder():
    spec = importlib.util.spec_from_file_location("build_v040_candidate", BUILDER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class P4ReleaseBundleTests(unittest.TestCase):
    def test_version_consistency_and_deterministic_bundle_build(self):
        builder = load_builder()
        self.assertEqual(builder.verify_version_consistency(ROOT), "0.9.12")
        with TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "run1"
            out2 = Path(tmp) / "run2"
            m1 = builder.build_candidate(ROOT, out1)
            m2 = builder.build_candidate(ROOT, out2)
            self.assertEqual(m1["sha256"], m2["sha256"])
            self.assertEqual(m1["file_count"], m2["file_count"])

            bundle = out1 / m1["bundle"]
            self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), m1["sha256"])
            sha_line = (out1 / f"{m1['bundle']}.sha256").read_text(encoding="utf-8").strip()
            self.assertEqual(sha_line, f"{m1['sha256']}  {m1['bundle']}")

            with ZipFile(bundle) as zf:
                names = set(zf.namelist())
                self.assertIn("package.v3.json", names)
                self.assertIn("plugins.v3/pt115orchestrator/__init__.py", names)
                self.assertIn("plugins.v3/pt115orchestrator/core_config.py", names)
                self.assertIn("plugins.v3/pt115orchestrator/core_mp_adapter.py", names)
                self.assertIn("plugins.v3/pt115orchestrator/core_ledger.py", names)
                self.assertIn("plugins.v3/pt115orchestrator/core_executor.py", names)
                self.assertIn("plugins.v3/pt115orchestrator/dist/assets/remoteEntry.js", names)
                self.assertFalse(any("__pycache__" in n or "node_modules" in n or "runtime/" in n for n in names))
