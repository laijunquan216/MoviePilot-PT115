"""MoviePilot V3 插件入口。"""

from pathlib import Path
import sqlite3
from threading import RLock
from typing import Any

from fastapi import Depends

from app.api.dependencies.auth import get_current_active_superuser_async
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.plugin import _PluginBase

from .collector import Collector, now_ms
from .config import FORM_FIELDS, Settings
from .moviepilot import project_event
from .store import Store, StoreError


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
        self._collector: Collector | None = None
        self._lifecycle = RLock()

    def init_plugin(self, config: dict[str, Any] | None = None) -> None:
        with self._lifecycle:
            self.stop_service()
            if self._collector is not None:
                self._config_error = "旧采集器仍在退出，请在退出后重新载入配置"
                return
            self._configure(config)

    def _configure(self, config: dict[str, Any] | None) -> None:
        try:
            self._settings = Settings.load(config)
        except ValueError as exc:
            self._settings = Settings()
            self._config_error = str(exc)
            self._status = "invalid_config"
            return
        self._config_error = None
        if not self._settings.enabled:
            return
        try:
            store = Store(Path(self.get_data_path()) / "pt115.sqlite3")
            store.start()
        except StoreError as exc:
            self._config_error = str(exc)
            self._status = "storage_unavailable"
            return
        except (OSError, sqlite3.Error):
            self._config_error = "无法初始化插件数据库，请检查权限、容量和数据库状态"
            self._status = "storage_unavailable"
            return
        collector = Collector(store, self._settings)
        try:
            collector.start()
        except RuntimeError:
            store.stop()
            self._config_error = "无法启动后台采集器"
            self._status = "storage_unavailable"
            return
        self._collector = collector
        self._status = "configured"

    def get_state(self) -> bool:
        return self._status == "configured"

    def stop_service(self) -> None:
        with self._lifecycle:
            self._status = "disabled"
            if self._collector is not None:
                if self._collector.stop():
                    self._collector = None
                else:
                    self._status = "stopping"

    def close(self) -> None:
        self.stop_service()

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
            "storage_unavailable": "插件数据库不可用",
            "stopping": "采集器正在退出",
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
        collector = self._collector
        return {
            "status": self._status, "configuration_error": self._config_error,
            "collector": collector.health if collector is not None else None,
        }

    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event) -> None:
        self._observe("download", event)

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event) -> None:
        self._observe("transfer_complete", event)

    @eventmanager.register(EventType.TransferFailed)
    def on_transfer_failed(self, event: Event) -> None:
        self._observe("transfer_failed", event)

    def _observe(self, kind: str, event: Event) -> None:
        collector = self._collector
        if collector is not None and self.get_state():
            projected = project_event(kind, event, now_ms(), collector.settings.downloaders)
            if projected is not None:
                collector.offer(projected)
