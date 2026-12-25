"""通过替身加载插件，确保离线测试不构造宿主服务。"""

import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
REFERENCES = ROOT.parent / "references"


def load_plugin():
    async def admin_dependency():
        raise AssertionError("离线替身不会处理认证")

    modules = {}
    for name in ("app", "app.api", "app.api.dependencies", "app.api.dependencies.auth",
                 "app.sdk", "app.sdk.config", "app.sdk.plugin", "app.sdk.events", "app.sdk.queries", "app.sdk.services", "app.sdk.security",
                 "app.schemas", "app.schemas.types", "fastapi", "qbittorrentapi"):
        modules[name] = ModuleType(name)
    modules["app.api.dependencies.auth"].get_current_active_superuser_async = admin_dependency
    modules["app.sdk.config"].settings = SimpleNamespace(TZ="Asia/Shanghai")
    modules["app.sdk.plugin"]._PluginBase = type(
        "PluginBase", (), {"get_data_path": lambda self: self.test_data_path}
    )
    modules["app.sdk.services"].DownloaderHelper = lambda: SimpleNamespace(get_config=lambda name: None)
    def deny_client(**kwargs):
        raise AssertionError("离线测试禁止创建真实下载器客户端")
    modules["qbittorrentapi"].Client = deny_client
    modules["app.sdk.security"].oauth2_scheme_manual_error = lambda: None
    modules["app.sdk"].queries = modules["app.sdk.queries"]
    modules["app.sdk.queries"].list_download_history = lambda **kwargs: SimpleNamespace(items=[], has_next=False)
    modules["app.sdk.queries"].list_transfer_history = lambda **kwargs: SimpleNamespace(items=[], has_next=False)
    modules["app.schemas.types"].EventType = SimpleNamespace(
        DownloadAdded="download", TransferComplete="complete", TransferFailed="failed")
    modules["app.sdk.events"].Event = SimpleNamespace
    modules["app.sdk.events"].eventmanager = SimpleNamespace(register=lambda event: lambda fn: fn)
    modules["fastapi"].Query = lambda **kwargs: SimpleNamespace(**kwargs)
    class HTTPException(Exception):
        def __init__(self, status_code, detail, headers=None):
            super().__init__(detail)
            self.status_code = status_code
    modules["fastapi"].HTTPException = HTTPException
    modules["fastapi"].Depends = lambda func: SimpleNamespace(dependency=func)
    modules["fastapi"].Request = type("Request", (), {})
    with patch.dict(sys.modules, modules), patch.object(sys, "path", [str(ROOT / "plugins.v3"), *sys.path]):
        plugin = importlib.import_module("pt115orchestrator")
    return plugin, admin_dependency
