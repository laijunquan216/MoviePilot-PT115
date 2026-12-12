from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from support import load_plugin

plugin, _ = load_plugin()


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.chain = Mock()
        self.child = SimpleNamespace(type="dir", storage="fixture", path="/资料/", fileid="12",
                                     parent_fileid=0, size=None, modify_time=None, pickcode=None)
        self.chain.list_files.return_value = [self.child]
        self.enterContext(patch.dict(sys.modules, {
            "app.chain.storage": SimpleNamespace(StorageChain=lambda: self.chain),
            "app.schemas.file": SimpleNamespace(FileItem=SimpleNamespace),
        }))
        self.enterContext(patch.dict(plugin.browse.__globals__, configured_storages=lambda: [{"id": "fixture"}]))

    def test_root_contract(self):
        for path, cid in (("/", 0), ("//", "0")):
            self.child.parent_fileid = cid
            result = plugin.browse("fixture", path, 0)
            self.assertEqual(result["directory"], {"path": "/", "id": "0"})
            self.assertEqual(result["items"], [{"path": "/资料", "id": "12"}])
            self.assertEqual(self.chain.list_files.call_args.args[0].fileid, "0")
        self.chain.get_file_item_strict.assert_not_called()

    def test_binding_and_parent(self):
        for value in (None, "", False, "42"):
            self.child.parent_fileid = value
            with self.assertRaises(ValueError):
                plugin.browse("fixture", "/", 0)
        self.chain.get_file_item_strict.return_value = self.child
        self.chain.list_files.return_value = []
        self.assertEqual(plugin.browse("fixture", "/资料", 0)["directory"]["id"], "12")
        for path in ("", "//资料", "/其他"):
            with self.assertRaises(ValueError):
                plugin.browse("fixture", path, 0)
        self.child.storage = "other"
        with self.assertRaises(ValueError):
            plugin.browse("fixture", "/资料", 0)

    def test_error_redaction_and_rate(self):
        self.chain.list_files.side_effect = RuntimeError("secret")
        instance = plugin.PT115Orchestrator()
        for code in (503, 429):
            with self.assertRaises(plugin.HTTPException) as error:
                instance.browse_cloud("fixture")
            self.assertEqual(error.exception.status_code, code)
            self.assertNotIn("secret", str(error.exception))


class EvidenceTests(unittest.TestCase):
    def test_attempt_excludes_other_references(self):
        instance = plugin.PT115Orchestrator()
        instance._collector = MagicMock()
        instance._collector.stopping.is_set.return_value = False
        instance._cloud = SimpleNamespace(strm_origin="https://fixture.invalid", strm_probe=True)
        row = dict(id=1, revision_id=7, root_id=1, account_invalidated=False, kind="file",
                   strm_root="/local", path="/films/sample.mkv", root_path="/films",
                   provider_id="8", parent_provider_id="2", size=30, pickcode=None)
        stale = {"checks": [{"check_kind": "range", "outcome": "pass"}]}
        with patch.object(instance, "get_state", return_value=True), patch.object(
                instance, "read_cloud_item", return_value=stale), patch.dict(
                instance._verify_media.__globals__, media_row=lambda *_: row, save_checks=Mock(),
                validate_strm=lambda *_: {"locator": ("fail", "pickcode_mismatch")}, monotonic=lambda: 120):
            result = instance.verify_cloud_item(1, False)
        self.assertEqual(result["checks"], stale["checks"])
        self.assertEqual(result["attempt"][0]["reason"], "pickcode_mismatch")
        self.assertNotIn("range", [entry["check_kind"] for entry in result["attempt"]])

    def test_remote_denied_for_valid_single_and_batch_without_io(self):
        instance = plugin.PT115Orchestrator()
        instance._collector = MagicMock()
        instance._cloud = SimpleNamespace(strm_origin="https://fixture.invalid", strm_probe=True)
        row = dict(account_invalidated=False, kind="file", strm_root="/fixture", path="/films/a.mkv")
        with patch.object(instance, "get_state", return_value=True), patch.dict(
                instance._verify_media.__globals__, media_row=lambda *_: row,
                monotonic=Mock(side_effect=[120,120,140,140])), patch("socket.getaddrinfo") as dns, \
                patch("socket.socket.connect") as connect, patch.object(plugin, "validate_strm") as local:
            for call in (lambda: instance.verify_cloud_item(1, True),
                         lambda: instance.verify_cloud_batch({"ids": [1,2,3], "remote": True})):
                with self.assertRaisesRegex(plugin.HTTPException, "无法保证助手跳转只读"):
                    call()
            dns.assert_not_called()
            connect.assert_not_called()
            local.assert_not_called()
            instance._collector.store.write.assert_not_called()

    def test_limit_and_recovery(self):
        instance = plugin.PT115Orchestrator()
        instance._collector = MagicMock()
        instance._cloud = SimpleNamespace(strm_probe=True)
        instance._last_request["probe"] = 100
        with patch.object(instance, "get_state", return_value=True), patch.dict(instance._verify_media.__globals__,
                monotonic=lambda: 102.2):
            with self.assertRaisesRegex(plugin.HTTPException, "剩余 8 秒"):
                instance._verify_media([1], True)
        with patch.object(instance, "get_state", return_value=True), patch.dict(instance._verify_media.__globals__,
                monotonic=lambda: 110, media_row=lambda *_: None):
            with self.assertRaises(plugin.HTTPException) as error:
                instance._verify_media([1], True)
            self.assertEqual(error.exception.status_code, 404)

    def test_success_survives_subsequent_failure(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE cloud_links(id INTEGER PRIMARY KEY,revision_id,kind,reference,status,checked_at,
                    UNIQUE(revision_id,kind,reference));
                CREATE TABLE cloud_verifications(link_id,check_kind,outcome,reason,checked_at,PRIMARY KEY(link_id,check_kind));
            """)
            for stamp, outcome in enumerate(("pass", "fail", "unknown"), 1):
                plugin.save_checks(db, 1, "strm", "fixture", {"range": (outcome, "test")}, stamp)
            rows = dict(db.execute("SELECT check_kind,checked_at FROM cloud_verifications"))
            self.assertEqual(rows, {"last_range_success": 1, "range": 3})
