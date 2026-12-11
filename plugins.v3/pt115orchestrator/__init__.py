"""MoviePilot V3 插件入口。"""

from datetime import date
from pathlib import Path, PurePosixPath
import sqlite3
from threading import Lock, RLock
from time import monotonic
from urllib.parse import urlencode
from typing import Annotated, Any
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, Query

from app.api.dependencies.auth import get_current_active_superuser_async
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.plugin import _PluginBase
from app.sdk.security import oauth2_scheme_manual_error

from . import cloud_index
from .cloud_provider import BrowseUnavailable, MoviePilotReader, browse, configured_storages
from .cloud_queries import media_row, object_detail, query_index, scan_overview
from .cloud_verify import MEDIA_TYPES, REDIRECT_PATH, save_checks, validate_strm
from .media_probe import inspect_range
from .cloud_scan import CloudSettings, CloudWorker, enqueue
from app.sdk.config import settings as host_settings
from .upload import cancel_replay, diagnostics as log_diagnostics, probe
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
    plugin_version = "0.2.5"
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
        self._probe_lock = Lock()
        self._browse_lock = Lock()
        self._last_request = {"browse": 0.0, "probe": 0.0}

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
                    cloud_index.register_roots(db, self._cloud.roots, self._cloud.native)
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
            ("cloud_native", "启用增强 115 只读索引", "VSwitch"),
            ("cloud_native_rpm", "每分钟增强查询上限", "VTextField"),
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
               "cloud_native": self._cloud.native, "cloud_native_rpm": self._cloud.native_rpm,
               "cloud_roots_json": self._cloud.roots_json, "cloud_strm_origin": self._cloud.strm_origin,
               "cloud_strm_probe": self._cloud.strm_probe,
               "cloud_strm_redirects": "\n".join(self._cloud.strm_redirects)}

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
            ("/cloud/items/{object_id}", self.read_cloud_item, "PT115 云端对象详情"),
            ("/cloud/storages", self.read_cloud_storages, "PT115 已配置的 u115 实例"),
            ("/cloud/browse", self.browse_cloud, "PT115 单层目录浏览"),
            ("/cloud/scans", self.read_cloud_scans, "PT115 索引覆盖和任务"),
            ("/cloud/native/duplicates", self.native_duplicates, "115 精确内容重复候选"),
            ("/cloud/native/diagnostics", self.native_diagnostics, "115 增强索引诊断"),
            ("/settings/discovery", self.discover_settings, "PT115 数据源发现"),
            ("/sources", self.read_sources, "PT115 日志采集诊断"),
            ("/upload-events", self.read_upload_events, "PT115 上传日志证据"),
        )] + [{
            "path": path, "endpoint": endpoint, "methods": ["POST"], "auth": "bear",
            "dependencies": [Depends(require_bearer), Depends(get_current_active_superuser_async)],
            "summary": summary,
        } for path, endpoint, summary in (
            ("/cloud/scans", self.request_cloud_scan, "提交只读索引扫描"),
            ("/cloud/scans/{scan_id}/control", self.control_scan, "暂停或恢复索引扫描"),
            ("/cloud/native/items/{object_id}/detail", self.check_native_detail, "按文件 ID 校验原生详情"),
            ("/cloud/items/{object_id}/verify", self.verify_cloud_item, "PT115 手动校验 STRM"),
            ("/cloud/verify", self.verify_cloud_batch, "PT115 小批量手动校验 STRM"),
            ("/settings/validate", self.validate_settings, "配置格式校验"),
            ("/sources/replay", self.queue_replay, "PT115 日志历史回补"),
            ("/sources/replay/cancel", self.cancel_log_replay, "PT115 取消历史回补"),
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

    def read_cloud_item(self, object_id: int) -> dict[str, Any]:
        detail = self._query_cloud(lambda db: object_detail(db, object_id), None)
        if detail is None:
            raise HTTPException(404, "对象不在活动索引范围")
        return detail

    def read_cloud_storages(self) -> dict[str, Any]:
        try:
            return {"items": configured_storages()}
        except Exception as exc:
            raise HTTPException(503, "无法读取宿主存储配置") from exc

    def browse_cloud(self, storage: Search, path: SourcePath = "/",
                     offset: Annotated[int, Query(ge=0, le=100000)] = 0) -> dict[str, Any]:
        if not self._browse_lock.acquire(blocking=False):
            raise HTTPException(429, "另一个目录请求正在执行")
        try:
            if monotonic() - self._last_request["browse"] < 1:
                raise HTTPException(429, "目录浏览请求过快")
            self._last_request["browse"] = monotonic()
            return browse(storage, path, offset)
        except BrowseUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, "存储或目录身份无法核对") from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "宿主目录读取失败") from exc
        finally:
            self._browse_lock.release()

    def verify_cloud_item(self, object_id: int, remote: bool = False) -> dict[str, Any]:
        return self._verify_media([object_id], remote)["items"][0]

    def verify_cloud_batch(self, body: dict[str, Any]) -> dict[str, Any]:
        ids, remote = body.get("ids"), body.get("remote", False)
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 3 or type(remote) is not bool
                or any(type(item) is not int or not 1 <= item <= 2**63 - 1 for item in ids)):
            raise HTTPException(422, "每次只允许明确指定一至三个索引对象")
        return self._verify_media(list(dict.fromkeys(ids)), remote)

    def _verify_media(self, ids: list[int], remote: bool) -> dict[str, Any]:
        if any(not 1 <= item <= 2**63 - 1 for item in ids):
            raise HTTPException(422, "索引对象 ID 无效")
        cfg = self._cloud
        collector = self._collector
        if not self.get_state() or collector is None or collector.cloud is None:
            raise HTTPException(409, "云端索引未启用")
        if remote and not cfg.strm_probe:
            raise HTTPException(409, "管理员尚未启用 STRM 网络校验")
        if not self._probe_lock.acquire(blocking=False):
            raise HTTPException(429, "另一个媒体校验正在执行")
        try:
            remaining = 10 - (monotonic() - self._last_request["probe"])
            if remote and remaining > 0:
                from math import ceil
                wait = ceil(remaining)
                raise HTTPException(429, f"远程字节校验全局间隔 10 秒，剩余 {wait} 秒",
                                    headers={"Retry-After": str(wait)})
            if remote:
                self._last_request["probe"] = monotonic()
            with collector.store.read() as db:
                rows = [media_row(db, item) for item in ids]
            if any(row is None for row in rows):
                raise HTTPException(404, "索引对象不在活动范围")
            if any(row["account_invalidated"] for row in rows):
                raise HTTPException(409, "存储账号证据已失效")
            if not cfg.strm_origin or any(row["kind"] != "file" or not row["strm_root"]
                                          or PurePosixPath(row["path"]).suffix.lower() not in MEDIA_TYPES for row in rows):
                raise HTTPException(422, "文件没有可核对的 STRM 根或支持的媒体格式")
            pending = {}
            attempts = {}
            for row in rows:
                if collector.stopping.is_set():
                    raise HTTPException(409, "采集实例已停止")
                path = PurePosixPath(row["path"])
                local = PurePosixPath(row["strm_root"]) / path.relative_to(row["root_path"])
                local = local.with_name(f"{local.name}.strm") if local.suffix.lower() == ".iso" else local.with_suffix(".strm")
                item = cloud_index.Item(row["provider_id"], row["parent_provider_id"], row["kind"],
                                        row["path"], row["size"], None, pickcode=row["pickcode"])
                checks = validate_strm(local, item, cfg.strm_origin)
                if remote and checks["locator"][0] == "pass":
                    # Reconstruct a minimal request; never forward arbitrary STRM query parameters.
                    url = f"{cfg.strm_origin}{REDIRECT_PATH}?{urlencode({'pickcode': row['pickcode']})}"
                    checks.update(inspect_range(url, cfg.strm_origin, cfg.strm_redirects, row["size"]))
                    if "pending_origin" in checks:
                        pending[row["id"]] = checks.pop("pending_origin")[1]
                checks["playback"] = ("unknown", "emby_playback_not_tested")
                with self._lifecycle, collector.store.write() as db:
                    current = media_row(db, row["id"], row["root_id"])
                    if self._collector is not collector or cfg != self._cloud or current != row:
                        raise HTTPException(409, "校验期间索引对象或配置发生变化")
                    save_checks(db, row["revision_id"], "strm", str(local), checks, now_ms())
                attempts[row["id"]] = [
                    {"check_kind": kind, "outcome": outcome, "reason": reason}
                    for kind, (outcome, reason) in checks.items()
                ]
            return {"items": [
                {**self.read_cloud_item(item), "pending_origin": pending.get(item), "attempt": attempts[item]}
                for item in ids
            ]}
        except (sqlite3.Error, StoreError) as exc:
            raise HTTPException(503, "无法保存 STRM 校验") from exc
        finally:
            self._probe_lock.release()

    def read_cloud_scans(self) -> dict[str, Any]:
        return {"enabled": self._cloud.enabled and self.get_state(),
                "native_enabled": self._cloud.native, "native_rpm": self._cloud.native_rpm,
                **self._query_cloud(scan_overview, {"roots": [], "scans": []})}

    def native_duplicates(self, page: Page = 1) -> dict[str, Any]:
        from .cloud_queries import duplicate_groups
        return self._query_cloud(lambda db: duplicate_groups(db, page), {"items": []})

    def native_diagnostics(self, reason: Search = "", page: Page = 1) -> dict[str, Any]:
        from .cloud_queries import native_diagnostics
        from .native_host import Unsupported, client_preflight, host_contract

        states = []
        if self._cloud.native:
            try:
                host = host_contract()
            except Unsupported as exc:
                states.append({"state": "fallback", "reason": str(exc), "fingerprints": exc.diagnostic})
            else:
                for storage in sorted({root.storage for root in self._cloud.roots}):
                    evidence, problem = client_preflight(host, storage)
                    states.append({"state": "ready" if problem is None else "waiting",
                                   "reason": problem, "checks": evidence})
        return {"adapters": states,
                **self._query_cloud(lambda db: native_diagnostics(db, reason, page), {"items": []})}

    def control_scan(self, scan_id: int, paused: bool) -> dict[str, Any]:
        collector = self._collector
        if collector is None or collector.cloud is None:
            raise HTTPException(409, "云端索引扫描未启用")
        with collector.store.write() as db:
            if not db.execute("""
                UPDATE cloud_scans SET paused=?,updated_at=? WHERE id=? AND state IN ('queued','running')
            """, (paused, now_ms(), scan_id)).rowcount:
                raise HTTPException(409, "扫描已结束或不存在")
        return {"paused": paused}

    def check_native_detail(self, object_id: int) -> dict[str, Any]:
        from .native_detail import verify_detail
        collector = self._collector
        worker = collector.cloud if collector else None
        if worker is None or worker.native is None or collector.stopping.is_set():
            raise HTTPException(409, "增强索引尚未启用")
        if not worker.native_lock.acquire(blocking=False):
            raise HTTPException(409, "增强索引正在执行元数据请求")
        try:
            return verify_detail(collector.store, worker.native, object_id, now_ms())
        finally:
            worker.native_lock.release()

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

    def cancel_log_replay(self, source: SourcePath) -> dict[str, str]:
        with self._lifecycle:
            collector = self._collector
            try:
                location = absolute_path(source)
            except ValueError as exc:
                raise HTTPException(422, "日志路径无效") from exc
            if collector is None or location not in self._settings.active_logs or not self.get_state():
                raise HTTPException(409, "日志观察未启用")
            try:
                accepted = cancel_replay(collector.store, location, now_ms())
            except (StoreError, sqlite3.Error) as exc:
                raise HTTPException(503, "无法保存取消请求") from exc
            if not accepted:
                raise HTTPException(409, "暂无已持久化的回补任务")
        return {"status": "cancel_requested"}

    def read_upload_events(self, page: Page = 1, page_size: PageSize = 20,
                           unassigned: bool = True, from_day: date | None = None,
                           to_day: date | None = None, search: Search = "") -> dict[str, Any]:
        try:
            filters = Filters.load("", "", "", from_day, to_day, self._settings.log_timezone)
        except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
            raise HTTPException(422, "日志证据日期范围无效") from exc
        store = self._read_store()
        try:
            if store is not None:
                with store.read() as db:
                    return log_events(db, filters, page, page_size, unassigned, search.strip())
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
