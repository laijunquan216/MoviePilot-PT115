"""用固定宿主的启动、选源和安装收据源码验证 V0.2.4 恢复路径。"""
from contextlib import closing
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import load_plugin

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location("recovery", ROOT / "tools/pt115-nas-v024-recover.py")
tool = module_from_spec(spec)
spec.loader.exec_module(tool)
BUNDLE = ROOT / "data/research/115-native/v024/publication/redownload" / tool.BUNDLE
if "PT115_CANDIDATE_BUNDLE" in os.environ:
    BUNDLE = Path(os.environ["PT115_CANDIDATE_BUNDLE"])
PLUGIN, _ = load_plugin()


def fixture_db(directory):
    store = PLUGIN.Store(directory / "pt115.sqlite3")
    store.start()
    index = PLUGIN.cloud_index
    with store.write() as db:
        index.register_roots(db, (index.Root("fixture", "10", "/single", "library", "/strm"),
                                  index.Root("fixture", "20", "/many", "package")), native=True)
        for root in db.execute("SELECT * FROM cloud_roots"):
            native = db.execute("SELECT 1 FROM cloud_native_scopes WHERE scope_id=?", (root["scope_id"],)).fetchone()
            for j in range(1 if root["path"] == "/single" else 201):
                digest = f"{500+j:040x}" if j != 199 else f"{500:040x}"
                if root["path"] == "/single":
                    digest = f"{300:040x}"
                entry = index.Item(str(int(root["provider_id"])*1000+j), root["provider_id"], "file",
                                   root["path"] + "/" + str(j), 1024, 1, digest,
                                   sha1_source="host_u115_open_list" if native else None)
                index.observe(db, root, entry, 1)
            if native:
                db.execute("INSERT OR IGNORE INTO cloud_scope_accounts VALUES (?,?,?,0)",
                           (root["scope_id"], "fixture-account", 1))
        for i in range(1, 10):
            db.execute("""
                INSERT INTO cloud_scans(id,root_id,target_id,target_path,mode,state,requested_at,updated_at,coverage_level)
                SELECT ?,id,provider_id,path,'rescan','complete',1,2,2 FROM cloud_roots WHERE id=2
            """, (i,))
        PLUGIN.Store.cursor(db, "115:/fixture.log:900", json.dumps({"generation": 1, "offset": 22}), 1)
    return store


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = fixture_db(self.root)
        self.addCleanup(self.store.stop)
        self.bundle = BUNDLE.read_bytes()
        self.files = tool.bundle_files(self.bundle)

    def test_v7_snapshot_includes_uncheckpointed_wal_and_comparison(self):
        live = self.root / "pt115.sqlite3"
        saved = self.root / "saved.sqlite3"
        with closing(sqlite3.connect(live)) as writer, patch.object(tool, "DATABASE", live):
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE source_streams SET cursor=?",
                           (json.dumps({"generation": 1, "offset": 28}),))
            writer.commit()
            self.assertGreater(live.with_suffix(".sqlite3-wal").stat().st_size, 0)
            with saved.open("wb") as target:
                tool.snapshot(target)
        with tool.read_db(saved) as db:
            report = tool.cloud_report(db)
            self.assertEqual(report["native_sha1"], [202, 202])
            self.assertEqual(report["duplicate_member_counts"], [2])
            self.assertEqual(report["tables"], 27)
            self.assertEqual(len(report["scans"]), 9)
            cursor = json.loads(db.execute("SELECT cursor FROM source_streams").fetchone()[0])
            self.assertEqual(cursor["offset"], 28)
        with tool.read_db(live) as db:
            self.assertEqual(tool.compare_snapshot(db, saved)["cursors"]["unchanged"], 1)
        with self.store.write() as db:
            db.execute("UPDATE source_streams SET cursor=?",
                       (json.dumps({"generation": 1, "offset": 4}),))
        with tool.read_db(live) as db, self.assertRaisesRegex(tool.Stop, "偏移回退"):
            tool.compare_snapshot(db, saved)

    def test_repository_idempotence_and_conflict_rejection(self):
        repo = self.root / "candidate"
        other = self.root / "other"
        other.mkdir()
        (other / "package.v3.json").write_text("{}")
        with patch.object(tool, "REPO", repo):
            tool.stage_repo(self.files)
            tool.stage_repo(self.files)
            tool.check_registered_paths([str(repo), str(other)])
            with patch.object(tool, "CONFIG", self.root):
                env = self.root / "app.env"
                env.write_text("OTHER='fixture'\n" + tool.SETTING + "='" + str(repo) + "'\n")
                tool.check_persistence(str(repo))
                env.write_text("OTHER='fixture'\n")
                with self.assertRaisesRegex(tool.Stop, "app.env"):
                    tool.check_persistence(str(repo))
            (other / "package.v3.json").write_text(json.dumps({tool.PLUGIN: {"version": "0.2.2"}}))
            with self.assertRaisesRegex(tool.Stop, "同 ID"):
                tool.check_registered_paths([str(repo), str(other)])
            with patch.object(tool, "CONFIG", self.root):
                env = self.root / "app.env"
                env.write_text("OTHER='fixture'\n" + tool.SETTING + "='" + str(repo) + "'\n")
                tool.check_persistence(str(repo))
                env.write_text("OTHER='fixture'\n")
                with self.assertRaisesRegex(tool.Stop, "app.env"):
                    tool.check_persistence(str(repo))
            (repo / "extra").write_text("extra")
            with self.assertRaisesRegex(tool.Stop, "持久仓内容"):
                tool.stage_repo(self.files)

    def test_fixture_baseline_and_wrapper(self):
        with tool.read_db(self.root / "pt115.sqlite3") as db:
            report = tool.cloud_report(db)
        def config_roots():
            return [{"path": "/single", "id": "10", "role": "library", "storage": "fixture", "strm_root": "/strm"},
                    {"path": "/many", "id": "20", "role": "package", "storage": "fixture"}]
        evidence = {
            "host": {"version": "0.2.2", "init_sha256": tool.OLD_INIT, "identity": {
                "trusted_source_type": "third_party", "trusted_source_key": "fixture",
                "payload_source_type": "third_party", "payload_source_key": "fixture"}},
            "config": {"cloud_roots_json": json.dumps(config_roots()), "cloud_native_rpm": 12,
                       "cloud_enabled": True, "cloud_native": True},
            "db": report,
        }
        tool.recovery_baseline(evidence)
        status = {"enabled": True, "has_client": True, "running": True}
        assistant = {"code": 0, "msg": "success", "data": status}
        self.assertEqual(tool.decode_api("helper", 200, assistant, None, {}), status)
        self.assertEqual(tool.decode_api("helper", 200, {"success": True, "message": None, "data": status},
                                         None, {}), status)
        for payload in ({"success": True}, {"success": False, "data": {}},
                        {"success": 1, "data": {}}, {"success": True, "data": {}, "other": 1}):
            with self.assertRaises(tool.Stop):
                tool.decode_api("helper", 200, payload, None, {})

    def test_resume_after_host_commits_but_http_disappears(self):
        current = {"container": "fixture", "config": {}, "setting": {"value": None, "revision": "before"},
                   "host": {"version": "0.2.2", "disk_receipt": "old"}}
        before = json.loads(json.dumps(current))
        now = json.loads(json.dumps(current))
        calls = []

        class Fake:
            bundle = self.bundle
            expected_receipt = "new"

            def inside(self, action, **_):
                calls.append(action)

            def setting(self):
                return now["setting"]

            def api(self, path, method="GET", body=None):
                if method == "POST":
                    now["setting"] = {"value": body["value"], "revision": "registered"}
                elif path.endswith("/options"):
                    return {"candidates": [{"source_type": "local", "package_generation": "v3",
                        "plugin_version": "0.2.4", "repo_url": f"local://{tool.PLUGIN}?version=v3"}]}
                else:
                    calls.append("install")
                    now["host"] = {"version": "0.2.4", "disk_receipt": "new"}
                    raise tool.Stop("模拟连接中断")

            def health(self, wait=False):
                return None

            def inspect(self):
                return now

        with (patch.object(tool, "recovery_baseline"), patch.object(tool, "installed_matches", return_value={}),
              patch.object(tool, "public_report", return_value={})):
            with self.assertRaisesRegex(tool.Stop, "中断"):
                tool.recover(Fake(), self.root, current, before)
            self.assertEqual(json.loads((self.root / "journal.json").read_text())["phase"], "host_install_requested")
            self.assertEqual(tool.recover(Fake(), self.root, now, before)["result"],
                             "restored_waiting_for_restart_evidence")
            self.assertEqual(tool.recover(Fake(), self.root, now, before)["result"], "already_restored")
        self.assertEqual(calls.count("install"), 1)


