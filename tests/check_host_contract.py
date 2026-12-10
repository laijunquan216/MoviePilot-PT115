"""用固定 MoviePilot 项目的测试装配验证插件发现、真实路由和认证合同。

在装有参考仓库锁定依赖的 Python 3.14 环境运行此脚本。宿主测试后端使用临时
SQLite，站点动态资源与用户查询端口使用测试替身。不会启动 MoviePilot 服务。
"""

import asyncio
from contextlib import contextmanager
from dataclasses import MISSING, fields
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
from urllib.parse import urlsplit
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = Path(os.environ.get("PT115_HOST_REFERENCE", ROOT.parent / "references" / "MoviePilot"))


@contextmanager
def isolated():
    def deny_network(*args, **kwargs):
        raise AssertionError("宿主合同测试不得连接网络")

    with (TemporaryDirectory(prefix="pt115-host-") as directory,
          patch.dict(os.environ, {"CONFIG_DIR": directory, "DB_TYPE": "sqlite"}),
          patch.object(socket.socket, "connect", deny_network),
          patch.object(socket, "getaddrinfo", deny_network)):
        yield Path(directory)


def verify_downloader(qb) -> None:
    from requests import Response
    from app.plugins.pt115orchestrator.diagnostics import test_downloader

    calls = []
    info_hash = "a" * 40
    payloads = {
        "/api/v2/torrents/info": [{"hash": info_hash, "completed": 5}],
        "/api/v2/torrents/files": [{"index": 0, "name": "example.mkv", "size": 5}],
        "/api/v2/app/version": "v5.1.4",
    }

    def respond(_session, method, url, **kwargs):
        endpoint = urlsplit(url).path
        if endpoint not in payloads:
            raise AssertionError(f"非查询接口：{endpoint}")
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == (2, 4)
        calls.append((endpoint, kwargs["data"]))
        response = Response()
        response.url = url
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = (payloads[endpoint] if endpoint.endswith("/version")
                             else json.dumps(payloads[endpoint])).encode()
        return response

    configuration = SimpleNamespace(type="qbittorrent", config={
        "host": "https://qb.fixture.invalid", "apikey": secrets.token_hex(24),
        "username": "fixture-user", "password": secrets.token_hex(24),
    })
    with (patch.object(qb.DownloaderHelper, "get_config", return_value=configuration),
          patch("requests.sessions.Session.request", respond)):
        reader = qb.QbReader("fixture")
        assert reader.torrents([info_hash])[0]["completed"] == 5
        assert reader.files(info_hash)[0]["name"] == "example.mkv"
        assert test_downloader("fixture")
    assert [endpoint for endpoint, _ in calls] == list(payloads)
    assert calls[0][1]["hashes"] == info_hash and calls[1][1]["hash"] == info_hash


def verify_cloud_reader() -> None:
    from app.chain.storage import StorageChain
    from app.plugins.pt115orchestrator.cloud_provider import MoviePilotReader
    from app.schemas.file import FileItem
    from app.sdk.services import StorageHelper

    root = FileItem(storage="mock-u115", path="/films", fileid="42", type="dir")
    rows = [
        FileItem(storage="mock-u115", path=f"/films/{i}.mkv", fileid=str(100 + i),
                 type="file", size=10, parent_fileid="42")
        for i in range(201)
    ]
    job = {
        "scan_id": 8, "provider_id": "42", "path": "/films", "storage": "mock-u115",
        "root_provider_id": "42", "root_path": "/films", "cursor": None,
    }
    reader = MoviePilotReader()
    with (patch.object(StorageHelper, "get_storage", return_value=SimpleNamespace(id="mock-u115", type="u115")),
          patch.object(StorageChain, "get_file_item_strict", return_value=root),
          patch.object(StorageChain, "list_files", return_value=rows) as listing):
        page = reader(job)
        tail = reader({**job, "cursor": page.next_cursor})
    assert len(page.items) == 200 and len(tail.items) == 1
    assert not page.authoritative and page.expected is None and tail.next_cursor is None
    assert all(item.sha1 is None for item in page.items + tail.items)
    listing.assert_called_once_with(root, recursion=False)


