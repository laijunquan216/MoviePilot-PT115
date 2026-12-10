from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from support import load_plugin


plugin, _ = load_plugin()
verify = plugin.cloud_verify
index = plugin.cloud_index
ORIGIN = "https://strm.fixture.invalid"
LOCATOR = ORIGIN + verify.REDIRECT_PATH + "?pickcode=fixture01"


class CloudVerifyTests(unittest.TestCase):
    def test_strm_checks_keep_account_and_size_separate(self):
        item = index.Item("11", "10", "file", "/films/a.mkv", 10, 1, pickcode="fixture01")
        with TemporaryDirectory() as directory:
            local = PurePosixPath(directory) / "a.strm"
            Path(local).write_text(LOCATOR + "\n")
            checks = verify.validate_strm(local, item, ORIGIN)
            self.assertEqual(checks["locator"][0], "pass")
            self.assertEqual(checks["storage_identity"][0], "unknown")
            result = verify.validate_strm(
                local, item, ORIGIN, lambda _: (206, "bytes 0-0/10", b"x"), identity_confirmed=True
            )
            self.assertTrue(all(value[0] == "pass" for value in result.values()))
            Path(local).write_text(LOCATOR + "&pickcode=overlap")
            self.assertEqual(verify.validate_strm(local, item, ORIGIN)["locator"][0], "fail")
            Path(local).unlink()
            Path(local).symlink_to("/non-existent")
            self.assertEqual(verify.validate_strm(local, item, ORIGIN)["locator"][0], "fail")

    def test_reject_origin_and_false_range(self):
        self.assertEqual(verify.verify_locator(LOCATOR, "https://another.fixture.invalid", "fixture01")[0], "fail")
        self.assertEqual(verify.verify_range(200, "bytes 0-0/10", b"x", 10)[0], "fail")
        self.assertEqual(verify.verify_range(206, "bytes 0-0/12", b"x", 10)[0], "fail")
        self.assertEqual(verify.verify_range(206, "bytes 0-0/10", b"xx", 10)[0], "fail")
        self.assertEqual(verify.verify_range(206, "bytes 0-0/10", b"x", None)[0], "unknown")

    def test_scan_links_pt_and_strm_without_conflating_log_success(self):
        with TemporaryDirectory() as directory:
            store = plugin.Store(Path(directory) / "data.sqlite3")
            store.start()
            try:
                (Path(directory) / "a.strm").write_text(LOCATOR)
                with store.write() as db:
                    index.register_roots(db, (index.Root("scope", "10", "/films", "pt", directory),))
                    db.execute("""
                        INSERT INTO upload_attempts(source,src,dest,result,mode,ended_at)
                        VALUES ('fixture','/local/a.mkv','/films/a.mkv','SUCCESS','UNKNOWN',1)
                    """)
                    plugin.cloud_scan.enqueue(db, 1, None, "incremental", 2)
                item = index.Item("11", "10", "file", "/films/a.mkv", 10, 1, "f" * 40, "fixture01")
                plugin.cloud_scan.scan_once(store, lambda _: plugin.cloud_scan.Page((item,), None, "p", 1, True),
                                            3, Event(), strm_origin=ORIGIN)
                with store.read() as db:
                    links = {row["kind"]: row["status"] for row in db.execute("SELECT kind,status FROM cloud_links")}
                    self.assertEqual(links, {"pt_upload": "unknown", "strm": "candidate"})
                    self.assertEqual(db.execute("SELECT result FROM upload_attempts").fetchone()[0], "SUCCESS")
                    self.assertEqual(db.execute(
                        "SELECT outcome FROM cloud_verifications WHERE check_kind='sha1'").fetchone()[0], "unknown")
            finally:
                store.stop()
