from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()
import sys
from importlib import import_module

with patch.dict(sys.modules, {"pt115orchestrator": plugin, "pt115orchestrator.cloud_verify": plugin.cloud_verify}):
    media = import_module("pt115orchestrator.media_probe")
probe = media.inspect_range.__globals__
origin = "http://192.168.10.8:3000"
start = origin + "/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=fixture"
allowed = ("https://cdn.fixture.invalid",)


class Response:
    def __init__(self, status, **headers):
        self.status = status
        self.headers = headers
        self.read_count = 0

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, size):
        assert size == 1
        self.read_count += 1
        return b"x"

    def close(self):
        pass


class MediaProbeTests(unittest.TestCase):
    def examine(self, redirect, response, size=17):
        connection = SimpleNamespace(close=lambda: None)
        with patch.dict(probe, {"_request": unittest.mock.Mock(side_effect=[
            (connection, redirect), (connection, response),
        ])}):
            checks = media.inspect_range(start, origin, allowed, size)
            return checks, probe["_request"].call_count

    def test_exact_media_byte(self):
        media = Response(206, **{"Content-Type": "application/octet-stream", "Content-Range": "bytes 0-0/17"})
        checks, count = self.examine(Response(302, Location=allowed[0]+"/signed?token=fixture"), media)
        self.assertEqual(checks["range"], ("pass", "range_matches_size"))
        self.assertEqual(count, 2)
        self.assertEqual(media.read_count, 1)
        self.assertNotIn("fixture", repr(checks))

    def test_origin_requires_explicit_approval(self):
        checks, count = self.examine(Response(302, Location="https://cdn.example.org/path?token=hidden"), Response(206))
        self.assertEqual(count, 1)
        self.assertEqual(checks["pending_origin"], ("unknown", "https://cdn.example.org"))
        self.assertNotIn("hidden", repr(checks))

    def test_bad_redirect_is_never_requested(self):
        for url in ("http://cdn.fixture.invalid/a", "https://127.0.0.1/a",
                    "https://evil.fixture.invalid/a", "https://user@cdn.fixture.invalid/a"):
            checks, count = self.examine(Response(302, Location=url), Response(206))
            self.assertEqual(count, 1)
            self.assertEqual(checks["redirect"][0], "fail")

    def test_rejects_an_oversized_response_and_mismatched_total(self):
        for status, length, size, expected_reads in ((200, "17", 17, 0), (206, "17", 17, 0), (206, "1", 19, 1)):
            media = Response(status, **{"Content-Type": "video/mp4", "Content-Range": "bytes 0-0/17",
                                         "Content-Length": length})
            checks, _ = self.examine(Response(302, Location=allowed[0]+"/media"), media, size)
            self.assertEqual(checks["range"][0], "fail")
            self.assertEqual(media.read_count, expected_reads)

    def test_address_scope_and_mixed_resolution(self):
        for endpoints, local, ok in ((["192.168.10.8"], True, True), (["192.168.10.8"], False, False),
                                     (["1.1.1.1", "127.0.0.1"], False, False),
                                     (["169.254.169.254"], True, False), (["224.0.0.1"], False, False)):
            with patch.object(probe["socket"], "getaddrinfo", return_value=[
                (None,None,None,None,(ip,443)) for ip in endpoints
            ]):
                if ok:
                    self.assertEqual(probe["addresses"]("cdn.fixture.invalid", 443, local), tuple(endpoints))
                else:
                    with self.assertRaises(probe["ProbeError"]):
                        probe["addresses"]("cdn.fixture.invalid", 443, local)