def run() -> None:
    sys.path.insert(0, str(REFERENCE))
    with isolated() as directory:
        from app.testing.bootstrap import prepare_v3_backend

        prepare_v3_backend(ROOT)
        from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry
        from app.adapters.web.security import access
        from app.api.dependencies.auth import get_current_user_async
        from app.application.chain.context import ChainRuntimeContext, configure_chain_runtime_context_provider
        from app.runtime.config import settings
        from app.runtime.extensions.plugin.loader import PluginLoader
        from app.runtime.extensions.plugin.projection import PluginProjection
        from app.runtime.settings import configure_runtime_setting_provider
        from app.schemas.token import TokenPayload
        from app.sdk.chain import ChainBase
        from app.sdk.events import eventmanager
        from app.sdk.plugin import _PluginBase
        from app.sdk.queries import QueryPageRequest
        from app.sdk.security import create_access_token, decode_access_token
        from app.sdk.services import DownloaderHelper
        from fastapi import Depends, FastAPI
        from httpx import ASGITransport, AsyncClient

        assert all((ChainBase, eventmanager, QueryPageRequest, DownloaderHelper))
        required = {field.name: None for field in fields(ChainRuntimeContext)
                    if field.default is MISSING and field.default_factory is MISSING}
        required.update(
            event_manager=eventmanager,
            module_dispatcher_factory=lambda **_: None,
            message_queue=SimpleNamespace(bind=lambda _: None),
        )
        configure_chain_runtime_context_provider(lambda: ChainRuntimeContext(**required))
        name = "PT115Orchestrator"
        logger = logging.getLogger("pt115-host-contract")
        from app.adapters.external.plugin.client import PluginPackageSourceClient

        manifest = json.loads((ROOT / "package.v3.json").read_text())
        assert PluginPackageSourceClient.check_plugin_install_compatibility(manifest[name]) == (True, "")
        loader = PluginLoader(
            plugins_root=ROOT / "plugins.v3", import_preparer=lambda **_: None,
            import_scanner=lambda **_: None, log=logger,
        )
        cls, = loader.load(name, [], lambda candidate: candidate is not _PluginBase and issubclass(candidate, _PluginBase))
        assert cls.__name__ == name and cls.plugin_version == manifest[name]["version"]
        instance = cls()
        from app.plugins.pt115orchestrator import qb
        verify_downloader(qb)
        verify_cloud_reader()
        log = directory / "assistant.log"
        log.touch()
        instance.init_plugin({"enabled": True, "upload_logs": str(log)})
        assert instance.get_state() and instance.get_data_path().is_relative_to(directory)
        instance.init_plugin()
        assert not instance.get_state()

        api = FastAPI()
        projection = PluginProjection({name: instance})
        registration = FastAPIDynamicRouteRegistry(
            app=api, plugin_ids=lambda: [name], plugin_apis=projection.apis,
            verify_token=access.verify_token, verify_apikey=access.verify_apikey,
            prefix="/api/v1/plugin", log=logger,
        )
        credential = secrets.token_hex(24)
        configure_runtime_setting_provider(
            lambda key: credential if key == "API_TOKEN" else getattr(settings, key)
        )
        access.configure_token_codec(create_access_token, decode_access_token)
        access.set_token_identity_validator(lambda _payload: None)
        access.set_superuser_token_payload_provider(
            lambda: TokenPayload(sub=1, username="fixture-admin", super_user=True, level=1)
        )

        async def account_lookup(payload=Depends(access.verify_token)):
            return SimpleNamespace(is_active=payload.sub != 3, is_superuser=payload.sub == 1)

        api.dependency_overrides[get_current_user_async] = account_lookup
        registration.update(name, "add")
        base = f"/api/v1/plugin/{name}"
        async def verify_http():
            async with AsyncClient(transport=ASGITransport(app=api), base_url="http://pt115.test") as client:
                assert (await client.get(base + "/status")).status_code == 401
                assert (await client.get(base + "/status", headers={"X-API-KEY": credential})).status_code == 401
                for user, expected in ((2, 403), (3, 401), (1, 200)):
                    # Even administrator claims cannot override the currently loaded account role.
                    token = create_access_token(user, "actor", super_user=True)
                    header = {"Authorization": f"Bearer {token}"}
                    for route in ("/status", "/overview", "/cloud/items", "/cloud/scans", "/settings/discovery"):
                        response = await client.get(base + route, headers=header)
                        assert response.status_code == expected, (route, user, response.status_code)
                    queued = await client.post(base + "/cloud/scans", params={"root_id": 1}, headers=header)
                    assert queued.status_code == (409 if user == 1 else expected)
                    for action, payload in (
                        ("validate", {"enabled": False}), ("test-log", None), ("test-downloader", None),
                    ):
                        response = await client.post(base + "/settings/" + action, json=payload, headers=header)
                        status = {"validate": 200, "test-log": 422, "test-downloader": 422}[action] if user == 1 else expected
                        assert response.status_code == status, (action, user, response.status_code)
                    if user == 1:
                        invalid = await client.get(base + "/overview", params={"page": 0}, headers=header)
                        missing = await client.get(base + "/tasks/1/files", headers=header)
                        mutation = await client.post(base + "/status", headers=header)
                        assert (invalid.status_code, missing.status_code, mutation.status_code) == (422, 404, 405)

        asyncio.run(asyncio.wait_for(verify_http(), 20))
        registration.update(name, "remove")
        assert not any(route.path.startswith(base) for route in api.routes)
        print("MoviePilot SDK 导入、插件发现、配置重载、只读 HTTP 路由、认证、qB 客户端查询与 115 存储投影合同通过")


if __name__ == "__main__":
    run()
