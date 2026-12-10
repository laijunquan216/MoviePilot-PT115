"""MoviePilot V3 插件入口。"""

from datetime import date
from pathlib import Path, PurePosixPath
import sqlite3
from threading import RLock
from typing import Annotated, Any
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, Query

from app.api.dependencies.auth import get_current_active_superuser_async
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.plugin import _PluginBase
from app.sdk.security import oauth2_scheme_manual_error

from . import cloud_index
from .cloud_provider import MoviePilotReader
from .cloud_queries import query_index, scan_overview
from .cloud_scan import CloudSettings, CloudWorker, enqueue
from app.sdk.config import settings as host_settings
from .upload import diagnostics as log_diagnostics, probe
from .collector import Collector, now_ms
from .config import FORM_FIELDS, Settings, absolute_path
from .diagnostics import discover, source_config, test_downloader
from .moviepilot import project_event
from .statistics import Filters, file_page, log_events, overview
from .store import Store, StoreError


Page = Annotated[int, Query(ge=1, le=100000)]
PageSize = Annotated[int, Query(ge=1, le=100)]
Search = Annotated[str, Query(max_length=256)]

SourcePath = Annotated[str, Query(min_length=1, max_length=1024)]


def require_bearer(token: Annotated[str | None, Depends(oauth2_scheme_manual_error)]) -> None:
    # 宿主的 bear 路由也兼容实例级 API Key。观察数据要求管理员登录会话。
    if not token:
        raise HTTPException(401, "需要管理员登录", headers={"WWW-Authenticate": "Bearer"})


