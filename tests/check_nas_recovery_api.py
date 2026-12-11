"""共享现场 HTTP 合同夹具。对照阶段 A r2 发布版和当前恢复工具。"""
import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "data/research/115-native/v024"
STAGE = RESEARCH / "stage-a-r2"
REFERENCE = os.environ.get("PT115_HOST_REFERENCE")


def load(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


V025 = os.environ.get("PT115_V025_DIR")
SCRIPT = Path(V025) / "pt115-nas-v025.py" if V025 else ROOT / "tools/pt115-nas-v024-recover.py"
tool = load("recovery_contract", SCRIPT)
stage = load("stage_a_published", STAGE / "redownload/pt115-nas-stage-a-r2.py")
HELPER = {"enabled": True, "has_client": True, "running": True}
CFG = {"enabled": True, "downloaders": "", "history_days": 90, "poll_seconds": 300,
       "path_maps": "", "upload_logs": "", "cloud_enabled": True, "cloud_native": True,
       "cloud_native_rpm": 12, "cloud_roots_json": "[]"}
IDENTITY = {"plugin_id": tool.PLUGIN, "trusted_source_type": "third_party", "trusted_source_key": "fixture",
            "payload_source_type": "local", "payload_source_key": None, "revision": 2}
STATUS = {"status": "configured", "configuration_error": None, "collector": "observing"}
SCANS = {"enabled": True, "scans": [{"state": "complete"}]}
SETTING_UPDATE = {"setting": {"setting_key": tool.SETTING}, "changed": True, "revision": "next", "message": "extra"}
RUNTIME = {"ready": True, "active_operation": None, "pending_count": 0, "failed_count": 0,
           "restart_required_plugin_ids": []}
SETTING_VALUE = {"setting_key": tool.SETTING, "revision": "fixture", "value": None}
OPTIONS = {"inventory_complete": True, "candidates": [{"source_type": "local"}]}
FIXTURES = {
    "runtime": RUNTIME, "installed": [tool.PLUGIN, "P115StrmHelper"], "setting": SETTING_VALUE,
    "setting_update": SETTING_UPDATE, "helper": HELPER, "config": CFG, "status": STATUS, "scans": SCANS,
    "identity": IDENTITY, "options": OPTIONS, "install": {"restart_required": False},
}
INSTALL = "/plugin/install/" + tool.PLUGIN


def wrapper(data):
    return {"success": True, "message": None, "data": data}


def client():
    nas = tool.NAS.__new__(tool.NAS)
    nas.token = "fixture-secret-value"
    nas.api_audit = []
    return nas


def response(nas, method, path, status, payload, failure=None, retry=None):
    with patch.object(nas, "inside", return_value=json.dumps([status, payload, failure, retry]).encode()):
        return nas.api(path, method)


class ContractTests(unittest.TestCase):
    def test_published_recovery_r1_regression_and_stage_a_parity(self):
        old = load("published_recovery_r1", RESEARCH / "recovery-r1/redownload/pt115-nas-v024-recover.py")
        assistant = {"code": 0, "msg": "success", "data": HELPER}
        with self.assertRaisesRegex(old.Stop, "MoviePilot 响应包装不合法"):
            old.unwrap(assistant)

        for endpoint, contract in tool.ENDPOINTS.items():
            for payload in (FIXTURES[contract], wrapper(FIXTURES[contract])):
                decoded = tool.decode_api(contract, 200, payload, None, {})
                if endpoint in stage.ENDPOINTS:
                    self.assertEqual(stage.decode_api(stage.ENDPOINTS[endpoint], 200, payload, None, {}), decoded)
        for payload, expected in ((assistant, "p115:helper"), (wrapper(assistant), "moviepilot+p115:helper")):
            audit = {}
            self.assertEqual(tool.decode_api("helper", 200, payload, None, audit), HELPER)
            self.assertEqual(audit["matched_contract"], expected)
            self.assertEqual(stage.decode_api("helper", 200, payload, None, {}), HELPER)

    def test_all_endpoints_accept_expected_shapes_and_propagate_failures(self):
        for (method, path), contract in tool.ENDPOINTS.items():
            nas = client()
            payload = FIXTURES[contract]
            with self.subTest(path=path):
                self.assertEqual(response(nas, method, path, 200, wrapper(payload)), payload)
                self.assertEqual(nas.api_audit[-1]["matched_contract"], "moviepilot:" + contract)
                for status, value, error in (
                    (200, {"success": False, "message": "private", "data": payload}, "moviepilot_business_failure"),
                    (200, {"detail": [{"msg": "private"}]}, "endpoint_payload_mismatch"),
                    (200, {"success": "true", "data": payload}, "moviepilot_envelope_invalid"),
                    (200, {"success": True}, "moviepilot_envelope_invalid"),
                    (200, {"success": True, "data": payload, "detail": {}}, "moviepilot_envelope_invalid"),
                    (200, {"success": True, "message": True, "data": payload}, "moviepilot_envelope_invalid"),
                    (401, {"detail": "private"}, "authentication_required"),
                    (403, {"detail": "private"}, "administrator_required"),
                    (404, {"detail": "private"}, "http_error"),
                    (429, {"message": "private"}, "rate_limited"),
                    (503, {"message": "private"}, "http_error"),
                ):
                    with self.assertRaisesRegex(tool.Stop, error):
                        response(nas, method, path, status, value)
                    audit = nas.api_audit[-1]
                    self.assertEqual(audit["http_status"], status)
                    self.assertEqual(audit["expected_contract"], contract)
                    self.assertIsNone(audit["matched_contract"])

    def test_helper_business_and_schema_rejections(self):
        nas = client()
        for value, code in (
            ({"code": -1, "msg": "not ready", "data": HELPER}, "helper_business_failure"),
            ({"code": False, "data": HELPER}, "helper_envelope_invalid"),
            ({"code": 0, "msg": [], "data": HELPER}, "helper_envelope_invalid"),
            ({"code": 0, "msg": "bad"}, "helper_envelope_invalid"),
            ({"code": 0, "data": {**HELPER, "running": "true"}}, "endpoint_payload_mismatch"),
        ):
            with self.assertRaisesRegex(tool.Stop, code):
                response(nas, "GET", tool.HELPER_URL, 200, value)
        with self.assertRaisesRegex(tool.Stop, "endpoint_payload_mismatch"):
            response(nas, "GET", tool.PLUGIN_URL, 200, {"code": 0, "data": CFG})

    def test_audit_masks_values_unknown_keys_and_install_query(self):
        nas = client()
        secret = "PRIVATE_AUTH_DO_NOT_PRINT"
        with self.assertRaises(tool.Stop) as caught:
            response(nas, "GET", INSTALL + "?repo_url=" + secret, 429,
                     {"detail": secret, "message": secret, secret: secret}, retry=25)
        record = nas.api_audit[-1]
        self.assertNotIn(secret, str(caught.exception) + json.dumps(record))
        self.assertEqual(record["response_structure"]["fields"], ["detail", "message"])
        self.assertEqual(record["response_structure"]["unlisted_field_count"], 1)
        self.assertEqual(record["retry_after_seconds"], 25)
        self.assertEqual(record["path"], "/api/v1" + INSTALL)
        for fail in ("http_timeout", "non_json_response", "response_blocked", "http_transport_error"):
            with self.assertRaisesRegex(tool.Stop, fail):
                response(nas, "GET", tool.HELPER_URL, None, None, fail)
        with self.assertRaisesRegex(tool.Stop, "未登记"):
            nas.api("/plugin/unknown")

    def test_each_action_persists_redacted_failure_without_touching_recovery(self):
        for action in ("diagnose", "upgrade" if V025 else "recover", "verify", "verify-restart"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                state = root / "state"
                state.mkdir(mode=0o700)
                bundle = root / "bundle.zip"
                bundle.write_bytes(b"fixture")
                nas = client()
                packet = json.dumps([403, {"detail": "secret-do-not-write"}, None, None]).encode()

                def inspect():
                    nas.api(tool.HELPER_URL)

                with (patch.object(tool, "NAS", return_value=nas), patch.object(nas, "inspect", side_effect=inspect),
                      patch.object(nas, "inside", return_value=packet), patch.object(tool, "bundle_files"),
                      patch.object(sys.stdin, "isatty", return_value=True),
                      patch.object(tool.getpass, "getpass", return_value=nas.token),
                      patch.object(tool, "backup") as backup, patch.object(tool, "recover") as recovery,
                      self.assertRaisesRegex(tool.Stop, "administrator_required")):
                    tool.execute([action, "--bundle", str(bundle), "--state", str(state)])
                backup.assert_not_called()
                recovery.assert_not_called()
                audit = state / ("api-contract-" + action + ".json")
                self.assertEqual(json.loads(audit.read_text())["requests"][0]["http_status"], 403)
                self.assertNotIn("secret-do-not-write", audit.read_text())
                self.assertEqual({x.name for x in state.iterdir()}, {".lock", audit.name})

    def test_loopback_bridge_preserves_http_status_and_blocks_echo(self):
        cases = [
            (429, b'{"detail":"limited"}', "9", None),
            (401, b'{"detail":"auth"}', None, None),
            (403, b'{"detail":"denied"}', None, None),
            (302, b'{"detail":"redirect"}', None, None),
            (200, b'<html>', None, "non_json_response"),
            (200, b'{"detail":"fixture-secret-value"}', None, "response_blocked"),
            (200, b'{"success":true,"success":false}', None, "non_json_response"),
        ]
        sent = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                sent.append((self.path, self.headers["Authorization"]))
                status, body, retry, _ = cases[len(sent)-1]
                self.send_response(status)
                if retry:
                    self.send_header("Retry-After", retry)
                if status == 302:
                    self.send_header("Location", "/unexpected")
                self.end_headers()
                self.wfile.write(body)

        try:
            server = HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.skipTest("执行环境禁用了回环套接字")
        with server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            nas = client()
            try:
                for status, _, retry, fail in cases:
                    args = json.dumps(["GET", tool.HELPER_URL, nas.token, None]).encode()
                    run = subprocess.run([sys.executable, "-IB", str(SCRIPT),
                                          "_inside", "api"], input=args, capture_output=True, check=True,
                                         env={**os.environ, "PORT": str(server.server_port)}, timeout=8)
                    packet = json.loads(run.stdout)
                    self.assertEqual((packet[0], packet[2], packet[3]),
                                     (status, fail, int(retry) if retry else None))
                    self.assertNotIn(nas.token.encode(), run.stdout + run.stderr)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(sent, [("/api/v1" + tool.HELPER_URL, "Bearer " + nas.token)] * len(cases))


@unittest.skipUnless(REFERENCE, "需要固定 MoviePilot 源码及其依赖")
class ActualHTTP(unittest.TestCase):
    def test_fixed_moviepilot_and_p115_http_responses(self):
        def deny(*args, **kwargs):
            raise AssertionError("offline")
        sys.path.insert(0, REFERENCE)
        with (tempfile.TemporaryDirectory() as temp,
              patch.dict(os.environ, {"CONFIG_DIR": temp, "DB_TYPE": "sqlite"}),
              patch.object(socket.socket, "connect", deny), patch.object(socket, "getaddrinfo", deny)):
            from app.testing.bootstrap import prepare_v3_backend
            prepare_v3_backend(Path(temp))
            from app.api.endpoints import plugin, settings
            from fastapi import Depends, FastAPI, HTTPException, Request
            from httpx import ASGITransport, AsyncClient
            from pydantic import BaseModel

            helper = load("actual_p115_model", STAGE / "p115_api_model.py")

            class HelperStatus(BaseModel):
                enabled: bool
                has_client: bool
                running: bool

            async def admin(request: Request):
                auth = request.headers.get("authorization")
                if not auth:
                    raise HTTPException(401, "fixture only")
                if auth != "Bearer fixture-admin":
                    raise HTTPException(403, "fixture only")

            async def assistant():
                return helper.ApiResponse[HelperStatus](data=HelperStatus(**HELPER))

            async def status():
                return STATUS

            async def scans():
                return SCANS

            async def direct(function, *args, **kwargs):
                return function(*args, **kwargs)

            identity = SimpleNamespace(
                plugin_id=tool.PLUGIN, trusted_source_type=SimpleNamespace(value="third_party"),
                trusted_source_key="github:fixture/fixture", binding_basis=SimpleNamespace(value="explicit_install"),
                payload_source_type=SimpleNamespace(value="local"), payload_source_key=None, revision=2)

            async def get_identity(_):
                return identity

            async def inspect_source(**kwargs):
                return SimpleNamespace(plugin_id=tool.PLUGIN, inventory_complete=True, selection=SimpleNamespace(
                    status=SimpleNamespace(value="unavailable"), reason="fixture"), identity=identity,
                    online_candidates=[], local_candidate=None)

            async def install(**kwargs):
                ok = kwargs["repo_url"] != "local://fixture-failure"
                return SimpleNamespace(success=ok, message="" if ok else "fixture private detail",
                                       restart_required=False)

            manager = SimpleNamespace(get_plugin_config=lambda _: CFG, get_plugin_runtime_statuses=dict,
                                      get_plugin_restart_requirements=dict, get_plugin_lifecycle_activity=lambda: None,
                                      is_plugin_settling=lambda: False, get_plugin_runtime_generation=lambda: 1,
                                      get_plugin_gil_fallbacks=list)

            class Service:
                def describe(self, **kwargs):
                    return SETTING_VALUE

                async def update(self, **kwargs):
                    return SETTING_UPDATE

            app = FastAPI()
            app.include_router(plugin.router, prefix="/api/v1/plugin")
            app.include_router(settings.router, prefix="/api/v1/system")
            for path, endpoint in ((tool.HELPER_URL, assistant), (tool.PLUGIN_URL + "/status", status),
                                   (tool.PLUGIN_URL + "/cloud/scans", scans)):
                app.add_api_route("/api/v1" + path, endpoint, methods=["GET"], dependencies=[Depends(admin)])
            app.dependency_overrides[plugin.get_current_active_superuser_async] = admin
            app.dependency_overrides[settings.get_current_active_superuser_async] = admin
            app.dependency_overrides[settings.get_host_runtime] = lambda: None

            async def verify():
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as http:
                    nas = client()
                    headers = {"Authorization": "Bearer fixture-admin"}
                    body = {"setting_key": tool.SETTING, "value": "/fixture", "operation": "replace",
                            "expected_revision": "fixture"}
                    for (method, path), contract in tool.ENDPOINTS.items():
                        result = await http.request(method, "/api/v1" + path, headers=headers,
                                                    json=body if method == "POST" else None)
                        self.assertEqual(result.status_code, 200, (path, result.status_code, result.text))
                        parsed = response(nas, method, path, result.status_code, result.json())
                        if (method, path) in stage.ENDPOINTS:
                            self.assertEqual(stage.decode_api(stage.ENDPOINTS[method, path], 200, result.json(),
                                                              None, {}), parsed)
                        if path == tool.HELPER_URL:
                            self.assertEqual(set(result.json()), {"code", "msg", "data"})
                            self.assertEqual(nas.api_audit[-1]["matched_contract"], "p115:helper")
                    for hdr, code in (({}, 401), ({"Authorization": "Bearer fixture-ordinary"}, 403)):
                        result = await http.get("/api/v1" + tool.HELPER_URL, headers=hdr)
                        self.assertEqual(result.status_code, code)
                        with self.assertRaises(tool.Stop):
                            response(nas, "GET", tool.HELPER_URL, code, result.json())
                    result = await http.get("/api/v1" + INSTALL, headers=headers,
                                            params={"repo_url": "local://fixture-failure"})
                    self.assertEqual(result.status_code, 200)
                    with self.assertRaisesRegex(tool.Stop, "moviepilot_business_failure"):
                        response(nas, "GET", INSTALL, 200, result.json())

            with (patch.object(plugin, "get_plugin_manager", return_value=manager),
                  patch.object(plugin, "get_configured_system_config", return_value=SimpleNamespace(
                      get=lambda _: [tool.PLUGIN, "P115StrmHelper"])),
                  patch.object(plugin, "get_plugin_persistence", return_value=SimpleNamespace(get_identity=get_identity)),
                  patch.object(plugin, "get_plugin_install_service", return_value=SimpleNamespace(
                      inspect_source=inspect_source, install=install)),
                  patch.object(settings, "_settings_service", return_value=Service()),
                  patch("fastapi.dependencies.utils.run_in_threadpool", direct),
                  patch("fastapi.routing.run_in_threadpool", direct)):
                asyncio.run(asyncio.wait_for(verify(), 15))


if __name__ == "__main__":
    unittest.main()
