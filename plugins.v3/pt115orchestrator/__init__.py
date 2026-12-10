"""MoviePilot V3 插件入口。"""

from typing import Any

from fastapi import Depends

from app.api.dependencies.auth import get_current_active_superuser_async
from app.sdk.plugin import _PluginBase

from .config import FORM_FIELDS, Settings


class PT115Orchestrator(_PluginBase):
    plugin_name = "PT115 自动化管理中心"
    plugin_desc = "只读观察 MoviePilot 下载、整理和 115 上传结果"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.1.0"
    plugin_author = "PT115"
    plugin_config_prefix = "pt115orchestrator_"
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._settings = Settings()
        self._status = "disabled"
        self._config_error: str | None = None

    def init_plugin(self, config: dict[str, Any] | None = None) -> None:
        self.stop_service()
        try:
            self._settings = Settings.load(config)
        except ValueError as exc:
            self._settings = Settings()
            self._config_error = str(exc)
            self._status = "invalid_config"
            return
        self._config_error = None
        self._status = "configured" if self._settings.enabled else "disabled"

    def get_state(self) -> bool:
        return self._status == "configured"

    def stop_service(self) -> None:
        self._status = "disabled"

    def get_form(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        fields = [
            {"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": component, "props": {"model": key, "label": label, **props}}
            ]}
            for component, key, label, props in FORM_FIELDS
        ]
        if self._config_error:
            fields.insert(0, {"component": "VAlert", "props": {
                "type": "error", "text": self._config_error,
            }})
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": fields}
        ]}], self._settings.model()

    def get_page(self) -> list[dict[str, Any]]:
        labels = {
            "disabled": "只读观察已停用",
            "configured": "观察范围已配置",
            "invalid_config": "观察配置无效",
        }
        return [{
            "component": "VAlert",
            "props": {"type": "info", "text": self._config_error or labels[self._status]},
        }]

    def get_api(self) -> list[dict[str, Any]]:
        return [{
            "path": "/status",
            "endpoint": self.read_status,
            "methods": ["GET"],
            "auth": "bear",
            "dependencies": [Depends(get_current_active_superuser_async)],
            "summary": "PT115 观察状态",
        }]

    async def read_status(self) -> dict[str, Any]:
        return {"status": self._status, "configuration_error": self._config_error}