class PT115Orchestrator(_PluginBase):
    plugin_name = "PT115 自动化管理中心"
    plugin_desc = "只读观察 MoviePilot 下载、整理和 115 上传，统一管理 115 云端索引"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.2.2"
    plugin_author = "PT115"
    plugin_config_prefix = "pt115orchestrator_"
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._settings = Settings()
        self._cloud = CloudSettings()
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
            self._settings = Settings.load(config, host_settings.TZ)
            self._cloud = CloudSettings.load(config)
        except ValueError as exc:
            self._settings = Settings()
            self._cloud = CloudSettings()
            self._config_error = str(exc)
            self._status = "invalid_config"
            return
        self._config_error = None
        if not self._settings.enabled and not self._cloud.enabled:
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
        collector = Collector(store, self._settings if self._settings.enabled else Settings())
        try:
            if self._cloud.enabled:
                with store.write() as db:
                    cloud_index.register_roots(db, self._cloud.roots)
                collector.cloud = CloudWorker(store, self._cloud, collector.stopping, MoviePilotReader())
            collector.start()
        except (RuntimeError, sqlite3.Error):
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
        for key, label, component in (
            ("cloud_enabled", "启用云端索引扫描", "VSwitch"),
            ("cloud_roots_json", "云端索引根（JSON 数组）", "VTextarea"),
            ("cloud_strm_origin", "STRM 跳转源站", "VTextField"),
        ):
            fields.append({"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": component, "props": {"model": key, "label": label}},
            ]})
        if self._config_error:
            fields.insert(0, {"component": "VAlert", "props": {
                "type": "error", "text": self._config_error,
            }})
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": fields}
        ]}], {**self._settings.model(), "cloud_enabled": self._cloud.enabled,
               "cloud_roots_json": self._cloud.roots_json, "cloud_strm_origin": self._cloud.strm_origin}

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

    @staticmethod
    def get_render_mode() -> tuple[str, str | None]:
        assets = Path(__file__).parent / "dist" / "assets"
        return ("vue", "dist/assets") if (assets / "remoteEntry.js").is_file() else ("vuetify", None)

    def get_sidebar_nav(self) -> list[dict[str, Any]]:
        return [{"nav_key": "cloud-index", "title": "PT115 云端索引",
                 "section": "organize", "permission": "admin", "icon": "mdi-cloud-search"}]

    def get_api(self) -> list[dict[str, Any]]:
        return [{
            "path": path,
            "endpoint": endpoint,
            "methods": ["GET"],
            "auth": "bear",
            "dependencies": [Depends(require_bearer), Depends(get_current_active_superuser_async)],
            "summary": summary,
        } for path, endpoint, summary in (
            ("/status", self.read_status, "PT115 观察状态"),
            ("/overview", self.read_overview, "PT115 统计"),
            ("/tasks/{task_id}/files", self.read_files, "PT115 任务文件"),
            ("/cloud/items", self.read_cloud, "PT115 云端对象"),
            ("/cloud/scans", self.read_cloud_scans, "PT115 索引覆盖和任务"),
            ("/settings/discovery", self.discover_settings, "PT115 数据源发现"),
            ("/sources", self.read_sources, "PT115 日志采集诊断"),
            ("/upload-events", self.read_upload_events, "PT115 上传日志证据"),
        )] + [{
            "path": path, "endpoint": endpoint, "methods": ["POST"], "auth": "bear",
            "dependencies": [Depends(require_bearer), Depends(get_current_active_superuser_async)],
            "summary": summary,
        } for path, endpoint, summary in (
            ("/cloud/scans", self.request_cloud_scan, "提交只读索引扫描"),
            ("/settings/validate", self.validate_settings, "配置格式校验"),
            ("/sources/replay", self.queue_replay, "PT115 日志历史回补"),
            ("/settings/test-log", self.check_log, "日志可读性检查"),
            ("/settings/test-downloader", self.check_downloader, "下载器只读连接检查"),
        )]

    def discover_settings(self) -> dict[str, Any]:
        status = "not_initialized"
        version = None
        store = self._read_store()
        if store:
            try:
                with store.read() as db:
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    status = "readable"
            except (OSError, sqlite3.Error):
                status = "unavailable"
        return {**discover(), "database": {"status": status, "version": version},
                "collector": self._collector.health if self._collector else None,
                "sources": source_config(self._settings)}

    def validate_settings(self, config: dict[str, Any]) -> dict[str, Any]:
        try:
            Settings.load(config, host_settings.TZ)
            CloudSettings.load(config)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"valid": True}

    def check_log(self, path: SourcePath = "") -> dict[str, Any]:
        try:
            info = probe(absolute_path(path))
            info.pop("identity", None)
            return info
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def check_downloader(self, name: Search = "") -> dict[str, Any]:
        if not name or name not in discover()["downloaders"]:
            raise HTTPException(422, "请选择 MoviePilot 已启用的 qBittorrent 实例")
        return {"connected": test_downloader(name)}

    def _query_cloud(self, query, unavailable) -> dict[str, Any]:
        store = self._read_store()
        if store:
            try:
                with store.read() as db:
                    if db.execute("PRAGMA user_version").fetchone()[0] >= 5:
                        return query(db)
            except sqlite3.Error as exc:
                raise HTTPException(503, "PT115 云端索引暂不可读") from exc
        return unavailable

    def read_cloud(self, page: Page = 1, page_size: PageSize = 20, role: Search = "",
                   name: Search = "", file_id: Search = "", tmdb_id: Search = "") -> dict[str, Any]:
        if role and role not in cloud_index.ROLES:
            raise HTTPException(422, "无效的索引范围")
        try:
            return self._query_cloud(
                lambda db: query_index(db, page, page_size, role, name.strip(), file_id.strip(), tmdb_id.strip()),
                {"items": [], "total": 0, "page": page, "page_size": page_size},
            )
        except ValueError as exc:
            raise HTTPException(422, "无效的索引筛选条件") from exc

    def read_cloud_scans(self) -> dict[str, Any]:
        return {"enabled": self._cloud.enabled and self.get_state(),
                **self._query_cloud(scan_overview, {"roots": [], "scans": []})}

    def request_cloud_scan(self, root_id: Annotated[int, Query(ge=1, le=2**63-1)],
                           mode: Search = "incremental", target_id: Search = "") -> dict[str, Any]:
        with self._lifecycle:
            collector = self._collector
            if collector is None or collector.cloud is None or collector.stopping.is_set() or not self.get_state():
                raise HTTPException(409, "云端索引扫描未启用")
            try:
                with collector.store.write() as db:
                    return {"scan_id": enqueue(db, root_id, target_id or None, mode, now_ms())}
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except (StoreError, sqlite3.Error) as exc:
                raise HTTPException(503, "PT115 云端扫描队列暂不可写") from exc

    def _read_store(self) -> Store | None:
        # 数据目录名称由 MoviePilot 按插件实例分配，停用后管理员仍可查询已有历史。
        path = Path(self.get_data_path()) / "pt115.sqlite3"
        return Store(path) if path.is_file() else None

    def read_overview(self, page: Page = 1, page_size: PageSize = 20,
                      resource: Search = "", site: Search = "", result: Search = "",
                      from_day: date | None = None, to_day: date | None = None,
                      timezone: Search = "") -> dict[str, Any]:
        try:
            filters = Filters.load(resource, site, result, from_day, to_day, timezone or self._settings.log_timezone)
        except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
            raise HTTPException(422, "无效的上传状态、日期范围或时区") from exc
        store = self._read_store()
        try:
            if store is not None:
                with store.read() as db:
                    return {"available": True, **overview(db, filters, page, page_size, bool(self._settings.active_logs))}
            return {"available": False, "items": [], "total": 0}
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "PT115 观察数据库暂时不可用") from exc

    def read_files(self, task_id: int, page: Page = 1, page_size: PageSize = 20) -> dict[str, Any]:
        store = self._read_store()
        if store is not None and 1 <= task_id <= 2**63 - 1:
            try:
                with store.read() as db:
                    result = file_page(db, task_id, page, page_size, bool(self._settings.active_logs))
                if result is not None:
                    return result
            except (OSError, sqlite3.Error) as exc:
                raise HTTPException(503, "PT115 观察数据库暂时不可用") from exc
        raise HTTPException(404, "未找到对应的 PT115 下载任务")

    async def read_status(self) -> dict[str, Any]:
        collector = self._collector
        return {
            "status": self._status, "configuration_error": self._config_error,
            "collector": collector.health if collector is not None else None,
            "log_timezone": self._settings.log_timezone,
            "sources": source_config(self._settings),
        }

    def read_sources(self) -> dict[str, Any]:
        configured = self._settings
        logs = configured.upload_logs
        enabled = bool(configured.active_logs)
        store = self._read_store()
        try:
            if store is not None:
                with store.read() as db:
                    return {"items": [log_diagnostics(db, location, enabled) for location in logs]}
            return {"items": [log_diagnostics(None, location, enabled) for location in logs]}
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(503, "PT115 数据源诊断暂不可用") from exc

    def queue_replay(self, source: SourcePath, from_day: date | None = None,
                     to_day: date | None = None) -> dict[str, str]:
        with self._lifecycle:
            if not self.get_state() or self._collector is None:
                raise HTTPException(409, "请先启用日志观察")
            try:
                location = absolute_path(source)
                dates = Filters.load("", "", "", from_day, to_day, self._settings.log_timezone)
            except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
                raise HTTPException(422, "回补日志路径或日期无效") from exc
            if location not in self._settings.active_logs:
                raise HTTPException(422, "只能回补当前启用的日志")
            try:
                accepted = self._collector.offer_replay(location, dates.start, dates.end)
            except (OSError, sqlite3.Error, ValueError) as exc:
                raise HTTPException(503, "PT115 无法读取回补状态") from exc
            if not accepted:
                raise HTTPException(409, "该日志已有回补任务，或采集队列已满")
        return {"status": "queued"}

    def read_upload_events(self, page: Page = 1, page_size: PageSize = 20,
                           unassigned: bool = True, from_day: date | None = None,
                           to_day: date | None = None) -> dict[str, Any]:
        try:
            filters = Filters.load("", "", "", from_day, to_day, self._settings.log_timezone)
        except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
            raise HTTPException(422, "日志证据日期范围无效") from exc
        store = self._read_store()
        try:
            if store is not None:
                with store.read() as db:
                    return log_events(db, filters, page, page_size, unassigned)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "PT115 观察数据库暂时不可用") from exc
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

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
        if collector is not None and collector.settings.history_enabled and self.get_state():
            projected = project_event(kind, event, now_ms(), collector.settings.downloaders)
            if projected is not None:
                collector.offer(projected)