@unittest.skipUnless(os.environ.get("PT115_HOST_REFERENCE"), "需要固定 MoviePilot 源码及其依赖")
class Startup(unittest.TestCase):
    def test_real_host_startup_selection_and_install_receipt(self):
        def deny(*args, **kwargs):
            raise AssertionError("offline")
        reference = Path(os.environ["PT115_HOST_REFERENCE"])
        sys.path.insert(0, str(reference))
        with (tempfile.TemporaryDirectory() as temp,
              patch.dict(os.environ, {"CONFIG_DIR": temp, "DB_TYPE": "sqlite"}),
              patch.object(socket.socket, "connect", deny), patch.object(socket, "getaddrinfo", deny)):
            from app.testing.bootstrap import prepare_v3_backend
            prepare_v3_backend(Path(temp))
            from app.startup.initializers.plugins import _collect_online_restore_plugins
            from app.runtime.extensions.plugin.sync import PluginSyncService
            from app.application.plugin.admission import PluginInstallAdmissionRequest, admit_plugin_install
            from app.application.plugin.source import CandidateInventory, MarketRead, PluginLocalCandidate, PluginMarketCandidate
            from app.application.plugin.identity import TrustedPluginSourceType
            from app.adapters.system.plugin.package import PluginPackageManager

            now = datetime.now(timezone.utc)
            repo_url = "https://github.com/fixture/project"
            online_key = "github:fixture/project"
            online = PluginMarketCandidate(tool.PLUGIN, online_key, TrustedPluginSourceType.THIRD_PARTY,
                                           repo_url, "v3", "0.2.2")
            local_url = tool.LOCAL_URL
            local = PluginLocalCandidate(tool.PLUGIN, local_url, "v3", "0.2.4")
            online_read = MarketRead.present(repo_url, (online,), package_generation="v3")
            previous = subprocess.check_output(["git", "archive", "v0.2.2-candidate",
                                                f"plugins.v3/{tool.LOWER}"], cwd=ROOT)
            import io
            import tarfile
            with tarfile.open(fileobj=io.BytesIO(previous)) as tgz:
                tgz.extractall(temp, filter="data")
            old = Path(temp) / "plugins.v3" / tool.LOWER
            new = Path(temp) / "candidate"
            new.mkdir()
            for name, content in tool.expected_tree(tool.bundle_files(BUNDLE.read_bytes())).items():
                target = new / name
                if content is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
            runtime = Path(temp) / "runtime"
            identity = None
            registered = False
            install_calls = []
            read_market = []
            helper = Path(temp) / "helper"
            helper.write_bytes(b"fixture")

            def install(plugin_id, source, *_):
                nonlocal identity
                install_calls.append((plugin_id, source))
                inventory = CandidateInventory((online_read,), (local,) if registered else ())
                admission = admit_plugin_install(inventory,
                    request=PluginInstallAdmissionRequest(plugin_id, ("v3",), source),
                    identity=identity, now=now)
                candidate = admission.candidate
                if runtime.exists():
                    shutil.rmtree(runtime)
                shutil.copytree(new if candidate is local else old, runtime)
                attestation = tool.receipt(tool.payload_tree(runtime))
                self.assertEqual(attestation, PluginPackageManager._PluginPackageManager__tree_receipt(runtime))
                identity = admission.build_identity(payload_receipt=attestation, applied_at=now)
                return True, ""

            async def get_identity(plugin_id):
                return identity if plugin_id == tool.LOWER else None

            def run_host():
                ids = [tool.PLUGIN, "P115StrmHelper"]
                restore = asyncio.run(_collect_online_restore_plugins(
                    SimpleNamespace(get_identity=get_identity), ids))
                def market():
                    read_market.append(True)
                    return [SimpleNamespace(id=tool.PLUGIN, plugin_name=tool.PLUGIN, repo_url=repo_url,
                                            runtime_compatible=True, system_version_compatible=True)]
                candidates = [SimpleNamespace(id=tool.PLUGIN, plugin_name=tool.PLUGIN, repo_url=local_url,
                                               runtime_compatible=True, system_version_compatible=True)]
                return PluginSyncService(frozen=lambda: False, installed_plugins=lambda: ids,
                    online_plugins=market, local_plugins=lambda: candidates if registered else [],
                    merge_plugins=lambda online, *_: online,
                    plugin_exists=lambda pid, _: runtime.exists() or pid == "p115strmhelper",
                    install=install, log=logging.getLogger("offline-startup")).sync(online_restore_plugins=restore)

            install(tool.PLUGIN, repo_url)
            registered = True
            install(tool.PLUGIN, tool.LOCAL_URL)
            initial_local = identity
            v7 = fixture_db(Path(temp))
            v7_path = Path(temp) / "pt115.sqlite3"
            v7.stop()
            with tool.read_db(v7_path) as db:
                original = tool.cloud_report(db)
            self.assertEqual(initial_local.payload_source_type.value, "local")
            self.assertEqual(initial_local.trusted_source_key, online_key)
            registered = False
            self.assertEqual(run_host(), [tool.PLUGIN])
            self.assertEqual(identity.declared_version, "0.2.2")
            self.assertEqual(identity.payload_receipt, tool.receipt(tool.payload_tree(old)))
            old_store = """
import sys, types
from importlib import import_module
from pathlib import Path
pkg = types.ModuleType("fixture_old")
pkg.__path__ = [sys.argv[1]]
sys.modules[pkg.__name__] = pkg
store = import_module("fixture_old.store")
try:
    store.Store(Path(sys.argv[2])).start()
except store.StoreError as exc:
    assert "数据库版本高于" in str(exc)
else:
    raise AssertionError("V0.2.2 打开了 V7")
"""
            subprocess.run([sys.executable, "-B", "-c", old_store, str(runtime), str(v7_path)],
                           check=True, capture_output=True)
            with tool.read_db(v7_path) as db:
                self.assertEqual(tool.cloud_report(db), original)
            registered = True
            install(tool.PLUGIN, tool.LOCAL_URL)
            restored = identity
            self.assertEqual(run_host(), [])
            self.assertEqual(identity, restored)
            market_admission = admit_plugin_install(CandidateInventory((online_read,), (local,)),
                request=PluginInstallAdmissionRequest(tool.PLUGIN, ("v3",)), identity=identity, now=now)
            self.assertIs(market_admission.candidate, local)
            self.assertEqual(len(read_market), 1)
            self.assertEqual(tool.payload_tree(runtime), tool.payload_tree(new))
            restored_store = PLUGIN.Store(v7_path)
            restored_store.start()
            restored_store.stop()
            with tool.read_db(v7_path) as db:
                self.assertEqual(tool.cloud_report(db), original)
            shutil.rmtree(runtime)
            self.assertEqual(run_host(), [tool.PLUGIN])
            self.assertEqual(identity.declared_version, "0.2.4")
            self.assertEqual(identity.payload_receipt, restored.payload_receipt)
            if os.environ.get("PT115_V025_DIR"):
                target = Path(os.environ["PT115_V025_DIR"])
                spec = spec_from_file_location("upgrade", target / "pt115-nas-v025.py")
                upgrade = module_from_spec(spec)
                spec.loader.exec_module(upgrade)
                local_url = upgrade.LOCAL_URL
                local = PluginLocalCandidate(tool.PLUGIN, local_url, "v3", "0.2.5.2")
                new = Path(temp) / "candidate025"
                files = upgrade.bundle_files((target / upgrade.BUNDLE).read_bytes())
                for name, content in upgrade.expected_tree(files).items():
                    if content is not None:
                        (new / name).parent.mkdir(parents=True, exist_ok=True)
                        (new / name).write_bytes(content)
                install(tool.PLUGIN, upgrade.LOCAL_URL)
                switched = identity
                self.assertEqual(switched.declared_version, "0.2.5.2")
                self.assertEqual(run_host(), [])
                self.assertEqual(identity, switched)
                self.assertEqual(tool.payload_tree(runtime), tool.payload_tree(new))
                with tool.read_db(v7_path) as db:
                    self.assertEqual(tool.cloud_report(db), original)
            self.assertEqual(helper.read_bytes(), b"fixture")
            self.assertTrue(all(call[0] == tool.PLUGIN for call in install_calls))


if __name__ == "__main__":
    unittest.main()
