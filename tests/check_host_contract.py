"""用固定 MoviePilot 项目的测试装配验证插件发现、真实路由和认证合同。

在装有参考仓库锁定依赖的 Python 3.14 环境运行此脚本。宿主测试后端使用临时
SQLite，站点动态资源与用户查询端口使用测试替身。不会启动 MoviePilot 服务。
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import MISSING, fields
import json
import logging
import os
from pathlib import Path
import secrets
import socket
from threading import Event as StopSignal
import sys
from urllib.parse import urlsplit
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


from support import MOVIEPILOT_REFERENCE, ROOT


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

    from app.application.service import configure_service_directory, reset_service_directory
    from app.schemas.system import DownloaderConf
    from app.schemas.types import SystemConfigKey

    calls = []
    info_hash = "a" * 40
    payloads = {
        "/api/v2/torrents/info": [{"hash": info_hash, "completed": 5}],
        "/api/v2/torrents/files": [{"index": 0, "name": "example.mkv", "size": 5}],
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
        response._content = json.dumps(payloads[endpoint]).encode()
        return response

    configuration = DownloaderConf(
        name="fixture", type="qbittorrent", enabled=True,
        config={"host": "https://qb.fixture.invalid", "apikey": secrets.token_hex(24),
                "username": "fixture-user", "password": secrets.token_hex(24)},
    )

    def load_configs(config_key, config_type):
        assert config_key == SystemConfigKey.Downloaders and config_type is DownloaderConf
        return [configuration, configuration.model_copy(update={"name": "disabled", "enabled": False})]

    def deny_modules(_):
        raise AssertionError("只读查询不得实例化宿主下载器")

    configure_service_directory(configs=load_configs, modules=deny_modules)
    try:
        assert qb.DownloaderHelper().get_config("disabled") is None
        with patch("requests.sessions.Session.request", respond):
            reader = qb.QbReader("fixture")
            assert reader.torrents([info_hash])[0]["completed"] == 5
            assert reader.files(info_hash)[0]["name"] == "example.mkv"
    finally:
        reset_service_directory()
    assert [endpoint for endpoint, _ in calls] == list(payloads)
    assert calls[0][1]["hashes"] == info_hash and calls[1][1]["hash"] == info_hash

def verify_history_and_events(instance, directory: Path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.query import DataQueryService, configure_data_query_service, reset_data_query_service
    from app.db.adapters.query import SqlAlchemyDataQueryAdapter
    from app.db.models.downloadhistory import DownloadHistory
    from app.db.models.transferhistory import TransferHistory
    from app.plugins.pt115orchestrator.config import Settings
    from app.plugins.pt115orchestrator.moviepilot import backfill, record
    from app.plugins.pt115orchestrator.store import Store
    from app.runtime.event.binding import EventHandlerBinding
    from app.schemas.types import EventType
    from app.sdk.events import DownloadAddedContractData, TransferResultContractData, eventmanager

    engine = create_engine(f"sqlite:///{directory / 'history.sqlite3'}")
    sessions = sessionmaker(bind=engine)
    adapter = SqlAlchemyDataQueryAdapter(sessions)
    configure_data_query_service(DataQueryService(subscriptions=adapter, histories=adapter, async_executor=None))
    settings = Settings.load({"enabled": True, "downloaders": "fixture"})
    moment = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    now = int(moment.timestamp() * 1000)
    stamp = moment.isoformat()
    info_hash = "b" * 40
    source_path = "/downloads/fixture.mkv"
    target_path = "/library/fixture.mkv"
    store = Store(directory / "observations.sqlite3")
    store.start()
    try:
        DownloadHistory.__table__.create(engine)
        TransferHistory.__table__.create(engine)
        with sessions.begin() as session:
            session.add(DownloadHistory(id=11, downloader="fixture", download_hash=info_hash,
                                        path=source_path, title="合成电影", type="电影", date=stamp))
            session.add(TransferHistory(id=12, downloader="fixture", download_hash=info_hash,
                                        src=source_path, dest=target_path, status=True, date=stamp))
        backfill(store, "download", settings, now, StopSignal())
        backfill(store, "transfer", settings, now, StopSignal())

        received = []
        collector = SimpleNamespace(settings=settings, offer=received.append)
        owner = "pt115-contract-fixture"
        eventmanager.register_handler_instance_resolver(
            owner, lambda cls: EventHandlerBinding(instance, owner) if cls is type(instance) else None,
        )
        with patch.object(instance, "_collector", collector), patch.object(instance, "_status", "configured"):
            try:
                eventmanager.start()
                eventmanager.enable_event_handler(type(instance))
                eventmanager.send_event_strict(EventType.DownloadAdded, DownloadAddedContractData(
                    hash=info_hash, context={}, downloader="fixture", task_action="created",
                    idempotency_key="download.added:11:" + "b" * 32 + ":v1",
                ))
                eventmanager.send_event_strict(EventType.TransferComplete, TransferResultContractData(
                    downloader="fixture", download_hash=info_hash, transfer_history_id=12,
                ))
                eventmanager.send_event_strict(EventType.TransferFailed, TransferResultContractData(
                    downloader="fixture", download_hash=info_hash, transfer_history_id=13,
                ))
            finally:
                eventmanager.disable_event_handler(type(instance))
                eventmanager.unregister_handler_instance_resolver(owner)
                eventmanager.stop()

        assert [(row["history_id"], row.get("success")) for _, row in received] == [
            (11, None), (12, True), (13, False),
        ]
        with store.write() as connection:
            for key, row in received:
                record(connection, key, row, "event")
        with store.read() as connection:
            results = connection.execute(
                "SELECT history_id, src, dest, action, success FROM mp_observations ORDER BY history_id"
            ).fetchall()
        assert [tuple(row) for row in results] == [
            (11, source_path, None, "created", None),
            (12, source_path, target_path, None, 1),
            (13, None, None, None, 0),
        ]
    finally:
        store.stop()
        engine.dispose()
        reset_data_query_service()


def verify_package(name: str, manifest: dict, directory: Path) -> None:
    from app.adapters.external.plugin.client import PluginMarketTransport, PluginPackageSourceClient
    from app.adapters.system.plugin.package import PluginPackageManager
    from app.domain.plugin import build_plugin_release_install_plan
    from app.runtime.config import settings
    from app.runtime.settings import configure_runtime_setting_provider
    from packaging.version import Version
    from version import APP_VERSION

    assert PluginPackageSourceClient.check_plugin_install_compatibility(manifest) == (True, "")
    if Version(APP_VERSION) == Version("3.3.0"):
        old_manifest = {**manifest, "system_version": ">=3.3.2,<4"}
        assert not PluginPackageSourceClient.check_plugin_install_compatibility(old_manifest)[0]
    plan, message = build_plugin_release_install_plan(
        plugin_id=name, metadata=manifest, release_version=None, release_items=(), current_version=APP_VERSION,
    )
    assert plan is not None and plan.release_tag is None, message

    configure_runtime_setting_provider(
        lambda key: str(ROOT) if key == "PLUGIN_LOCAL_REPO_PATHS" else getattr(settings, key)
    )
    transport = PluginMarketTransport()
    candidate = transport.get_local_plugin_candidates()[name]
    assert candidate["version"] == manifest["version"] and candidate["system_version_compatible"]
    source = PluginPackageSourceClient(transport=transport)
    destination = directory / "managed-plugins"
    destination.mkdir()
    packages = PluginPackageManager(source=source, plugin_root=destination)
    source_url = source.make_local_repo_url(name, ROOT, "v3")
    success, message = packages.install_local_raw(name, repo_url=source_url)
    assert success, message
    relative = Path("dist/assets/remoteEntry.js")
    installed = destination / name.lower()
    original = ROOT / "plugins.v3" / name.lower()
    assert (installed / "__init__.py").read_bytes() == (original / "__init__.py").read_bytes()
    assert (installed / relative).read_bytes() == (original / relative).read_bytes()


def run() -> None:
    sys.path.insert(0, str(MOVIEPILOT_REFERENCE))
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
        manifest = json.loads((ROOT / "package.v3.json").read_text())
        verify_package(name, manifest[name], directory)
        loader = PluginLoader(
            plugins_root=ROOT / "plugins.v3", import_preparer=lambda **_: None,
            import_scanner=lambda **_: None, log=logger,
        )
        cls, = loader.load(name, [], lambda candidate: candidate is not _PluginBase and issubclass(candidate, _PluginBase))
        assert cls.__name__ == name and cls.plugin_version == manifest[name]["version"]
        instance = cls()
        from app.plugins.pt115orchestrator import qb
        verify_downloader(qb)
        verify_history_and_events(instance, directory)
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
                    for route in ("/status", "/overview"):
                        response = await client.get(base + route, headers=header)
                        assert response.status_code == expected, (route, user, response.status_code)
                    if user == 1:
                        invalid = await client.get(base + "/overview", params={"page": 0}, headers=header)
                        missing = await client.get(base + "/tasks/1/files", headers=header)
                        mutation = await client.post(base + "/status", headers=header)
                        assert (invalid.status_code, missing.status_code, mutation.status_code) == (422, 404, 405)

        asyncio.run(asyncio.wait_for(verify_http(), 20))
        registration.update(name, "remove")
        assert not any(route.path.startswith(base) for route in api.routes)
        print("MoviePilot SDK 导入、市场版本准入、本地仓安装、插件发现、配置重载、真实历史回补、事件投递、只读 HTTP 路由、认证和 qB 客户端查询合同通过")


if __name__ == "__main__":
    run()
