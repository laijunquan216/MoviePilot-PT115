"""MoviePilot V3 插件入口。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from functools import partial
from pathlib import Path, PurePosixPath
import json
import logging
import sqlite3
from threading import Event as ThreadEvent, Lock, RLock
from time import monotonic, time
from typing import Annotated, Any
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, Query, Request

from app.api.dependencies.auth import get_current_active_superuser_async
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.plugin import _PluginBase
from app.sdk.security import oauth2_scheme_manual_error

from . import package_sealed, package_duplicates, package_recognition, package_host, cloud_index, package_discovery, package_manifest, package_root_source, package_readonly_plan, package_preflight, package_execution_gate, core_config, core_mp_adapter, core_ledger, core_executor, core_jobs, core_probe, pt_pipeline, pt_verifier, pt_cleanup, pt_scheduler

# 任务进度页复用清理门禁的最终评估器，避免维护第二套资格判断。
pt_pipeline._cleanup_evaluator = pt_cleanup.evaluate_cleanup_gates
from .cloud_provider import BrowseUnavailable, MoviePilotReader, browse, configured_storages
from .cloud_queries import media_row, object_detail, query_index, scan_overview
from .cloud_verify import MEDIA_TYPES, save_checks, validate_strm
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
_logger = logging.getLogger(__name__)

SourcePath = Annotated[str, Query(min_length=1, max_length=1024)]


def require_bearer(
    request: Request,
    token: Annotated[str | None, Depends(oauth2_scheme_manual_error)] = None,
) -> None:
    # 兼容管理员 Bearer JWT 与宿主实例级 API_TOKEN（X-API-KEY / apikey / token）；
    # 真实凭据比对与超级管理员身份校验统一交由宿主 verify_token + get_current_active_superuser_async 执行。
    has_api_cred = bool(
        request.headers.get("X-API-KEY")
        or request.query_params.get("apikey")
        or request.query_params.get("token")
    )
    if not token and not has_api_cred:
        raise HTTPException(401, "需要管理员登录或有效的 API Key", headers={"WWW-Authenticate": "Bearer"})


class PT115Orchestrator(_PluginBase):
    plugin_name = "PT115 自动化管理中心"
    plugin_desc = "PT 下载与 115 云端自动化：资源库账本、大包筛选洗版、STRM 生成与刮削、核验与空间清理、自动追片调度"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.9.97"
    plugin_author = "PT115"
    plugin_config_prefix = "pt115orchestrator_"
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._public_settings = (False, "")
        self._sealed_routes = package_sealed.configured_routes(None)
        self._settings = Settings()
        self._package_source = package_root_source.PackageRootSource()
        self._cloud = CloudSettings()
        self._status = "disabled"
        self._config_error: str | None = None
        self._collector: Collector | None = None
        self._lifecycle = RLock()
        self._sealed_lock = Lock()
        self._public_native = None
        self._sealed_report = self._sealed_copy = self._sealed_native = None
        self._probe_lock = Lock()
        self._auto_probe_lock = Lock()
        self._auto_probed_screen_job_ids: set[str] = set()
        self._pt_verify_jobs: dict[str, str] = {}
        self._browse_lock = Lock()
        self._last_request = {"browse": 0.0, "probe": 0.0}
        self._active_write_store: Store | None = None
        self._write_store_depth = 0
        self._initialized = False
        self._core_jobs = core_jobs.CoreJobManager(
            write_store_factory=self._writable_store,
            read_store_factory=self._read_store,
        )
        self._scrape_queue = core_executor.AsyncScrapeQueue(
            write_store_factory=self._writable_store,
        )

    def init_plugin(self, config: dict[str, Any] | None = None) -> None:
        with self._lifecycle:
            self.stop_service()
            if self._collector is not None:
                self._config_error = "旧采集器仍在退出，请在退出后重新载入配置"
                return
            self._configure(config)

    def _configure(self, config: dict[str, Any] | None) -> None:
        self._initialized = True
        try:
            self._cloud = CloudSettings.load(config)
            self._public_settings = package_recognition.public_settings(config)
            self._sealed_routes = package_sealed.configured_routes(config)
            sealed_only = False
            if (config and config.get("enabled") is True and self._public_settings[0]
                    and not self._cloud.enabled and not self._cloud.strm_probe):
                try:
                    package_sealed.mounted_claim(self._public_settings)
                except (OSError, KeyError, TypeError, ValueError, OverflowError):
                    pass  # 普通实例仍按原有观察范围校验。
                else:
                    sealed_only = True
            self._settings = Settings.load(config, host_settings.TZ, sealed_only=sealed_only)
        except ValueError as exc:
            self._public_settings = (False, "")
            self._settings = Settings()
            self._cloud = CloudSettings()
            self._config_error = str(exc)
            self._status = "invalid_config"
            return
        self._config_error = None
        if sealed_only:
            self._status = "configured"
            return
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
                if self._cloud.native:
                    collector.cloud.packages = package_host.PackageHost(self, collector.cloud)
            collector.start()
        except (RuntimeError, sqlite3.Error):
            store.stop()
            self._config_error = "无法启动后台采集器"
            self._status = "storage_unavailable"
            return
        self._collector = collector
        self._status = "configured"
        self._resume_pt_verify_job(store)
        try:
            # 先接管单任务 pt_verify，再清扫所有未在当前内存活跃执行的遗留 running 任务（含批量 pt_verify，防止重启后永久卡 running）
            core_jobs.mark_stale_running_jobs_interrupted(
                store,
                exclude_job_ids=self._core_jobs.active_job_ids(),
            )
        except Exception:
            pass
        try:
            # 升级/启动时补齐 core_library_ledger 高频查询索引（幂等，已有索引立即返回）
            with store.write() as db:
                core_ledger.ensure_ledger_schema(db)
        except Exception:
            pass
        try:
            # 升级/启动时自动将历史大 package_screen result_json 落表瘦身并回收空间（保留探测缓存与执行记录）
            core_jobs.compact_core_jobs_history(store)
        except Exception as exc:
            _logger.warning("PT115 启动数据库瘦身跳过: %s", exc)
        try:
            # 升级启动时对最近筛选结果执行一次纯本地存量纯 DV P5 清扫（0 次 115 请求），把被父目录 HDR 掩盖误放行的项立即降回
            boot_cfg = core_config.load_core_config(store)
            if boot_cfg.priority_rule_group:
                sweep_res = core_probe.sweep_pure_dv_in_latest_screening(
                    store, boot_cfg, core_mp_adapter.MPNativeAdapter(),
                )
                if sweep_res.get("swept"):
                    _logger.info(
                        "PT115 启动存量纯 DV P5 零请求清扫完成: 降回 %d 项",
                        int(sweep_res.get("demoted_count") or 0),
                    )
        except Exception:
            pass
        try:
            # 升级启动时零请求对账存量确定性拦截记录（探测门拦截 + 重名冲突拦截），自动清出残留假待处理
            core_executor.reconcile_blocked_steps_in_latest_screening(store)
        except Exception:
            pass
        try:
            self._maybe_catchup_auto_probe_on_boot(store)
        except Exception:
            pass

    def _resume_pt_verify_job(self, store: Store) -> None:
        """宿主重启后接管上次未完成的单任务云端核验。"""
        try:
            job = core_jobs.get_latest_job(store, "pt_verify")
            progress = (job or {}).get("progress") or {}
            pipeline_id = str(progress.get("pipeline_id") or "").strip()
            if not job or job.get("status") != "running" or not pipeline_id:
                return
            core_jobs.finish_job(
                store, str(job["job_id"]), status="failed", phase="recovered",
                progress=progress, error="宿主重启后重新接管核验任务",
            )
            self.verify_pt_task(pipeline_id, {"cloud_verify": True, "async_mode": False})
        except (OSError, sqlite3.Error, StoreError, ValueError):
            # 恢复失败不影响插件正常启动，管理员仍可从清理页重新核验。
            return

    def get_state(self) -> bool:
        return self._status == "configured"

    def _collect_package_roots(
        self, permit: package_root_source.CollectionPermit,
        read_id: Callable[[str], package_root_source.DirectoryMetadata], *, enabled: bool = False,
    ) -> None:
        """由管理员核验入口装配。停止、重载或新一轮核验均使旧轮次失效。"""
        with self._lifecycle:
            pending = package_root_source.PackageRootSource()
            self._package_source = pending
            if (enabled is not True or not self.get_state()
                    or not self._cloud.enabled or not self._cloud.native):
                raise PermissionError("增强根核验未启用")
            store = self._collector.store if self._collector else self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")

        def check_current() -> None:
            if not self.get_state() or self._package_source is not pending:
                raise PermissionError("增强根核验已失效")

        def before_read() -> None:
            with self._lifecycle:
                check_current()
                package_discovery.check_configured_roots(self._cloud.roots, permit.roots)
                check_current()

        # 连接关闭后只核对轮次和状态，避免在末次版本检查后再次等待生命周期锁。
        collector = package_root_source.RootCollector(
            permit, read_id, before_read=before_read, check_active=check_current)
        snapshot = collector.collect(store, enabled=True)
        with self._lifecycle:
            check_current()
            start = self._check_package_snapshot(store, snapshot, permit.root_id)
            check_current()
            self._package_source = replace(snapshot, available_at=start)

    @staticmethod
    @contextmanager
    def _guard_package_index(store: Store) -> Iterator[None]:
        # data_version 只能在同一连接比较。独立只读连接不持有快照，
        # 覆盖授权读取、读连接关闭及退出期限检查期间的并发提交。
        with store.guard_session(), store.read() as monitor:
            monitor.rollback()
            stamp = package_manifest.summary_scan_stamp(monitor, None, (), enabled=True, admin=True)
            yield
            package_manifest.check_final_scan_version(monitor, stamp)

    def _check_package_snapshot(self, store: Store, snapshot: package_root_source.PackageRootSource,
                                root_id: int) -> int:
        window = package_root_source.ProofWindow()
        with self._guard_package_index(store):
            with store.read() as db:
                package_discovery._configured_scope(
                    db, snapshot, root_id, self._cloud.roots, True, True, window=window)
            window.check()
        # 版本复核和观察连接关闭也可能跨越截止时间。
        window.check()
        return window.start

    def _register_package_root_batch(
        self, permits: tuple[package_root_source.CollectionPermit, ...], *,
        start: package_root_source.AuditCounters,
    ) -> str:
        """仅供隔离宿主在首次采集前调用，不安装快照或授予权限。"""
        with self._lifecycle:
            store = self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")
            return package_root_source.register_root_batch(store, permits, start)

    def _diagnose_package_root_batch(
        self, permits: tuple[package_root_source.CollectionPermit, ...], *,
        start: package_root_source.AuditCounters,
        t1_digest: str | None = None,
    ) -> package_root_source.RootRegistrationReport:
        """隔离宿主冻结采集后只读诊断，不补写登记。"""
        with self._lifecycle:
            store = self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")
            return package_root_source.diagnose_root_registration(
                store, permits, start, t1_digest=t1_digest,
            )

    def _reconcile_package_root_interruption(
        self, permits: tuple[package_root_source.CollectionPermit, ...], *,
        checkpoints: tuple[package_root_source.AuditCounters, ...], t1_digest: str,
        unverified: str | None = None,
        unverified_end: package_root_source.AuditCounters | None = None,
        missing_end: tuple[str, package_root_source.AuditCounters] | None = None,
    ) -> package_root_source.RootBatchInterruption:
        """隔离宿主只读恢复，不安装根证明。"""
        with self._lifecycle:
            store = self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")
            snapshot = self._package_source
            with self._guard_package_index(store):
                result = package_root_source.reconcile_root_interruption(
                    store, permits, checkpoints, t1_digest=t1_digest, unverified=unverified,
                    unverified_end=unverified_end, missing_end=missing_end,
                )
            if self._package_source is not snapshot:
                raise PermissionError("对账期间增强根来源已变更")
            return result

    def _review_package_root_batch(
        self, permits: tuple[package_root_source.CollectionPermit, ...], *,
        checkpoints: tuple[package_root_source.AuditCounters, ...], t1_digest: str,
    ) -> package_root_source.RootBatchReview:
        """仅由隔离宿主提供完整白名单和独立累计读数，不枚举目录。"""
        with self._lifecycle:
            store = self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")
            snapshot = self._package_source
            package_root_source.require_root_batch_binding(permits, checkpoints, t1_digest)
            window = package_root_source.ProofWindow()
            with self._guard_package_index(store):
                with package_root_source.guard_root_batch(store, t1_digest, permits):
                    result = package_root_source.review_root_batch(
                        permits, checkpoints, partial(self._review_package_roots, batch_window=window),
                        t1_digest=t1_digest,
                    )
                # 目录项复核结束后，仍标记有效的证明必须覆盖整个对账过程。
                window.check()
            # 生命周期锁允许同线程重入，停止或重载会替换来源，即使配置相同。
            if self._package_source is not snapshot:
                raise PermissionError("对账期间增强根来源已变更")
            window.check()
            return result

    def _review_package_roots(
        self, permit: package_root_source.CollectionPermit, *,
        before: package_root_source.AuditCounters, after: package_root_source.AuditCounters,
        batch_window: package_root_source.ProofWindow | None = None,
    ) -> package_root_source.RootReview:
        """隔离宿主冻结后只读对账，禁止据此恢复或安装快照。"""
        with self._lifecycle:
            store = self._read_store()
            if store is None:
                raise PermissionError("增强根索引不可用")
            audit = package_root_source.reconcile_root_audit(store, permit, before=before, after=after)
            snapshot = self._package_source
            active = False
            if (audit.collected and snapshot.receipt_digest == audit.digest
                    and self.get_state() and self._cloud.enabled and self._cloud.native):
                try:
                    checked_at = self._check_package_snapshot(store, snapshot, permit.root_id)
                except PermissionError:
                    pass
                else:
                    active = self._package_source is snapshot and self.get_state()
                    if active and batch_window is not None:
                        # 实例仅有一个已安装快照，批次内收据唯一。
                        batch_window.start = checked_at
                        batch_window.end = permit.expires_at
            return package_root_source.RootReview(audit, active)

    def stop_service(self) -> None:
        self._core_jobs.stop(timeout=2.0)
        self._scrape_queue.stop(timeout=2.0)
        with self._lifecycle:
            self._status = "disabled"
            self._public_native = None
            self._sealed_report = self._sealed_copy = self._sealed_native = None
            self._package_source = package_root_source.PackageRootSource()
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
            ("package_routes", "封存模拟分类设置（JSON 对象，留空使用默认值）", "VTextarea"),
            ("package_tmdb_enabled", "允许手动查询 TMDB", "VSwitch"),
            ("package_tmdb_titles", "公开片名白名单（每行一项）", "VTextarea"),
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
               "package_routes": json.dumps(self._sealed_routes, ensure_ascii=False),
               "package_tmdb_enabled": self._public_settings[0], "package_tmdb_titles": self._public_settings[1],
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
        # 「PT115 云端索引」改为后台静默运行，不再在侧边栏前端菜单暴露
        return [{"nav_key": "packages", "title": "PT115 资源包",
                 "section": "organize", "permission": "admin", "icon": "mdi-package-variant-closed"}]

    def _require_enabled_api(self) -> None:
        if not self.get_state():
            raise HTTPException(403, "PT115 插件当前未启用，已拒绝写入操作")

    def _require_enabled_cloud_api(self) -> None:
        if not self.get_state():
            raise HTTPException(409, "PT115 插件当前未启用，已拒绝写入操作")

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
            ("/packages/sealed/report", self.sealed_report, "封存识别脱敏统计"),
            ("/packages/scope", self.package_options, "资源包已配置范围"),
            ("/packages/task", self.package_status, "单包扫描进度及成员"),
            ("/packages", self.read_package_roots, "PT115 已授权资源包根覆盖"),
            ("/packages/preview", self.read_package_preview, "PT115 资源包索引预览"),
            ("/packages/readonly-plan", self.read_readonly_plan, "PT115 145项只读索引整理计划"),
            ("/packages/checkpoints", self.read_plan_checkpoints, "PT115 模拟执行检查点与回滚预览"),
            ("/core/config", self.read_core_config, "PT115 V0.6 通用核心配置与 MP 优先级规则组"),
            ("/core/browse-local", self.browse_core_local, "PT115 V0.6 本地目录树浏览"),
            ("/core/import-p115-helper", self.import_p115_helper, "PT115 V0.6 一键导入 115网盘STRM助手 非敏感配置"),
            ("/core/library", self.read_core_library, "PT115 V0.6 115 资源库账本"),
            ("/core/jobs/latest", self.read_latest_core_job, "PT115 V0.6 查询最新后台扫描任务状态与结果"),
            ("/core/jobs/{job_id}", self.read_core_job, "PT115 V0.6 查询指定后台扫描任务进度与结果"),
            ("/core/screen/summary", self.read_core_screen_summary, "PT115 查询最近大包筛选汇总统计与分组计数"),
            ("/core/screen/items", self.read_core_screen_items, "PT115 分页查询大包筛选明细条目（支持视图与搜索过滤）"),
            ("/core/screen/reason-groups", self.read_core_screen_reason_groups, "PT115 按原因折叠汇总留在原大包条目分组"),
            ("/core/executions", self.read_core_executions, "PT115 V0.6 执行记录与回滚列表"),
            ("/pt/config", self.read_pt_config, "PT115 PT自动化配置"),
            ("/pt/sites/stats", self.read_pt_site_stats, "PT115 PT站点贡献与流量统计"),
            ("/pt/tasks", self.read_pt_tasks, "PT115 统一流水线任务状态机列表"),
            ("/pt/tasks/failed", self.read_pt_failed_tasks, "PT115 失败任务聚合列表"),
            ("/pt/cleanup/preview", self.preview_pt_cleanup, "PT115 13项安全门禁清理预检"),
            ("/pt/cleanup/orphans", self.scan_pt_orphan_residuals, "扫描整理目录存量孤立残留与空刮削目录"),
            ("/pt/cleanup/runs", self.read_pt_cleanup_runs, "PT115 清理演练与执行审计记录"),
            ("/pt/schedule/queue", self.read_pt_schedule_queue, "PT115 片单调度队列与背压水位"),
            ("/pt/schedule/discover", self.read_pt_schedule_discover, "PT115 探索选片（复用 MP 豆瓣/TMDB 发现并标注 115 在库状态）"),
            ("/pt/schedule/charts", self.read_pt_schedule_charts, "PT115 榜单导入状态与定时增量配置"),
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
            "dependencies": (
                [Depends(require_bearer), Depends(get_current_active_superuser_async)]
                if path in (
                    "/settings/validate", "/settings/test-log", "/settings/test-downloader",
                    "/core/config", "/core/config/auto-probe", "/pt/config",
                    "/core/jobs/{job_id}/cancel", "/core/screen/probe-batch/stop", "/sources/replay/cancel",
                )
                else (
                    [
                        Depends(require_bearer),
                        Depends(get_current_active_superuser_async),
                        Depends(self._require_enabled_cloud_api),
                    ]
                    if path in ("/cloud/items/{object_id}/verify", "/cloud/verify", "/cloud/scans", "/sources/replay")
                    else [
                        Depends(require_bearer),
                        Depends(get_current_active_superuser_async),
                        Depends(self._require_enabled_api),
                    ]
                )
            ),
            "summary": summary,
        } for path, endpoint, summary in (
            ("/packages/sealed", self.package_sealed_case, "隔离封存识别与模拟"),
            ("/packages/readonly-plan/review", self.review_readonly_plan, "保存只读索引计划本地人工复核状态"),
            ("/packages/checkpoints/dry-run", self.run_plan_dry_run, "运行内存模拟Dry-Run与逆序回滚演练"),
            ("/core/config", self.write_core_config, "保存 V0.6 通用核心配置"),
            ("/core/config/auto-probe", self.save_core_auto_probe, "保存扫描后自动安全探测开关"),
            ("/core/jobs/{job_id}/cancel", self.cancel_core_job, "取消指定运行中的后台任务"),
            ("/core/library/scan", self.scan_core_library, "实时递归扫描 115 资源库并同步至账本"),
            ("/core/library/rescan-dir", self.rescan_core_library_dir, "定点重扫单个作品目录并补齐缺失 STRM 与刮削"),
            ("/core/library/repair-strm", self.repair_core_library_strm, "后台异步补齐缺失本地 STRM 并触发 MP 原生刮削"),
            ("/core/library/dv-audit", self.start_core_library_dv_audit, "后台只读检查已入库作品中的纯杜比视界 Profile 5 漏网清单"),
            ("/core/screen", self.run_core_screen, "实时递归扫描 115 大包目录并运行三态筛选"),
            ("/core/screen/recompute", self.recompute_core_screen, "免扫 115 基于缓存极速重算单个作品或全部大包规则与目标路径"),
            ("/core/screen/probe", self.probe_core_screen_item, "按需手动对单个未命中大包条目执行限速 115 直链与 ffprobe 媒体探测"),
            ("/core/screen/probe-batch", self.start_core_batch_probe, "启动后台串行安全批量媒体探测（3.5s/个限速+缓存+熔断）"),
            ("/core/screen/probe-batch/stop", self.stop_core_batch_probe, "立即停止后台批量媒体探测"),
            ("/core/execute", self.run_core_execute, "运行 V0.6 沙箱 Dry-Run 执行闭环"),
            ("/core/executions/{run_id}/rollback", self.rollback_core_execution, "逆序回滚 V0.6 执行批次"),
            ("/pt/config", self.write_pt_config, "保存 PT115 PT自动化配置"),
            ("/pt/sites/stats/reset", self.reset_pt_site_stats, "重置 PT 站点与流量统计起点"),
            ("/pt/tasks/sync", self.sync_pt_tasks, "同步 PT 流水线统一任务状态机"),
            ("/pt/tasks/{pipeline_id}/retry", self.retry_pt_task, "重试失败的 PT 流水线任务"),
            ("/pt/tasks/{pipeline_id}/retransfer", self.retransfer_pt_task, "对已下载但漏整理的视频文件触发 MP 原生补整理"),
            ("/pt/tasks/dismiss-abnormal", self.dismiss_abnormal_pt_tasks, "一键忽略全部已删种/缺失异常任务"),
            ("/pt/tasks/{pipeline_id}/dismiss", self.dismiss_pt_task, "手动清除/忽略已处理的异常任务记录"),
            ("/pt/tasks/{pipeline_id}/verify", self.verify_pt_task, "对单条 PT 流水线任务执行 SHA1/115/STRM/ffprobe 校验"),
            ("/pt/tasks/verify-pending", self.verify_pending_pt_tasks, "批量校验待核验的 PT 流水线任务并回写账本"),
            ("/pt/cleanup/run", self.run_pt_cleanup, "执行两阶段安全清理（默认 Dry-Run，真删需显式开启开关）"),
            ("/pt/cleanup/orphans/clean", self.clean_pt_orphan_residuals, "受控清理已核验整理目录存量残留与空刮削目录"),
            ("/pt/schedule/import", self.import_pt_schedule_items, "导入豆瓣片单或批量 TMDB 并自动去重"),
            ("/pt/schedule/tick", self.run_pt_schedule_tick, "触发一轮背压感知分批自动订阅调度"),
            ("/pt/schedule/toggle", self.toggle_pt_scheduler, "开启/暂停/恢复自动片单调度"),
            ("/pt/schedule/queue/{item_id}/remove", self.remove_pt_schedule_item, "从片单调度队列移除指定条目"),
            ("/packages/recognize", self.package_recognize, "资源包识别、候选选择、纠错与全局查重"),
            ("/packages/task", self.package_action, "管理员只读核验和单包扫描"),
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
            package_recognition.public_settings(config)
            package_sealed.configured_routes(config)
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
            except sqlite3.Error:
                raise HTTPException(503, "PT115 云端索引暂不可读") from None
        return unavailable

    def _package_host(self) -> package_host.PackageHost:
        worker = getattr(self._collector, "cloud", None)
        host = getattr(worker, "packages", None)
        if not host or not self.get_state() or worker.stopping.is_set():
            raise HTTPException(409, "请先配置并启用宿主增强索引和资源包根")
        return host

    def package_options(self) -> dict:
        host = self._package_host()
        with host.store.read() as db:
            rows = package_host.configured(db)
        return dict(items=rows, approval=package_host.scope_stamp(rows))

    def package_status(self, root_id: int, task: int = 0, page: Page = 1) -> dict:
        host = self._package_host()
        if root_id != host.root_id:
            raise HTTPException(403, "请先核验范围")
        try:
            host.session.check()
            host.session.check_expiry()
            return host.status(task, page)
        except Exception:
            raise HTTPException(409, "范围或任务不可用，请重新核验") from None

    def sealed_report(self) -> dict:
        with self._sealed_lock:
            try:
                return package_sealed.read_report(self)
            except Exception:
                # 尚在分批识别时没有报告，查询不能清掉旧协议的在途游标。
                if self._sealed_report is not None:
                    self._sealed_copy = self._sealed_report = self._sealed_native = None
                return {"available": False}

    def package_sealed_case(self, body: dict[str, Any]) -> dict:
        try:
            with self._sealed_lock:
                return package_sealed.run(self, body)
        except Exception:
            raise HTTPException(403, "隔离封存不可用") from None

    def read_readonly_plan(
        self,
        action: Search = "",
        file_role: Search = "",
        review_status: Search = "",
        manual_review_only: bool = False,
        page: Page = 1,
        page_size: PageSize = 50,
    ) -> dict[str, Any]:
        if action and action not in package_readonly_plan.VALID_ACTIONS:
            raise HTTPException(422, "无效的版本动作筛选")
        if file_role and file_role not in package_readonly_plan.VALID_FILE_ROLES:
            raise HTTPException(422, "无效的文件角色筛选")
        if review_status and review_status not in package_readonly_plan.REVIEW_STATUSES:
            raise HTTPException(422, "无效的人工复核状态筛选")
        return self._query_cloud(
            lambda db: package_readonly_plan.query_readonly_plan(
                db,
                action=action,
                file_role=file_role,
                review_status=review_status,
                manual_review_only=manual_review_only,
                page=page,
                page_size=page_size,
            ),
            package_readonly_plan.empty_readonly_plan(page=page, page_size=page_size),
        )

    def review_readonly_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or set(body) - {"object_id", "status", "note"}:
            raise HTTPException(422, "复核请求仅允许 object_id、status 和可选 note")
        store = self._read_store()
        if not store:
            raise HTTPException(409, "插件数据库未就绪，请先启用插件")
        try:
            return package_readonly_plan.save_readonly_review(
                store,
                body.get("object_id", ""),
                str(body.get("status", "")),
                str(body.get("note", "")),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except sqlite3.Error:
            raise HTTPException(503, "PT115 复核状态暂不可写") from None

    def read_plan_checkpoints(self, limit: PageSize = 50) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {"dry_run": True, "writes": 0, "items": []}
        try:
            items = package_preflight.list_plan_checkpoints(store, limit=limit)
            return {"dry_run": True, "writes": 0, "items": items}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except sqlite3.Error:
            raise HTTPException(503, "PT115 检查点暂不可读") from None

    def run_plan_dry_run(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or set(body) - {"plan_id", "item_ids", "mode", "fail_ids", "unknown_ids"}:
            raise HTTPException(422, "Dry-Run 请求参数无效")
        store = self._read_store()
        if not store:
            raise HTTPException(409, "插件数据库未就绪，请先启用插件")
        try:
            return package_preflight.run_dry_run_simulation(
                store,
                str(body.get("plan_id", "")),
                body.get("item_ids", []),
                mode=str(body.get("mode", "run")),
                fail_ids=body.get("fail_ids", ()),
                unknown_ids=body.get("unknown_ids", ()),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except sqlite3.Error:
            raise HTTPException(503, "PT115 检查点暂不可写") from None

    def read_core_config(self) -> dict[str, Any]:
        store = self._read_store()
        config = core_config.load_core_config(store) if store else core_config.CoreLoopConfig()
        try:
            storages = configured_storages()
        except Exception:
            storages = []
        cfg_dict = config.to_dict()
        detected_origin = core_config.detect_mp_origin()
        if not cfg_dict.get("u115_storage") and storages:
            cfg_dict["u115_storage"] = str(storages[0].get("id") or "")
        if not cfg_dict.get("u115_staging_root"):
            cfg_dict["u115_staging_root"] = core_config.DEFAULT_STAGING_ROOT
        if not cfg_dict.get("strm_helper_origin") and detected_origin:
            cfg_dict["strm_helper_origin"] = detected_origin
        helper_probe = core_config.read_p115_helper_config()
        return {
            "config": cfg_dict,
            "rule_groups": core_mp_adapter.list_mp_rule_groups(),
            "storages": storages,
            "defaults": {
                "u115_staging_root": core_config.DEFAULT_STAGING_ROOT,
                "strm_helper_origin": detected_origin,
            },
            "p115_helper_detected": bool(helper_probe.get("found")),
            "real_115_writes": 0,
        }

    @contextmanager
    def _writable_store(self, *, allow_when_disabled: bool = False) -> Iterator[Store]:
        if self._initialized and not allow_when_disabled and not self.get_state():
            raise HTTPException(403, "PT115 插件当前未启用，已拒绝写入操作")
        with self._lifecycle:
            if self._collector is not None:
                store = self._collector.store
                managed = False
            elif self._active_write_store is not None:
                self._write_store_depth += 1
                store = self._active_write_store
                managed = True
            else:
                data_dir = Path(self.get_data_path())
                data_dir.mkdir(parents=True, exist_ok=True)
                store = Store(data_dir / "pt115.sqlite3")
                store.start()
                self._active_write_store = store
                self._write_store_depth = 1
                managed = True
        try:
            yield store
        finally:
            if managed:
                with self._lifecycle:
                    self._write_store_depth -= 1
                    if self._write_store_depth == 0:
                        self._active_write_store = None
                        store.stop()

    def browse_core_local(self, path: Annotated[str, Query(max_length=1024)] = "/") -> dict[str, Any]:
        try:
            return core_config.browse_local_directories(path)
        except ValueError as exc:
            raise HTTPException(422, f"本地目录路径无效：{exc}") from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    def import_p115_helper(self) -> dict[str, Any]:
        result = core_config.read_p115_helper_config()
        result["real_115_writes"] = 0
        return result

    def write_core_config(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            validated = core_config.CoreLoopConfig.load(body)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            with self._writable_store(allow_when_disabled=True) as store:
                saved = core_config.save_core_config(store, validated.to_dict())
            return {"config": saved.to_dict(), "real_115_writes": 0}
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 核心配置暂不可写：{exc}") from exc

    def read_core_library(
        self,
        media_type: Search = "",
        top_category: Search = "",
        category: Search = "",
        query: Search = "",
        strm_filter: Search = "",
        page: Page = 1,
        page_size: PageSize = 50,
        grouped: bool = False,
    ) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {
                "total": 0, "total_works": 0, "total_movies": 0, "total_tv_works": 0, "total_episodes": 0,
                "total_missing_strm": 0,
                "page": page, "page_size": page_size, "total_pages": 0, "grouped": grouped,
                "top_categories": [], "categories_by_top": {},
                "categories_by_type": {"movie": [], "tv": []},
                "items": [], "real_115_writes": 0,
            }
        try:
            cfg = core_config.load_core_config(store)
            data = core_ledger.list_library_ledger(
                store, media_type=media_type, top_category=top_category, category=category,
                query=query, strm_filter=strm_filter, page=page, page_size=page_size, grouped=grouped,
                library_roots=cfg.u115_library_roots,
            )
            data["real_115_writes"] = 0
            return data
        except sqlite3.Error:
            raise HTTPException(503, "PT115 资源库账本暂不可读") from None

    def start_core_library_dv_audit(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """启动后台只读检查：从台账取已入库视频，复用缓存+限速直链读头检出纯 DV Profile 5 清单，绝不自动删除或替换。"""
        req_body = body if isinstance(body, dict) else {}
        limit = max(0, int(req_body.get("limit") or 0))
        async_mode = req_body.get("async_mode", True) is not False
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)

            def _runner(report, cancel):
                report("auditing", {"message": "正在后台只读检查已入库纯杜比视界 P5 漏网作品…"})
                with self._writable_store() as store:
                    res = core_probe.audit_library_pure_dv(
                        store,
                        cfg,
                        limit=limit,
                        on_progress=lambda p: report("auditing", p),
                        cancel_event=cancel,
                        max_circuit_recoveries=core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES,
                    )
                rec_note = f"（期间自动冷却恢复 {res['circuit_recoveries']} 次）" if res.get("circuit_recoveries") else ""
                final_progress = {
                    "processed_files": res["checked"],
                    "total_files": res["total"],
                    "cache_hits": res["cache_hits"],
                    "pure_dv_found": res["pure_dv_count"],
                    "errors": res["errors"],
                    "circuit_recoveries": res.get("circuit_recoveries", 0),
                    "current_path": "",
                    "message": (
                        f"纯杜比 P5 漏网检查触发 115 限流熔断并达到自动恢复上限已暂停（已查 {res['checked']}/{res['total']}，检出 {res['pure_dv_count']} 部）{rec_note}"
                        if res.get("circuit_broken")
                        else f"纯杜比 P5 漏网检查完成：共查 {res['checked']}/{res['total']} 部（缓存命中 {res['cache_hits']}），检出纯 DV P5 共 {res['pure_dv_count']} 部（仅报告不自动删除）{rec_note}"
                    ),
                }
                return res, final_progress

            if not async_mode:
                res, _ = _runner(lambda *_a: None, None)
                return res
            return self._core_jobs.submit("library_dv_audit", _runner)
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"启动纯杜比 P5 漏网检查失败：{exc}") from exc

    def repair_core_library_strm(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
            if not str(cfg.local_strm_root or "").strip():
                raise HTTPException(422, "请先在「通用配置」中配置本地 STRM 根目录并保存")
            if not str(cfg.strm_helper_origin or "").strip():
                raise HTTPException(422, "请先在「通用配置」中配置 115网盘STRM助手 地址并保存")
            req_body = body if isinstance(body, dict) else {}
            raw_keys = req_body.get("work_keys")
            work_keys = [str(k).strip() for k in raw_keys if str(k).strip()] if isinstance(raw_keys, list) else None
            async_mode = req_body.get("async_mode", True) is not False

            def _runner(report, cancel):
                report("repairing", {"message": "正在统计并补齐缺失本地 STRM 及触发 MP 原生刮削…"})
                adapter = core_mp_adapter.MPNativeAdapter()
                with self._writable_store() as store:
                    res = core_ledger.repair_missing_strm_and_scrape(
                        store,
                        cfg,
                        adapter,
                        work_keys=work_keys,
                        build_strm_url=core_executor.build_p115_strm_url,
                        write_strm=core_executor.write_local_strm,
                        on_progress=lambda p: report("repairing", p),
                        cancel_event=cancel,
                    )
                final_progress = {
                    "processed_files": res["total_targets"],
                    "total_files": res["total_targets"],
                    "repaired": res["repaired"],
                    "scraped": res["scraped"],
                    "failed": res["failed"],
                    "current_path": "",
                    "message": (
                        "当前没有缺失 STRM 的在库作品。"
                        if res["total_targets"] == 0
                        else f"补齐完成：共 {res['total_targets']} 项，成功生成 STRM {res['repaired']} 项、刮削成功 {res['scraped']} 项、失败 {res['failed']} 项。"
                    ),
                }
                return res, final_progress

            if not async_mode:
                res, _ = _runner(lambda *_a, **_kw: None, ThreadEvent())
                return res
            return self._core_jobs.submit("library_strm_repair", _runner)
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"补齐缺失 STRM 失败：{exc}") from exc

    def _enrich_screen_job(self, store: Store, job: dict[str, Any] | None) -> dict[str, Any] | None:
        if job and job.get("kind") == "package_screen" and isinstance(job.get("result"), dict):
            return {**job, "result": core_executor.enrich_screening_with_executions(store, job["result"])}
        return job

    def _sync_latest_screen_job(self, store: Store) -> None:
        latest_screen = core_jobs.get_latest_done_job(store, kind="package_screen")
        if latest_screen and isinstance(latest_screen.get("result"), dict):
            updated = core_executor.enrich_screening_with_executions(store, latest_screen["result"])
            if updated is not None:
                core_jobs.update_job_result(store, latest_screen["job_id"], updated)

    def read_latest_core_job(self, kind: Search = "", include_items: bool = False) -> dict[str, Any]:
        clean_kind = kind.strip()
        if clean_kind and clean_kind not in core_jobs.VALID_JOB_KINDS:
            raise HTTPException(422, "无效的任务类型筛选")
        store = self._read_store()
        if not store:
            return {"job": None, "latest_done_job": None, "real_115_writes": 0}
        try:
            # 对 package_screen 默认不返回全量 items 大数组（仅返回状态/进度/汇总与分组计数），由 /core/screen/items 分页拉取
            job = core_jobs.get_latest_job(store, kind=clean_kind, include_items=bool(include_items))
            latest_done = core_jobs.get_latest_done_job(store, kind=clean_kind, include_items=bool(include_items))
            if include_items:
                job = self._enrich_screen_job(store, job)
                latest_done = self._enrich_screen_job(store, latest_done)
            return {"job": job, "latest_done_job": latest_done, "real_115_writes": 0}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except sqlite3.Error:
            raise HTTPException(503, "PT115 后台任务状态暂不可读") from None

    def cancel_core_job(self, job_id: str) -> dict[str, Any]:
        return self._core_jobs.cancel_job(job_id)

    def read_core_job(self, job_id: str, include_items: bool = False) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            raise HTTPException(404, "未找到对应的后台扫描任务")
        try:
            job = core_jobs.get_job(store, job_id, include_items=bool(include_items))
            if job is not None and include_items:
                job = self._enrich_screen_job(store, job)
        except sqlite3.Error:
            raise HTTPException(503, "PT115 后台任务状态暂不可读") from None
        if job is None:
            raise HTTPException(404, "未找到对应的后台扫描任务")
        return job

    def read_core_screen_summary(self, job_id: Search = "") -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {"job_id": "", "summary": {}, "keep_filter_counts": {}, "probe_counts": {}, "scan": {}, "total_items": 0, "real_115_writes": 0}
        try:
            jid = job_id.strip()
            job = (
                core_jobs.get_job(store, jid, include_items=False)
                if jid
                else core_jobs.get_latest_done_job(store, kind="package_screen", include_items=False)
            )
            if not job or not isinstance(job.get("result"), dict):
                return {"job_id": "", "summary": {}, "keep_filter_counts": {}, "probe_counts": {}, "scan": {}, "total_items": 0, "real_115_writes": 0}
            res = job["result"]
            return {
                "job_id": str(job["job_id"]),
                "status": str(job.get("status") or ""),
                "finished_at": job.get("finished_at"),
                "summary": res.get("summary") or {},
                "keep_filter_counts": res.get("keep_filter_counts") or {},
                "probe_counts": res.get("probe_counts") or {},
                "scan": res.get("scan") or {},
                "rule_group": res.get("rule_group") or "",
                "total_items": int(res.get("total_items") or 0),
                "items_materialized": bool(res.get("items_materialized")),
                "real_115_writes": 0,
            }
        except sqlite3.Error:
            raise HTTPException(503, "PT115 筛选汇总暂不可读") from None

    def read_core_screen_items(
        self,
        view: Search = "",
        search: Search = "",
        reason_group: Search = "",
        page: Page = 1,
        page_size: int = 50,
        job_id: Search = "",
        group_by_work: int = 0,
    ) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {"job_id": "", "items": [], "total": 0, "total_groups": 0, "page_groups": 0, "selectable_total": 0, "page": 1, "page_size": 50, "total_pages": 1, "group_by_work": bool(group_by_work), "real_115_writes": 0}
        try:
            return core_jobs.query_screen_items_page(
                store,
                job_id.strip(),
                view=view.strip(),
                search=search.strip(),
                reason_group=reason_group.strip(),
                page=page,
                page_size=page_size,
                group_by_work=bool(group_by_work),
            )
        except sqlite3.Error:
            raise HTTPException(503, "PT115 筛选明细暂不可读") from None

    def read_core_screen_reason_groups(
        self,
        view: Search = "",
        search: Search = "",
        job_id: Search = "",
    ) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {
                "job_id": "", "groups": [], "total_groups": 0, "total_items": 0, "total_works": 0,
                "summary": {}, "keep_filter_counts": {}, "probe_counts": {}, "scan": {}, "real_115_writes": 0,
            }
        try:
            return core_jobs.query_screen_reason_groups(
                store,
                job_id.strip(),
                view=view.strip(),
                search=search.strip(),
            )
        except sqlite3.Error:
            raise HTTPException(503, "PT115 折叠原因分组暂不可读") from None

    def scan_core_library(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
            if not cfg.u115_storage:
                raise HTTPException(422, "请先在「通用配置」中选择 115 存储实例并保存")
            if not cfg.u115_library_roots:
                raise HTTPException(422, "请先在「通用配置」中配置 115 资源库根目录并保存")
            req_body = body if isinstance(body, dict) else {}
            full_rescan = bool(req_body.get("full_rescan")) or (req_body.get("incremental") is False)
            incremental = not full_rescan
            mode_label = "增量同步" if incremental else "全量重扫"

            def _runner(report, cancel):
                report("scanning", {"message": f"正在递归扫描 115 资源库目录（{mode_label}）…"})
                with self._writable_store() as ckpt_store:
                    lib_files, scan_stats = core_ledger.scan_115_roots_live(
                        cfg.u115_storage,
                        cfg.u115_library_roots,
                        on_progress=lambda p: report("scanning", p),
                        cancel_event=cancel,
                        checkpoint_store=ckpt_store,
                        checkpoint_key="library_scan",
                        resume=not full_rescan,
                    )
                if cancel.is_set():
                    return {"indexed": 0, "unrecognized": 0, "scan": scan_stats, "real_115_writes": 0}, {
                        "scanned_dirs": scan_stats["scanned_dirs"],
                        "scanned_files": scan_stats["scanned_files"],
                        "video_files": scan_stats["video_files"],
                        "message": "扫描已取消",
                    }
                report("recognizing", {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "total_files": len(lib_files),
                    "message": f"目录扫描完成（{scan_stats['scanned_dirs']} 目录 / {len(lib_files)} 视频），正在执行{mode_label}入账本…",
                })
                adapter = core_mp_adapter.MPNativeAdapter()
                read_store = self._read_store()
                existing_by_work = core_ledger._load_ledger_maps(read_store)[0] if read_store else {}
                sync_stats: dict[str, Any] = {}
                best_by_work, unrecognized = core_ledger.collect_library_ledger_entries(
                    lib_files,
                    cfg,
                    adapter,
                    on_progress=lambda p: report("recognizing", p),
                    cancel_event=cancel,
                    existing_ledger=existing_by_work,
                    incremental=incremental,
                    stats_out=sync_stats,
                )
                can_prune = (
                    not cancel.is_set()
                    and unrecognized == 0
                    and bool(scan_stats.get("complete", True))
                    and not scan_stats.get("failed_dirs")
                    and not scan_stats.get("missing_roots")
                    and not scan_stats.get("truncated")
                )
                with self._writable_store() as store:
                    sync_res = core_ledger.persist_library_ledger_entries(
                        store,
                        best_by_work,
                        unrecognized=unrecognized,
                        rule_group=cfg.priority_rule_group,
                        prune_missing=can_prune,
                    )
                sync_res.update(sync_stats)
                skipped = int(sync_stats.get("skipped_unchanged") or 0)
                newly = int(sync_stats.get("newly_recognized") or 0)
                pruned = int(sync_res.get("pruned") or 0)
                final_progress = {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "processed_files": len(lib_files),
                    "total_files": len(lib_files),
                    "recognized": sync_res["indexed"],
                    "unrecognized": sync_res["unrecognized"],
                    "skipped_unchanged": skipped,
                    "newly_recognized": newly,
                    "pruned": pruned,
                    "current_path": "",
                    "message": scan_stats["reason"] if scan_stats["video_files"] == 0 else (
                        f"{mode_label}完成：已扫 {scan_stats['scanned_dirs']} 目录、{scan_stats['video_files']} 视频，"
                        f"入账本 {sync_res['indexed']} 条（新增识别 {newly} / 跳过未变 {skipped} / 清理已删 {pruned}）"
                    ),
                }
                return {**sync_res, "scan": scan_stats}, final_progress

            return self._core_jobs.submit("library_scan", _runner)
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 资源库账本任务启动失败：{exc}") from exc

    def rescan_core_library_dir(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """定点重扫单个作品/季目录（复用 scan_115_roots_live + collect/persist + repair），不污染全库断点、绝不删其他作品账本。"""
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
            if not cfg.u115_storage:
                raise HTTPException(422, "请先在「通用配置」中选择 115 存储实例并保存")
            if not cfg.u115_library_roots:
                raise HTTPException(422, "请先在「通用配置」中配置 115 资源库根目录并保存")
            req_body = body if isinstance(body, dict) else {}
            raw_target_dir = str(req_body.get("target_dir") or "").strip()
            raw_cloud_path = str(req_body.get("cloud_path") or "").strip()
            try:
                if raw_target_dir:
                    validated_dir = core_ledger.validate_targeted_library_dir(raw_target_dir, cfg.u115_library_roots)
                elif raw_cloud_path:
                    validated_dir = core_ledger.derive_work_dir_from_cloud_path(raw_cloud_path, cfg.u115_library_roots)
                else:
                    raise ValueError("请指定要定点重扫的 115 作品目录路径（target_dir）")
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

            repair_strm = req_body.get("repair_strm", True) is not False
            async_mode = req_body.get("async_mode", True) is not False

            def _runner(report, cancel):
                report("scanning", {"message": f"正在定点重扫目录：{validated_dir} …"})
                lib_files, scan_stats = core_ledger.scan_115_roots_live(
                    cfg.u115_storage,
                    [validated_dir],
                    on_progress=lambda p: report("scanning", p),
                    cancel_event=cancel,
                    checkpoint_store=None,
                    resume=False,
                )
                if cancel is not None and cancel.is_set():
                    return {
                        "targeted": True,
                        "target_dir": validated_dir,
                        "indexed": 0,
                        "unrecognized": 0,
                        "scan": scan_stats,
                        "repair": {"total_targets": 0, "repaired": 0, "scraped": 0, "failed": 0},
                        "real_115_writes": 0,
                    }, {
                        "scanned_dirs": scan_stats["scanned_dirs"],
                        "scanned_files": scan_stats["scanned_files"],
                        "video_files": scan_stats["video_files"],
                        "message": f"定点重扫已取消：{validated_dir}",
                    }

                report("recognizing", {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "total_files": len(lib_files),
                    "message": f"定点扫描完成（{scan_stats['scanned_dirs']} 目录 / {len(lib_files)} 视频），正在识别入账本…",
                })
                adapter = core_mp_adapter.MPNativeAdapter()
                read_store = self._read_store()
                existing_by_work = core_ledger._load_ledger_maps(read_store)[0] if read_store else {}
                sync_stats: dict[str, Any] = {}
                best_by_work, unrecognized = core_ledger.collect_library_ledger_entries(
                    lib_files,
                    cfg,
                    adapter,
                    on_progress=lambda p: report("recognizing", p),
                    cancel_event=cancel,
                    existing_ledger=existing_by_work,
                    incremental=False,
                    stats_out=sync_stats,
                )
                with self._writable_store() as wstore:
                    sync_res = core_ledger.persist_library_ledger_entries(
                        wstore,
                        best_by_work,
                        unrecognized=unrecognized,
                        rule_group=cfg.priority_rule_group,
                        prune_missing=False,
                    )
                sync_res.update(sync_stats)
                discovered_keys = list(best_by_work.keys())

                repair_res: dict[str, Any] = {
                    "total_targets": 0,
                    "repaired": 0,
                    "scraped": 0,
                    "failed": 0,
                    "items": [],
                    "real_115_writes": 0,
                }
                if (
                    repair_strm
                    and discovered_keys
                    and str(cfg.local_strm_root or "").strip()
                    and str(cfg.strm_helper_origin or "").strip()
                    and not (cancel is not None and cancel.is_set())
                ):
                    report("repairing", {
                        "scanned_dirs": scan_stats["scanned_dirs"],
                        "scanned_files": scan_stats["scanned_files"],
                        "video_files": scan_stats["video_files"],
                        "recognized": sync_res["indexed"],
                        "message": f"账本已同步 {sync_res['indexed']} 条，正在补齐缺失 STRM 并触发刮削…",
                    })
                    with self._writable_store() as wstore:
                        repair_res = core_ledger.repair_missing_strm_and_scrape(
                            wstore,
                            cfg,
                            adapter,
                            work_keys=discovered_keys,
                            build_strm_url=core_executor.build_p115_strm_url,
                            write_strm=core_executor.write_local_strm,
                            ensure_tv_show_metadata=True,
                            on_progress=lambda p: report("repairing", p),
                            cancel_event=cancel,
                        )

                final_res = {
                    **sync_res,
                    "targeted": True,
                    "target_dir": validated_dir,
                    "work_keys": discovered_keys,
                    "scan": scan_stats,
                    "repair": {
                        "total_targets": int(repair_res.get("total_targets") or 0),
                        "repaired": int(repair_res.get("repaired") or 0),
                        "scraped": int(repair_res.get("scraped") or 0),
                        "failed": int(repair_res.get("failed") or 0),
                    },
                    "real_115_writes": 0,
                }
                rep_summary = final_res["repair"]
                final_progress = {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "processed_files": len(lib_files),
                    "total_files": len(lib_files),
                    "recognized": sync_res["indexed"],
                    "unrecognized": sync_res["unrecognized"],
                    "repaired": rep_summary["repaired"],
                    "scraped": rep_summary["scraped"],
                    "current_path": "",
                    "message": (
                        f"定点重扫完成（{validated_dir}）：已扫 {scan_stats['scanned_dirs']} 目录、"
                        f"{scan_stats['video_files']} 视频，入账本 {sync_res['indexed']} 条，"
                        f"补齐 STRM {rep_summary['repaired']} 项、刮削 {rep_summary['scraped']} 项"
                    ),
                }
                return final_res, final_progress

            if not async_mode:
                res, _ = _runner(lambda *_a: None, None)
                return res
            return self._core_jobs.submit("library_scan", _runner)
        except HTTPException:
            raise
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"启动定点重扫失败：{exc}") from exc

    def run_core_screen(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
            if not cfg.u115_storage:
                raise HTTPException(422, "请先在「通用配置」中选择 115 存储实例并保存")
            if not cfg.u115_package_roots:
                raise HTTPException(422, "请先在「通用配置」中配置待扫描 115 资源大包目录并保存")
            req_body = body if isinstance(body, dict) else {}
            fresh_scan = bool(req_body.get("fresh_scan") or req_body.get("full_rescan")) or (req_body.get("resume") is False)

            def _runner(report, cancel):
                report("scanning", {"message": "正在递归扫描 115 大包目录…"})
                with self._writable_store() as ckpt_store:
                    pkg_files, scan_stats = core_ledger.scan_115_roots_live(
                        cfg.u115_storage,
                        cfg.u115_package_roots,
                        on_progress=lambda p: report("scanning", p),
                        cancel_event=cancel,
                        checkpoint_store=ckpt_store,
                        checkpoint_key="package_screen",
                        resume=not fresh_scan,
                    )
                if cancel.is_set():
                    return {
                        "schema": "core-screening:v1",
                        "rule_group": cfg.priority_rule_group,
                        "real_115_writes": 0,
                        "summary": {"total": 0, "add": 0, "upgrade": 0, "keep_in_package": 0},
                        "items": [],
                        "scan": scan_stats,
                    }, {
                        "scanned_dirs": scan_stats["scanned_dirs"],
                        "scanned_files": scan_stats["scanned_files"],
                        "video_files": scan_stats["video_files"],
                        "message": "扫描已取消",
                    }
                report("screening", {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "total_files": len(pkg_files),
                    "message": f"目录扫描完成（{scan_stats['scanned_dirs']} 目录 / {len(pkg_files)} 视频），正在识别并匹配优先级规则组…",
                })
                adapter = core_mp_adapter.MPNativeAdapter()
                read_store = self._read_store()
                screened = core_ledger.screen_package_files(
                    read_store,
                    pkg_files,
                    cfg,
                    adapter,
                    on_progress=lambda p: report("screening", p),
                    cancel_event=cancel,
                )
                screened["scan"] = scan_stats
                recognized_count = sum(1 for row in screened["items"] if row.get("work_key"))
                unrecognized_count = len(screened["items"]) - recognized_count
                final_progress = {
                    "scanned_dirs": scan_stats["scanned_dirs"],
                    "scanned_files": scan_stats["scanned_files"],
                    "video_files": scan_stats["video_files"],
                    "processed_files": len(pkg_files),
                    "total_files": len(pkg_files),
                    "recognized": recognized_count,
                    "unrecognized": unrecognized_count,
                    "current_path": "",
                    "message": scan_stats["reason"] if scan_stats["video_files"] == 0 else (
                        f"筛选完成：已扫 {scan_stats['scanned_dirs']} 目录、发现 {scan_stats['video_files']} 视频，"
                        f"新增 {screened['summary']['add']}、洗版 {screened['summary']['upgrade']}、留在原大包 {screened['summary']['keep_in_package']}"
                    ),
                }
                return screened, final_progress

            return self._core_jobs.submit(
                "package_screen",
                _runner,
                on_done=lambda jid, res: self._maybe_trigger_auto_probe_after_screen(jid, res),
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 大包筛选任务启动失败：{exc}") from exc

    def save_core_auto_probe(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """独立保存「扫描后自动安全探测」开关至后端持久化配置，不覆写其他核心配置字段。"""
        req_body = body if isinstance(body, dict) else {}
        enabled = bool(req_body.get("enabled", req_body.get("auto_probe_after_screen", False)))
        try:
            with self._writable_store() as store:
                cur = core_config.load_core_config(store).to_dict()
                cur["auto_probe_after_screen"] = enabled
                saved = core_config.save_core_config(store, cur)
            return {"auto_probe_after_screen": saved.auto_probe_after_screen, "config": saved.to_dict(), "real_115_writes": 0}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"保存自动探测开关失败：{exc}") from exc

    def _maybe_trigger_auto_probe_after_screen(
        self,
        screen_job_id: str,
        screen_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """后端扫描完成回调：幂等自动触发后台探测（不依赖前端页面打开或轮询）。"""
        sjid = str(screen_job_id or "").strip()
        with self._auto_probe_lock:
            if sjid and sjid in self._auto_probed_screen_job_ids:
                return {"triggered": False, "reason": "already_triggered", "screen_job_id": sjid}
            if self._core_jobs.is_running("batch_probe"):
                return {"triggered": False, "reason": "already_running", "screen_job_id": sjid}

            store = self._read_store()
            if not store:
                return {"triggered": False, "reason": "store_unavailable", "screen_job_id": sjid}
            cfg = core_config.load_core_config(store)
            if not cfg.u115_storage:
                return {"triggered": False, "reason": "no_storage", "screen_job_id": sjid}

            items = list((screen_result or {}).get("items") or [])
            if not items:
                latest_scr = core_jobs.get_latest_done_job(store, kind="package_screen")
                items = list(((latest_scr or {}).get("result") or {}).get("items") or [])
            pending_actionable = sum(
                1 for r in items
                if not r.get("executed")
                and r.get("decision") in ("ADD", "UPGRADE")
                and r.get("probe_verified") is not True
            )
            unprobed_missing = sum(
                1 for r in items
                if not r.get("executed")
                and r.get("decision") == "KEEP_IN_PACKAGE"
                and r.get("work_key")
                and core_ledger.normalize_keep_reason_code(r) == "missing_unmatched"
                and not r.get("probed")
                and not r.get("probe_info")
            )
            if cfg.auto_probe_after_screen and (pending_actionable > 0 or unprobed_missing > 0):
                scope = "auto_all"
            elif pending_actionable > 0:
                scope = "actionable"
            else:
                return {"triggered": False, "reason": "nothing_to_probe", "screen_job_id": sjid}

            if sjid:
                self._auto_probed_screen_job_ids.add(sjid)
        try:
            job = self.start_core_batch_probe({"scope": scope})
            return {"triggered": True, "scope": scope, "job": job, "screen_job_id": sjid}
        except Exception as exc:
            with self._auto_probe_lock:
                self._auto_probed_screen_job_ids.discard(sjid)
            return {"triggered": False, "reason": f"submit_failed:{exc}", "screen_job_id": sjid}

    def _maybe_catchup_auto_probe_on_boot(self, store: Store) -> dict[str, Any]:
        """插件启动时存量补触发：若开启了自动探测、最近扫描已完成且尚未跑完对应探测，则自动补触发。"""
        cfg = core_config.load_core_config(store)
        if not cfg.auto_probe_after_screen or not cfg.u115_storage:
            return {"triggered": False, "reason": "disabled_or_unconfigured"}
        if self._core_jobs.is_running("batch_probe"):
            return {"triggered": False, "reason": "already_running"}
        latest_screen = core_jobs.get_latest_done_job(store, kind="package_screen")
        if not latest_screen or not isinstance(latest_screen.get("result"), dict):
            return {"triggered": False, "reason": "no_done_screen"}
        screen_done_ts = int(latest_screen.get("finished_at") or latest_screen.get("updated_at") or 0)
        latest_probe = core_jobs.get_latest_job(store, kind="batch_probe")
        if latest_probe is not None:
            probe_ts = int(latest_probe.get("created_at") or 0)
            probe_status = str(latest_probe.get("status") or "")
            if probe_status == "running":
                return {"triggered": False, "reason": "already_running"}
            # 若已有对应本次扫描的已完成或人工手动取消探测，不再强行重开（手动取消由前端一键补探入口承接）
            if probe_ts >= screen_done_ts and probe_status in ("done", "cancelled"):
                return {"triggered": False, "reason": f"probe_{probe_status}_after_screen"}
        return self._maybe_trigger_auto_probe_after_screen(
            str(latest_screen.get("job_id") or ""),
            latest_screen.get("result"),
        )

    def probe_core_screen_item(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("item"), dict):
            raise HTTPException(422, "探测请求须包含单个 item 对象")
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
                if not cfg.u115_storage:
                    raise HTTPException(422, "请先在「通用配置」中选择 115 存储实例并保存")
                adapter = core_mp_adapter.MPNativeAdapter()
                return core_probe.probe_single_package_item(store, body["item"], cfg, adapter)
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 媒体探测执行失败：{exc}") from exc

    def start_core_batch_probe(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req_body = body if isinstance(body, dict) else {}
        scope = str(req_body.get("scope") or "missing_unmatched").strip().lower()
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
            if not cfg.u115_storage:
                raise HTTPException(422, "请先在「通用配置」中选择 115 存储实例并保存")
            core_probe.check_ffprobe_available()

            if scope == "auto_all":
                def _auto_all_runner(report, cancel):
                    report("probing", {"scope": "auto_all", "message": "正在后台执行自动安全探测：阶段 1/2 校验待入库项，阶段 2/2 探测未命中规则池未探测项…"})
                    adapter = core_mp_adapter.MPNativeAdapter()
                    with self._writable_store() as store:
                        res_act = core_probe.run_actionable_verify_probe(
                            store,
                            cfg,
                            adapter,
                            on_progress=lambda p: report("probing", {**p, "scope": "auto_all", "stage": "actionable"}),
                            cancel_event=cancel,
                            max_circuit_recoveries=core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES,
                        )
                    stopped = bool(res_act.get("stopped")) or (cancel is not None and cancel.is_set())
                    circuit_broken = bool(res_act.get("circuit_broken"))
                    circuit_reason = str(res_act.get("circuit_reason") or "")
                    if not stopped and not circuit_broken:
                        with self._writable_store() as store:
                            res_miss = core_probe.run_safe_batch_probe(
                                store,
                                cfg,
                                adapter,
                                on_progress=lambda p: report("probing", {**p, "scope": "auto_all", "stage": "missing_unmatched"}),
                                cancel_event=cancel,
                                max_circuit_recoveries=core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES,
                            )
                        stopped = bool(res_miss.get("stopped")) or (cancel is not None and cancel.is_set())
                        circuit_broken = bool(res_miss.get("circuit_broken"))
                        circuit_reason = str(res_miss.get("circuit_reason") or "")
                    else:
                        res_miss = {
                            "total_candidates": 0, "probed": 0, "cache_hits": 0,
                            "promoted_add": 0, "promoted_upgrade": 0, "moved_excluded": 0,
                            "still_unmatched": 0, "failed": 0, "circuit_recoveries": 0,
                        }

                    total_probed = int(res_act.get("probed") or 0) + int(res_miss.get("probed") or 0)
                    total_candidates = int(res_act.get("total_candidates") or 0) + int(res_miss.get("total_candidates") or 0)
                    total_cache_hits = int(res_act.get("cache_hits") or 0) + int(res_miss.get("cache_hits") or 0)
                    total_recoveries = int(res_act.get("circuit_recoveries") or 0) + int(res_miss.get("circuit_recoveries") or 0)
                    rec_note = f"（期间自动冷却恢复 {total_recoveries} 次）" if total_recoveries else ""
                    if circuit_broken:
                        msg = (
                            f"自动安全探测触发 115 限流熔断且达恢复上限已暂停：待入库校验 {res_act['probed']}/{res_act['total_candidates']}、"
                            f"未命中池探测 {res_miss['probed']}/{res_miss['total_candidates']}（新升入库 {res_miss['promoted_add'] + res_miss['promoted_upgrade']}）{rec_note}，原因：{circuit_reason}"
                        )
                    elif stopped:
                        msg = (
                            f"自动安全探测已手动停止：待入库校验 {res_act['probed']}/{res_act['total_candidates']}、"
                            f"未命中池探测 {res_miss['probed']}/{res_miss['total_candidates']}（新升入库 {res_miss['promoted_add'] + res_miss['promoted_upgrade']}）{rec_note}"
                        )
                    else:
                        msg = (
                            f"自动安全探测完成：待入库校验 {res_act['probed']}/{res_act['total_candidates']}（通过 {res_act['verified']} / 降回 {res_act['demoted']}），"
                            f"未命中池探测 {res_miss['probed']}/{res_miss['total_candidates']}（新升新增 {res_miss['promoted_add']} / 洗版 {res_miss['promoted_upgrade']} / 规则排除 {res_miss['moved_excluded']}，缓存命中 {total_cache_hits}）{rec_note}"
                        )
                    combined = {
                        "scope": "auto_all",
                        "total_candidates": total_candidates,
                        "probed": total_probed,
                        "cache_hits": total_cache_hits,
                        "verified": int(res_act.get("verified") or 0),
                        "demoted": int(res_act.get("demoted") or 0),
                        "promoted_add": int(res_miss.get("promoted_add") or 0),
                        "promoted_upgrade": int(res_miss.get("promoted_upgrade") or 0),
                        "moved_excluded": int(res_act.get("demoted") or 0) + int(res_miss.get("moved_excluded") or 0),
                        "still_unmatched": int(res_miss.get("still_unmatched") or 0),
                        "failed": int(res_act.get("failed") or 0) + int(res_miss.get("failed") or 0),
                        "circuit_broken": circuit_broken,
                        "circuit_reason": circuit_reason,
                        "circuit_recoveries": total_recoveries,
                        "stopped": stopped,
                        "actionable": res_act,
                        "missing_unmatched": res_miss,
                        "real_115_writes": 0,
                    }
                    final_progress = {
                        "scope": "auto_all",
                        "processed_files": total_probed,
                        "total_files": total_candidates,
                        "recognized": combined["verified"] + combined["promoted_add"] + combined["promoted_upgrade"],
                        "unrecognized": combined["failed"],
                        "cache_hits": total_cache_hits,
                        "moved_excluded": combined["moved_excluded"],
                        "circuit_recoveries": total_recoveries,
                        "message": msg,
                    }
                    return combined, final_progress

                return self._core_jobs.submit("batch_probe", _auto_all_runner)

            if scope == "actionable":
                def _actionable_runner(report, cancel):
                    report("probing", {"scope": "actionable", "message": "正在后台校验待新增/待洗版项的真实流参数（缓存免请求+限速+熔断）…"})
                    adapter = core_mp_adapter.MPNativeAdapter()
                    with self._writable_store() as store:
                        res = core_probe.run_actionable_verify_probe(
                            store,
                            cfg,
                            adapter,
                            on_progress=lambda p: report("probing", p),
                            cancel_event=cancel,
                            max_circuit_recoveries=core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES,
                        )
                    rec_note = f"（期间自动冷却恢复 {res['circuit_recoveries']} 次）" if res.get("circuit_recoveries") else ""
                    if res["circuit_broken"]:
                        msg = (
                            f"待入库探测校验触发 115 限流熔断且已达自动恢复上限：已校验 {res['probed']}/{res['total_candidates']}"
                            f"（通过 {res['verified']} / 降回大包 {res['demoted']}）{rec_note}，原因：{res['circuit_reason']}"
                        )
                    elif res["stopped"]:
                        msg = (
                            f"待入库探测校验已停止：已校验 {res['probed']}/{res['total_candidates']}"
                            f"（通过 {res['verified']} / 降回大包 {res['demoted']}）{rec_note}"
                        )
                    else:
                        msg = (
                            f"待入库探测校验完成：共校验 {res['probed']}/{res['total_candidates']} 项"
                            f"（缓存命中 {res['cache_hits']} / 实测通过 {res['verified']} / 不符降回大包 {res['demoted']} / 失败 {res['failed']}）{rec_note}"
                        )
                    final_progress = {
                        "scope": "actionable",
                        "processed_files": res["probed"],
                        "total_files": res["total_candidates"],
                        "recognized": res["verified"],
                        "unrecognized": res["failed"],
                        "cache_hits": res["cache_hits"],
                        "moved_excluded": res["demoted"],
                        "circuit_recoveries": res.get("circuit_recoveries", 0),
                        "message": msg,
                    }
                    return res, final_progress

                return self._core_jobs.submit("batch_probe", _actionable_runner)

            def _runner(report, cancel):
                report("probing", {"message": "正在启动串行安全批量探测（3.5s/个限速，已缓存免请求，遇限流自动冷却续探）…"})
                adapter = core_mp_adapter.MPNativeAdapter()
                with self._writable_store() as store:
                    res = core_probe.run_safe_batch_probe(
                        store,
                        cfg,
                        adapter,
                        on_progress=lambda p: report("probing", p),
                        cancel_event=cancel,
                        max_circuit_recoveries=core_probe.DEFAULT_MAX_CIRCUIT_RECOVERIES,
                    )
                rec_note = f"（期间自动冷却恢复 {res['circuit_recoveries']} 次）" if res.get("circuit_recoveries") else ""
                if res["circuit_broken"]:
                    msg = (
                        f"检测到 115 限流或 403 且已达自动恢复上限，已暂停批量探测："
                        f"已探测 {res['probed']}/{res['total_candidates']}（新增入库 {res['promoted_add']} / 规则排除 {res['moved_excluded']}）{rec_note}，原因：{res['circuit_reason']}"
                    )
                elif res["stopped"]:
                    msg = (
                        f"批量探测已手动停止：已探测 {res['probed']}/{res['total_candidates']}"
                        f"（缓存命中 {res['cache_hits']} / 新增入库 {res['promoted_add']} / 规则排除 {res['moved_excluded']}）{rec_note}"
                    )
                else:
                    msg = (
                        f"批量安全探测完成：共处理 {res['probed']}/{res['total_candidates']} 项"
                        f"（缓存命中 {res['cache_hits']} / 新增入库 {res['promoted_add']} / 洗版 {res['promoted_upgrade']} / 规则排除 {res['moved_excluded']} / 仍未命中 {res['still_unmatched']}）{rec_note}"
                    )
                final_progress = {
                    "processed_files": res["probed"],
                    "total_files": res["total_candidates"],
                    "recognized": res["promoted_add"] + res["promoted_upgrade"],
                    "unrecognized": res["failed"],
                    "cache_hits": res["cache_hits"],
                    "moved_excluded": res["moved_excluded"],
                    "circuit_recoveries": res.get("circuit_recoveries", 0),
                    "message": msg,
                }
                return res, final_progress

            return self._core_jobs.submit("batch_probe", _runner)
        except HTTPException:
            raise
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 批量媒体探测启动失败：{exc}") from exc

    def stop_core_batch_probe(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._core_jobs.cancel_kind("batch_probe")

    def recompute_core_screen(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body if isinstance(body, dict) else {}
        recompute_all = bool(req.get("all"))
        raw_paths = req.get("source_paths")
        source_paths = [str(p).strip() for p in raw_paths if str(p).strip()] if isinstance(raw_paths, list) else []
        if not recompute_all and not source_paths:
            raise HTTPException(422, "请提供 source_paths 列表或指定 all=true")
        try:
            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)

            # 单作品/小批量（<= 20 条）同步秒级返回；全局或超大剧集走后台异步任务避免 60s 反代超时
            if not recompute_all and len(source_paths) <= 20:
                adapter = core_mp_adapter.MPNativeAdapter()
                with self._writable_store() as store:
                    res = core_probe.recompute_cached_screening(
                        store, cfg, adapter, source_paths=source_paths, recompute_all=False,
                    )
                return {"status": "done", **res}

            def _runner(report, cancel):
                mode_text = "全部大包缓存" if recompute_all else f"{len(source_paths)} 个文件"
                report("screening", {"message": f"免扫 115 正在重算{mode_text}（识别 / 规则组 / 目标路径）…"})
                adapter = core_mp_adapter.MPNativeAdapter()
                with self._writable_store() as store:
                    res = core_probe.recompute_cached_screening(
                        store,
                        cfg,
                        adapter,
                        source_paths=source_paths,
                        recompute_all=recompute_all,
                        on_progress=lambda p: report("screening", p),
                        cancel_event=cancel,
                    )
                enriched = res["result"]
                s = enriched.get("summary") or {}
                final_progress = {
                    "processed_files": res["recomputed"],
                    "total_files": res["recomputed"],
                    "recognized": sum(1 for r in (enriched.get("items") or []) if r.get("work_key")),
                    "message": (
                        f"免扫 115 重算完成（{res['recomputed']} 项）："
                        f"新增 {s.get('add', 0)}、洗版 {s.get('upgrade', 0)}、留在原大包 {s.get('keep_in_package', 0)}"
                    ),
                }
                return enriched, final_progress

            return self._core_jobs.submit("package_screen", _runner)
        except HTTPException:
            raise
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"PT115 免扫重算失败：{exc}") from exc

    def read_core_executions(self, limit: PageSize = 20) -> dict[str, Any]:
        store = self._read_store()
        if not store:
            return {"items": [], "real_115_writes": 0}
        try:
            return {"items": core_executor.list_execution_runs(store, limit=limit), "real_115_writes": 0}
        except sqlite3.Error:
            raise HTTPException(503, "PT115 执行记录暂不可读") from None

    def run_core_execute(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise HTTPException(422, "执行请求格式无效")
        raw_tasks = body.get("tasks") if isinstance(body.get("tasks"), list) else None
        raw_ids = body.get("object_ids") if isinstance(body.get("object_ids"), list) else None
        raw_filter = body.get("select_all_filter") if isinstance(body.get("select_all_filter"), dict) else None
        if not raw_tasks and not raw_ids and not raw_filter:
            raise HTTPException(422, "执行请求须包含非空 object_ids、select_all_filter 或 tasks 列表")
        try:
            # 防重复提交：若已有 core_execute 后台任务正在运行，直接接回该 job
            read_store = self._read_store()
            if read_store is not None:
                latest_exec = core_jobs.get_latest_job(read_store, kind="core_execute")
                if (
                    latest_exec
                    and latest_exec.get("status") == "running"
                    and str(latest_exec.get("job_id") or "") in self._core_jobs.active_job_ids()
                ):
                    return {**latest_exec, "already_running": True}

            with self._writable_store() as store:
                cfg = core_config.load_core_config(store)
                live = body.get("live") is True and body.get("dry_run") is not True
                if live and not cfg.real_115_write_enabled:
                    raise HTTPException(403, "真实 115 执行开关未启用，请先在「通用配置」中显式启用")
                dry_run = not (live and cfg.real_115_write_enabled)

                submitted_via = (
                    "select_all_filter" if raw_filter is not None
                    else ("object_ids" if raw_ids is not None else "tasks")
                )
                force_set = {
                    str(x).strip()
                    for x in (body.get("force_object_ids") or [])
                    if str(x or "").strip()
                } if isinstance(body.get("force_object_ids"), list) else set()
                batch_size = max(1, min(200, int(body.get("batch_size") or 100)))

                def _prepare_execute_tasks(
                    prep_store,
                    *,
                    report_fn=None,
                    cancel_evt=None,
                ) -> tuple[list[dict[str, Any]], int, int, int, int, int]:
                    if raw_filter is not None:
                        f_view = str(raw_filter.get("view") or "").strip()
                        f_search = str(raw_filter.get("search") or "").strip()
                        f_job_id = str(raw_filter.get("job_id") or "").strip()
                        f_excl = {
                            str(x).strip()
                            for x in (raw_filter.get("excluded_object_ids") or [])
                            if str(x or "").strip()
                        } if isinstance(raw_filter.get("excluded_object_ids"), list) else set()
                        cand_tasks = core_jobs.select_screen_items_by_filter(
                            prep_store,
                            f_job_id,
                            view=f_view,
                            search=f_search,
                            excluded_object_ids=f_excl,
                        )
                        req_cnt = len(cand_tasks)
                        if not cand_tasks:
                            raise HTTPException(422, "当前筛选视图下暂无可执行条目，请调整筛选条件或重新扫描")
                    elif raw_ids is not None:
                        id_list = list(dict.fromkeys(str(x).strip() for x in raw_ids if str(x or "").strip()))
                        req_cnt = len(id_list)
                        latest_screen = core_jobs.get_latest_done_job(prep_store, kind="package_screen")
                        screen_items = ((latest_screen or {}).get("result") or {}).get("items") or []
                        by_id = {str(row.get("object_id") or ""): row for row in screen_items if isinstance(row, dict) and row.get("object_id")}
                        cand_tasks = []
                        for oid in id_list:
                            row = by_id.get(oid)
                            if not row:
                                continue
                            if row.get("decision") == "KEEP_IN_PACKAGE" or oid in force_set:
                                cand_tasks.append({**row, "force_execute": True, "target": row.get("target") or row.get("manual_target")})
                            else:
                                cand_tasks.append(dict(row))
                        if not cand_tasks:
                            raise HTTPException(422, "未在最近大包筛选结果中匹配到所选 object_ids，请先重新扫描筛选")
                    else:
                        cand_tasks = list(raw_tasks or [])
                        req_cnt = len(cand_tasks)

                    match_cnt = len(cand_tasks)
                    skip_exec_cnt = 0
                    blocked_cnt = 0
                    unverified_cnt = 0
                    if not dry_run:
                        by_obj, by_src = core_executor.list_live_executed_map(prep_store)
                        cand_tasks = [
                            t for t in cand_tasks
                            if str(t.get("object_id") or "") not in by_obj
                            and str(t.get("source_path") or "") not in by_src
                        ]
                        skip_exec_cnt = match_cnt - len(cand_tasks)
                        if not cand_tasks:
                            raise HTTPException(409, "所选条目均已真实执行完成，无需重复执行")
                        # 批量一次载入探测缓存与本轮已通过门禁缓存，续跑时秒级复用已通过结果、仅增量校验新增/变更/未校验项
                        probe_cache_map = core_probe.load_all_cached_probes(prep_store)
                        active_screen_jid = (
                            str(raw_filter.get("job_id") or "").strip()
                            if raw_filter is not None
                            else ""
                        )
                        if not active_screen_jid:
                            _scr_meta = core_jobs.get_latest_done_job(prep_store, kind="package_screen", include_items=False)
                            active_screen_jid = str((_scr_meta or {}).get("job_id") or "")
                        gate_cache_map = core_probe.load_exec_gate_cache(prep_store, active_screen_jid) if active_screen_jid else {}
                        gate_adapter = core_mp_adapter.MPNativeAdapter()
                        gate_ledger_map, _ = core_ledger._load_ledger_maps(prep_store)
                        gate_exclusions = core_ledger.detect_rule_group_exclusions(gate_adapter, cfg.priority_rule_group)
                        gate_rule_sig = core_probe.compute_rule_group_fingerprint(
                            gate_adapter, cfg.priority_rule_group, gate_exclusions,
                        )
                        newly_passed_fps: dict[str, str] = {}
                        gate_reused_cnt = 0
                        unverified_tasks: list[dict[str, Any]] = []
                        blocked_tasks: list[tuple[dict[str, Any], dict[str, Any], str]] = []
                        executable_tasks: list[dict[str, Any]] = []
                        total_check = len(cand_tasks)
                        for idx, t in enumerate(cand_tasks, start=1):
                            if cancel_evt is not None and cancel_evt.is_set():
                                break
                            if report_fn is not None and (idx == 1 or idx % 500 == 0 or idx == total_check):
                                report_fn("preparing", {
                                    "mode": "live",
                                    "batch_index": 0,
                                    "batch_total": 0,
                                    "processed_files": idx,
                                    "total_files": total_check,
                                    "done": 0,
                                    "failed": 0,
                                    "failed_object_ids": [],
                                    "message": (
                                        f"正在后台校验探测门禁（{idx}/{total_check}，已通过 {len(executable_tasks)} "
                                        f"[复用 {gate_reused_cnt}] / 拦截 {len(blocked_tasks)}）…"
                                    ),
                                })
                            if t.get("force_execute"):
                                executable_tasks.append(t)
                                continue
                            cached = core_probe.lookup_cached_probe_from_map(
                                probe_cache_map,
                                sha1=str(t.get("sha1") or ""),
                                pickcode=str(t.get("pickcode") or ""),
                                source_path=str(t.get("source_path") or ""),
                            )
                            if t.get("probe_verified") is False and cached is None:
                                unverified_tasks.append(t)
                                continue
                            oid = str(t.get("object_id") or "").strip()
                            wk = str(t.get("work_key") or "").strip()
                            fp = core_probe.compute_exec_gate_fingerprint(
                                t,
                                cached,
                                rule_sig=gate_rule_sig,
                                ledger_row=gate_ledger_map.get(wk) if wk else None,
                            )
                            if oid and gate_cache_map.get(oid) == fp:
                                gate_reused_cnt += 1
                                executable_tasks.append(t)
                                continue
                            if cached is not None:
                                evaluated = core_probe._apply_probe_to_item(
                                    prep_store,
                                    t,
                                    cached,
                                    cfg,
                                    gate_adapter,
                                    ledger_by_work=gate_ledger_map,
                                    rule_exclusions=gate_exclusions,
                                )
                                if str(evaluated.get("decision") or "") not in ("ADD", "UPGRADE"):
                                    blocked_tasks.append((t, evaluated, str(evaluated.get("reason") or "实测参数不符合规则组")))
                                    continue
                            if oid:
                                newly_passed_fps[oid] = fp
                            executable_tasks.append(t)

                        # 持久化本轮新通过门禁的指纹，供同筛选轮次续跑秒级复用
                        if active_screen_jid and newly_passed_fps:
                            core_probe.save_exec_gate_cache(prep_store, active_screen_jid, newly_passed_fps)

                        # 将被探测门拦截的项持久化降回大包，标注原因
                        if blocked_tasks:
                            latest_scr = core_jobs.get_latest_done_job(prep_store, kind="package_screen")
                            if latest_scr and isinstance(latest_scr.get("result"), dict):
                                eval_by_oid = {str(orig.get("object_id") or ""): ev for orig, ev, _ in blocked_tasks if orig.get("object_id")}
                                eval_by_src = {str(orig.get("source_path") or ""): ev for orig, ev, _ in blocked_tasks if orig.get("source_path")}
                                scr_res = dict(latest_scr["result"])
                                updated_items = []
                                for row in (scr_res.get("items") or []):
                                    ev = eval_by_oid.get(str(row.get("object_id") or "")) or eval_by_src.get(str(row.get("source_path") or ""))
                                    updated_items.append(ev if ev is not None else row)
                                scr_res["items"] = updated_items
                                enriched_scr = core_executor.enrich_screening_with_executions(prep_store, scr_res)
                                if enriched_scr is not None:
                                    core_jobs.update_job_result(prep_store, latest_scr["job_id"], enriched_scr)

                        if not executable_tasks and not (cancel_evt is not None and cancel_evt.is_set()):
                            if blocked_tasks:
                                sample_reason = blocked_tasks[0][2]
                                raise HTTPException(
                                    409,
                                    f"所选条目中有 {len(blocked_tasks)} 项实测媒体参数不符合规则组要求，已被探测门拦截禁止真实执行并已降回原大包（示例：{sample_reason}）",
                                )
                            if unverified_tasks:
                                raise HTTPException(
                                    409,
                                    f"所选条目中有 {len(unverified_tasks)} 项尚未完成媒体流探测校验，校验通过前不可真实执行，请等待后台校验完成或点击「校验待入库项」",
                                )
                        cand_tasks = executable_tasks
                        blocked_cnt = len(blocked_tasks)
                        unverified_cnt = len(unverified_tasks)
                    return cand_tasks, req_cnt, match_cnt, skip_exec_cnt, blocked_cnt, unverified_cnt

                # 大批量（全选 select_all_filter 或 >20 项）立即创建 job 返回，准备与门禁校验全放后台异步，彻底杜绝 HTTP 504；
                # 小批量（<=20 项显式 object_ids/tasks）保持同步门禁预检以即时返回 409/422 合同。
                async_prepare = (
                    raw_filter is not None
                    or len(raw_ids or raw_tasks or []) > 20
                )
                prepped_sync: tuple[list[dict[str, Any]], int, int, int, int, int] | None = None
                if async_prepare:
                    if raw_filter is not None:
                        f_view = str(raw_filter.get("view") or "").strip()
                        f_search = str(raw_filter.get("search") or "").strip()
                        f_job_id = str(raw_filter.get("job_id") or "").strip()
                        f_excl = {
                            str(x).strip()
                            for x in (raw_filter.get("excluded_object_ids") or [])
                            if str(x or "").strip()
                        } if isinstance(raw_filter.get("excluded_object_ids"), list) else set()
                        est_cnt = core_jobs.count_selectable_screen_items_by_filter(
                            store, f_job_id, view=f_view, search=f_search, excluded_object_ids=f_excl,
                        )
                        if est_cnt <= 0:
                            raise HTTPException(422, "当前筛选视图下暂无可执行条目，请调整筛选条件或重新扫描")
                else:
                    prepped_sync = _prepare_execute_tasks(store)

            def _runner(report, cancel):
                mode_label = "真实执行" if not dry_run else "沙箱模拟"
                mode_key = "live" if not dry_run else "dry_run"
                if prepped_sync is not None:
                    tasks, requested_count, matched_count, skipped_executed_count, probe_blocked_count, _probe_unverified_skipped = prepped_sync
                else:
                    report("preparing", {
                        "mode": mode_key,
                        "batch_index": 0,
                        "batch_total": 0,
                        "processed_files": 0,
                        "total_files": 0,
                        "done": 0,
                        "failed": 0,
                        "failed_object_ids": [],
                        "message": f"正在后台加载待{mode_label}清单并校验探测门禁…",
                    })
                    try:
                        with self._writable_store() as prep_store:
                            tasks, requested_count, matched_count, skipped_executed_count, probe_blocked_count, _probe_unverified_skipped = _prepare_execute_tasks(
                                prep_store, report_fn=report, cancel_evt=cancel,
                            )
                    except HTTPException as exc:
                        raise RuntimeError(str(getattr(exc, "detail", None) or exc)) from exc

                batches = [tasks[i:i + batch_size] for i in range(0, len(tasks), batch_size)]
                total_tasks = len(tasks)
                batch_total = len(batches)
                demote_note = (
                    f"（已自动剔除 {probe_blocked_count} 项不符规则条目降回大包）"
                    if probe_blocked_count > 0
                    else ""
                )
                report("executing", {
                    "mode": mode_key,
                    "batch_index": 1,
                    "batch_total": batch_total,
                    "processed_files": 0,
                    "total_files": total_tasks,
                    "done": 0,
                    "failed": 0,
                    "probe_blocked_count": probe_blocked_count,
                    "failed_object_ids": [],
                    "message": f"正在后台分批启动{mode_label}（共 {batch_total} 批 / {total_tasks} 项）{demote_note}…",
                })
                adapter = core_mp_adapter.MPNativeAdapter()
                # 跨批次复用同一个 MPStorageAdapter 实例，保持目录缓存与季级列举缓存贯穿整次执行
                shared_storage = (
                    core_executor.MPStorageAdapter(cfg.u115_storage)
                    if (not dry_run and cfg.u115_storage)
                    else None
                )
                total_done = 0
                total_failed = 0
                total_rolled_back = 0
                total_real_writes = 0
                processed_before = 0
                run_ids: list[str] = []
                failed_object_ids: list[str] = []
                all_items: list[dict[str, Any]] = []
                done_items_kept = 0
                items_total_count = 0
                items_truncated = False
                _max_done_items_in_result = 2000

                for batch_idx, batch in enumerate(batches, start=1):
                    if cancel.is_set():
                        break

                    def _on_batch_progress(p: dict[str, Any], *, _b_idx=batch_idx, _before=processed_before) -> None:
                        in_batch = int(p.get("processed_files") or 0)
                        cur_path = str(p.get("current_path") or "")
                        report("executing", {
                            "mode": mode_key,
                            "batch_index": _b_idx,
                            "batch_total": batch_total,
                            "processed_files": min(total_tasks, _before + in_batch),
                            "total_files": total_tasks,
                            "done": total_done,
                            "failed": total_failed,
                            "failed_object_ids": failed_object_ids,
                            "current_path": cur_path,
                            "message": (
                                f"{mode_label}第 {_b_idx}/{batch_total} 批（已处理 {min(total_tasks, _before + in_batch)}/{total_tasks}，"
                                f"完成 {total_done} / 失败 {total_failed}）：{p.get('message') or cur_path}"
                            ),
                        })

                    with self._writable_store() as store:
                        res = core_executor.execute_core_tasks(
                            store, batch, cfg, adapter,
                            storage=shared_storage,
                            dry_run=dry_run,
                            on_progress=_on_batch_progress,
                            cancel_event=cancel,
                            pre_exec_probe=not dry_run,
                            scrape_queue=(self._scrape_queue if not dry_run else None),
                        )
                        if not dry_run:
                            _t_sync = monotonic()
                            synced_ok = core_jobs.mark_screen_items_executed_incremental(
                                store,
                                list(res.get("steps") or []),
                                run_id=str(res.get("run_id") or ""),
                            )
                            if not synced_ok:
                                self._sync_latest_screen_job(store)
                            sync_s = monotonic() - _t_sync
                            core_executor._log_mp(
                                "info",
                                "PT115 第 %d/%d 批筛选同步完成 run_id=%s screen_sync=%.3fs incremental=%s",
                                batch_idx,
                                batch_total,
                                str(res.get("run_id") or ""),
                                sync_s,
                                synced_ok,
                            )

                    run_ids.append(str(res.get("run_id") or ""))
                    total_done += int((res.get("counts") or {}).get("done") or 0)
                    total_failed += int((res.get("counts") or {}).get("failed") or 0)
                    total_rolled_back += int((res.get("counts") or {}).get("rolled_back") or 0)
                    total_real_writes += int(res.get("real_115_writes") or 0)
                    batch_items = list(res.get("steps") or res.get("items") or [])
                    items_total_count += len(batch_items)
                    for it in batch_items:
                        st_val = str(it.get("status") or "")
                        if st_val in ("done", "skipped_exists"):
                            if done_items_kept < _max_done_items_in_result:
                                all_items.append(it)
                                done_items_kept += 1
                            else:
                                items_truncated = True
                        else:
                            all_items.append(it)
                            if st_val in ("failed", "rolled_back"):
                                oid = str(it.get("object_id") or "").strip()
                                if oid and oid not in failed_object_ids:
                                    failed_object_ids.append(oid)
                    processed_before = min(total_tasks, processed_before + len(batch))
                    report("executing", {
                        "mode": mode_key,
                        "batch_index": batch_idx,
                        "batch_total": batch_total,
                        "processed_files": processed_before,
                        "total_files": total_tasks,
                        "done": total_done,
                        "failed": total_failed,
                        "failed_object_ids": failed_object_ids,
                        "current_path": "",
                        "message": (
                            f"{mode_label}已完成第 {batch_idx}/{batch_total} 批"
                            f"（完成 {total_done} / 失败 {total_failed} / 共 {total_tasks} 项）"
                        ),
                    })

                cancelled_flag = cancel.is_set()
                summary_res = {
                    "mode": mode_key,
                    "submitted_via": submitted_via,
                    "requested_count": requested_count,
                    "matched_count": matched_count,
                    "skipped_executed_count": skipped_executed_count,
                    "run_id": run_ids[-1] if run_ids else "",
                    "run_ids": run_ids,
                    "batch_total": batch_total,
                    "counts": {
                        "total": total_tasks,
                        "done": total_done,
                        "failed": total_failed,
                        "rolled_back": total_rolled_back,
                    },
                    "failed_object_ids": failed_object_ids,
                    "items": all_items,
                    "items_total": items_total_count,
                    "items_truncated": items_truncated,
                    "cancelled": cancelled_flag,
                    "real_115_writes": total_real_writes,
                }
                final_progress = {
                    "mode": mode_key,
                    "batch_index": len(run_ids),
                    "batch_total": batch_total,
                    "processed_files": processed_before,
                    "total_files": total_tasks,
                    "done": total_done,
                    "failed": total_failed,
                    "failed_object_ids": failed_object_ids,
                    "recognized": total_done,
                    "unrecognized": total_failed,
                    "message": (
                        f"{mode_label}已取消（已完成 {total_done} / 失败 {total_failed} / 共 {total_tasks} 项，已完成项已保留）"
                        if cancelled_flag
                        else f"{mode_label}完成（共 {batch_total} 批 / {total_tasks} 项：完成 {total_done} / 失败 {total_failed} / 回滚 {total_rolled_back}）"
                    ),
                }
                return summary_res, final_progress

            return self._core_jobs.submit("core_execute", _runner)
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError):
            raise HTTPException(503, "PT115 执行记录暂不可写") from None

    def rollback_core_execution(self, run_id: str) -> dict[str, Any]:
        try:
            store = self._read_store()
            if not store:
                raise HTTPException(404, f"未找到执行批次: {run_id}")
            existing_runs = {r["run_id"]: r for r in core_executor.list_execution_runs(store, limit=100)}
            run_meta = existing_runs.get(run_id)
            if run_meta is None:
                raise HTTPException(404, f"未找到执行批次: {run_id}")
            cfg = core_config.load_core_config(store)
            if run_meta.get("mode") == "live" and not bool(cfg.real_115_write_enabled):
                raise HTTPException(403, "当前未开启真实 115 执行开关（real_115_write_enabled=False），已阻断真实云端回滚")

            def _runner(report, cancel):
                report("rolling_back", {"message": f"正在按逆序回滚批次 {run_id}…"})
                with self._writable_store() as wstore:
                    res = core_executor.rollback_execution_run(wstore, run_id, config=cfg, cancel_event=cancel)
                    self._sync_latest_screen_job(wstore)
                final_progress = {
                    "recognized": len(res.get("reverted_work_keys") or []),
                    "message": f"批次 {run_id} 已按逆序回滚 {len(res.get('reverted_work_keys') or [])} 项",
                }
                return res, final_progress

            return self._core_jobs.submit("core_rollback", _runner)
        except core_jobs.JobConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError):
            raise HTTPException(503, "PT115 回滚记录暂不可写") from None

    def package_recognize(self, root_id: int, task: int, body: dict[str, Any], page: Page = 1) -> dict:
        host = self._package_host()
        lock = host.worker.native_lock
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "增强索引正在读取，请稍后重试")
        try:
            if host.root_id != root_id or host.source is None:
                raise PermissionError
            host.session.check()
            host.session.check_expiry()
            if body == {"action": "duplicates"}:
                return package_duplicates.run(host, task, page)
            if body.get("action") == "simulate" and not body.keys() - {"action", "policy", "routes", "filters", "batch", "attachments"}:
                rules = package_duplicates.screen.policy(body.get("policy", {}))
                routes = package_duplicates.sim.routes(body.get("routes", {}))
                return package_duplicates.simulate(host, task, page, rules, routes,
                                                   body.get("filters"), body.get("batch"), body.get("attachments"))
            if body.keys() == {"action", "policy"} and body["action"] == "screen":
                rules = package_duplicates.screen.policy(body["policy"])
                return package_duplicates.run(host, task, page, rules)
            if body == {"action": "public_lookup"} or (
                    body.keys() == {"action", "object_ids"} and body["action"] == "public_sync"
                    and isinstance(body["object_ids"], list)):
                settings = self._public_settings
                if not settings[0] or not settings[1].strip():
                    raise PermissionError

                def check() -> None:
                    host.session.check()
                    host.session.check_expiry()
                    host.guard()
                    if self._public_settings != settings:
                        raise PermissionError

                lookup = package_recognition.PublicLookup(settings[1], check)
                batch = body.get("object_ids")
                lookup.native_cache = {}
                lookup.previous_page = self._public_native if page > 1 and batch is None else None
                report = package_recognition.run(host, task, page, {"refresh": batch is not None},
                                                 lookup=lookup, batch=batch)
                self._public_native = (task, page, lookup.scope, time(), lookup.native_cache,
                                       lookup.seasons) if batch is None else None
                return report
            if body.keys() & {"correction", "selection", "refresh"}:
                self._public_native = None
            return package_recognition.run(host, task, page, body)
        except Exception:
            if body.get("action") in ("public_lookup", "public_sync"):
                raise HTTPException(409, "请检查手动查询开关、公开片名白名单和封存授权") from None
            if body == {"action": "duplicates"}:
                raise HTTPException(409, "查重未完成，请检查范围、封存有效性和比较规模") from None
            if body.get("action") == "simulate":
                raise HTTPException(409, "模拟或审核未完成，请重新生成并核对版本、分类、偏好和封存状态") from None
            if body.get("action") == "screen":
                raise HTTPException(409, "筛选未完成，请检查规则组、偏好、范围和封存状态") from None
            if "selection" in body:
                raise HTTPException(409, "无法选择，请核验授权并重新获取当前候选和版本") from None
            raise HTTPException(409, "识别未保存，请核验范围、已完成任务及纠错内容") from None
        finally:
            lock.release()

    def package_action(self, action: Search, root_id: int, approval: Search = "",
                       position: int = 0, task: int = 0, offset: int = 0) -> dict:
        host = self._package_host()
        if action != "authorize" and (root_id != host.root_id or host.source is None):
            raise HTTPException(403, "请先核验范围")
        lock = host.worker.native_lock
        serial = action != "pause"
        if serial and not lock.acquire(blocking=False):
            raise HTTPException(409, "增强索引正在读取，请稍后重试")
        try:
            if action == "authorize":
                return host.authorize(root_id, approval)
            if host.root_id != root_id:
                raise PermissionError
            host.session.check()
            host.session.check_expiry()
            if action == "directories":
                return host.directories(offset)
            if action == "advance":
                host.advance(task)
            else:
                task = host.control(action, position, task)
            return dict(id=task, calls=host.session.calls)
        except Exception:
            if action in ("authorize", "directories", "advance"):
                host.invalidate()
            calls = host.session.calls if host.session else 0
            raise HTTPException(409, f"核验或扫描已停止，本次宿主调用 {calls} 次，请检查授权、范围及任务状态") from None
        finally:
            if serial:
                lock.release()

    def read_package_roots(self) -> dict[str, Any]:
        return self._package_query(None, "", 0)

    def read_package_preview(
        self, root_id: Annotated[int, Query(ge=1, le=2**63-1)],
        cursor: Annotated[str, Query(max_length=184, pattern=r"^(?:[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}\..+)?$")] = "",
        limit: PageSize = 20,
        position_id: Annotated[int | None, Query(ge=1, le=2**63-1)] = None,
        manifest: bool = False, group_status: Annotated[str, Query(max_length=9)] = "",
        changes: bool = False, disposition: Annotated[str, Query(max_length=8)] = "",
    ) -> dict[str, Any]:
        """管理员只读索引。游标仅标记位置，不能用作授权。"""
        # 普通预览仅含三个 SQLite 整数，选中目录后增加一个位置 ID。
        if not manifest and len(cursor) > (79 if position_id is not None else 59):
            raise HTTPException(422, "资源包预览游标过长")
        return self._package_query(root_id, cursor, limit, position_id, manifest, group_status, changes, disposition)

    def _package_query(self, root_id: int | None, cursor: str, limit: int,
                       position_id: int | None = None, manifest: bool = False,
                       group_status: str = "", changes: bool = False, disposition: str = "") -> dict[str, Any]:
        with self._lifecycle:
            if not (self.get_state() and self._cloud.enabled and self._cloud.native):
                raise HTTPException(403, "资源包预览不可用")

            source = self._package_source
            host = getattr(getattr(self._collector, "cloud", None), "packages", None)
            if host and host.source is source:
                try:
                    host.session.check()
                    host.session.check_expiry()
                except Exception:
                    host.invalidate()
                    raise HTTPException(403, "宿主授权已变化") from None
            exit_checks = []

            def checked_page(db: sqlite3.Connection) -> dict[str, Any]:
                # 同版本续期不能延长已读页面的证据期限。
                window = package_root_source.ProofWindow()

                def visible_page() -> tuple[dict[str, Any], dict[int, int]]:
                    if root_id is None:
                        return package_discovery.root_overview(
                            db, source, roots=self._cloud.roots, enabled=True, admin=True, window=window)
                    if group_status or changes or disposition:
                        raise ValueError("筛选和差异仅适用于封存清单")
                    result, revision = package_discovery.preview_page(
                        db, source, root_id, cursor, limit, position_id=position_id, roots=self._cloud.roots,
                        enabled=True, admin=True, window=window)
                    return result, {root_id: revision}

                if root_id is None or not manifest:
                    with package_manifest.review_snapshot(db):
                        page, versions = visible_page()
                else:
                    with package_manifest.review_snapshot(db):
                        page, version = package_manifest.manifest_page(
                            db, source, root_id, cursor, limit, position_id=position_id,
                            group_status=group_status, changes=changes, disposition=disposition,
                            window=window, roots=self._cloud.roots, enabled=True, admin=True)
                        if "summary" in page:
                            evidence_stamp = package_manifest.summary_evidence_stamp(db, page["summary"])
                    versions = {root_id: version}

                def recheck_visible_roots() -> None:
                    # 最后一轮目录或扫描查询期间，先读取的根也可能到期或被撤权。
                    db.rollback()
                    db.execute("BEGIN")
                    # 所有可见根的末次授权复核必须共享同一读快照。
                    with package_manifest.review_snapshot(db):
                        for target, version in versions.items():
                            if self._package_source is not source:
                                raise PermissionError("资源包授权已变化")
                            proofs, current = source.resolve(db, target, enabled=True, admin=True, window=window)
                            package_discovery.check_configured_roots(self._cloud.roots, proofs)
                            if current != version or self._package_source is not source:
                                raise PermissionError("资源包授权已变化")
                    db.rollback()
                    window.check()
                    # 期限检查期间任一可见根被撤权，整页都应失效。
                    package_manifest.check_final_scan_version(db, visible_stamp)
                    exit_checks.append(window.check)

                # 此连接仅供本次只读查询。释放 WAL 旧快照，复核读页期间已提交的撤权。
                db.rollback()
                db.execute("BEGIN")
                if root_id is None or not manifest:
                    # 两轮之间主动换读，第二轮的版本标记和页面必须来自同一事务。
                    with package_manifest.review_snapshot(db):
                        visible_stamp = package_manifest.summary_scan_stamp(
                            db, None, (), enabled=True, admin=True)
                        if self._package_source is not source:
                            raise PermissionError("资源包授权已变化")
                        refreshed, revisions = visible_page()
                        if self._package_source is not source or revisions != versions or refreshed != page:
                            raise PermissionError("资源包预览已变化")
                    recheck_visible_roots()
                    return refreshed
                for target, version in versions.items():
                    # 首次换读后，授权、封存轮次和计划证据必须来自同一快照。
                    with package_manifest.review_snapshot(db):
                        if self._package_source is not source:
                            raise PermissionError("资源包授权已变化")
                        proofs, current = source.resolve(db, target, enabled=True, admin=True, window=window)
                        package_discovery.check_configured_roots(self._cloud.roots, proofs)
                        if current != version or self._package_source is not source:
                            raise PermissionError("资源包授权已变化")
                        if position_id is not None:
                            latest = package_manifest.latest_snapshot(
                                db, target, proofs, current, position_id, enabled=True, admin=True)
                            if page["snapshot"] != (str(latest) if latest is not None else None):
                                raise PermissionError("封存轮次已变化")
                            if "summary" in page:
                                # 新事务重新核对本包最新计划、占用释放及全部依赖根。
                                current_summary = package_manifest.snapshot_summary(
                                    db, int(page["snapshot"]), proofs, enabled=True, admin=True,
                                    observe_ms=window.observe_plan_ms)
                                if (current_summary != page["summary"]
                                        or package_manifest.summary_evidence_stamp(db, current_summary) != evidence_stamp):
                                    raise PermissionError("模拟报告已变化")
                    if position_id is not None:
                        # 摘要统计期间可能撤权或撤回证据，换新读快照复核授权和封存轮次。
                        db.rollback()
                        db.execute("BEGIN")
                        with package_manifest.review_snapshot(db):
                            if self._package_source is not source:
                                raise PermissionError("资源包授权已变化")
                            final = source.resolve(db, target, enabled=True, admin=True, window=window)
                            package_discovery.check_configured_roots(self._cloud.roots, final[0])
                            if self._package_source is not source or final != (proofs, current):
                                raise PermissionError("资源包授权已变化")
                            if package_manifest.latest_snapshot(
                                    db, target, proofs, current, position_id, enabled=True, admin=True) != latest:
                                raise PermissionError("封存轮次已变化")
                            if "summary" not in page:
                                # 授权与版本标记必须同读，避免换读后把撤权提交当作初始版本。
                                stamp = package_manifest.summary_scan_stamp(
                                    db, None, proofs, enabled=True, admin=True)
                            else:
                                if package_manifest.summary_evidence_stamp(db, page["summary"]) != evidence_stamp:
                                    raise PermissionError("模拟计划证据已变化")
                                snapshot_id = int(page["snapshot"])
                                plan_stamp = package_manifest.summary_plan_stamp(db, snapshot_id)
                        exit_checks.append(window.check)
                        if "summary" in page:
                            stamps = []
                            scan_stamp = ()
                            for attempt in range(2):
                                with package_manifest.review_snapshot(db):
                                    check_time = package_manifest.check_summary_state(
                                        db, snapshot_id, page["summary"], proofs, enabled=True, admin=True,
                                        observe_scan=None if attempt else stamps.append,
                                        observe_ms=window.observe_plan_ms)
                                    if not attempt:
                                        scan_stamp, = stamps
                                # 明细核验可能耗时，释放旧快照后再确认本地授权和实例内根证明。
                                db.rollback()
                                db.execute("BEGIN")
                                with package_manifest.review_snapshot(db):
                                    if self._package_source is not source or source.resolve(
                                            db, target, enabled=True, admin=True, window=window) != final:
                                        raise PermissionError("资源包授权已变化")
                                    package_discovery.check_configured_roots(self._cloud.roots, final[0])
                                    if package_manifest.latest_snapshot(
                                            db, target, proofs, current, position_id, enabled=True, admin=True) != snapshot_id:
                                        raise PermissionError("封存轮次已变化")
                                    # resolve 仅检查当前包的授权，正式库与推荐来源可独立撤权。
                                    new_stamp = package_manifest.summary_scan_stamp(
                                        db, page["summary"], proofs, enabled=True, admin=True)
                                    if new_stamp[1:] != scan_stamp[1:]:
                                        raise PermissionError("正式库扫描记录已变化")
                                    if package_manifest.summary_plan_stamp(db, snapshot_id) != plan_stamp:
                                        raise PermissionError("模拟报告状态已变化")
                                    if package_manifest.summary_evidence_stamp(db, page["summary"]) != evidence_stamp:
                                        raise PermissionError("模拟计划证据已变化")
                                    if new_stamp != scan_stamp:
                                        # 无关提交仅允许重验一次，期限检查也必须保留本轮快照。
                                        if attempt or not new_stamp or not scan_stamp:
                                            raise PermissionError("正式库索引无法稳定核验")
                                        window.check()
                                if check_time is not None:
                                    exit_checks.append(check_time)
                                if new_stamp == scan_stamp:
                                    # 末次快照可能遮住撤权、首次建计划或单个对象更新。
                                    stamp = new_stamp
                                    break
                                scan_stamp = new_stamp
                        db.rollback()
                        window.check()
                        # 期限检查期间也可能撤权，最后在原连接上核对提交版本。
                        package_manifest.check_final_scan_version(db, stamp)
                return page

            try:
                result = self._query_cloud(checked_page, None)
                for check in exit_checks:
                    check()
                # 生命周期锁允许同线程重入，退出读事务时也可能已重载。
                if self._package_source is not source:
                    raise PermissionError("资源包授权已变化")
            except PermissionError:
                raise HTTPException(403, "资源包范围不可用，请重新核验") from None
            except ValueError:
                raise HTTPException(422, "资源包分页参数或索引无效") from None
            except (OSError, sqlite3.Error):
                raise HTTPException(503, "资源包索引暂不可读") from None
            if result is None:
                raise HTTPException(503, "资源包索引暂不可读")
            return result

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
            # 即使旧配置允许网络探测，助手首跳也可能复制和清理网盘副本。
            # 单项和批量统一在读取本地文件、写入校验记录或发起请求前拒绝。
            if remote:
                raise HTTPException(409, "已停用远程字节校验，无法保证助手跳转只读。请使用本地校验")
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
                {**self.read_cloud_item(item), "attempt": attempts[item]}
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
                  AND NOT EXISTS (SELECT 1 FROM pkg_snapshot WHERE scan_id=cloud_scans.id)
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
            "remote_probe_policy": "disabled_unverified_redirect",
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

    # ── PT 自动化流水线接口（Phase P1-P4） ─────────────────────────

    def read_pt_config(self) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"config": pt_pipeline.PtAutomationConfig().to_dict(), "database_ready": False}
        try:
            cfg = pt_pipeline.load_pt_config(store)
            return {"config": cfg.to_dict(), "database_ready": True}
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取 PT 自动化配置失败：{exc}") from exc

    def write_pt_config(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise HTTPException(422, "配置内容必须为 JSON 对象")
        try:
            with self._writable_store(allow_when_disabled=True) as store:
                saved = pt_pipeline.save_pt_config(store, body)
                return {"config": saved.to_dict(), "saved": True}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"保存 PT 自动化配置失败：{exc}") from exc

    def read_pt_site_stats(self, days: int = 0) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {
                "summary": {
                    "site_count": 0, "task_count": 0, "seeding_count": 0,
                    "failed_count": 0, "total_size_bytes": 0, "downloaded_bytes": 0,
                    "uploaded_bytes": 0, "estimated_pt_usage_bytes": 0,
                    "free_download_bytes": 0, "discount_download_bytes": 0,
                    "overall_ratio": 0.0, "logical_cleanup_bytes": 0,
                    "actual_freed_bytes": 0, "cleanup_run_count": 0,
                    "verified_count": 0, "local_cleaned_count": 0,
                    "torrent_cleaned_count": 0,
                },
                "sites": [],
                "days": max(0, int(days or 0)),
            }
        try:
            return pt_pipeline.get_site_contribution_stats(store, days=max(0, int(days or 0)))
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取 PT 站点统计失败：{exc}") from exc

    def reset_pt_site_stats(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        since_ms = 0 if opts.get("clear") is True else now_ms()
        try:
            with self._writable_store() as store:
                return pt_pipeline.reset_stats_baseline(store, since_ms=since_ms)
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"重置统计起点失败：{exc}") from exc

    def read_pt_tasks(
        self,
        state: str = "",
        group: str = "",
        site: str = "",
        search: Search = "",
        page: Page = 1,
        page_size: PageSize = 20,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        store = self._collector.store if self._collector is not None else self._read_store()
        if store is None:
            return {
                "items": [], "total": 0, "page": page, "page_size": page_size,
                "state_counts": {},
                "group_counts": {"all": 0, "in_progress": 0, "pending_verify": 0, "done_seeding": 0, "abnormal": 0},
            }
        try:
            return pt_pipeline.list_pipeline_tasks(
                store,
                state=state,
                group=group,
                site=site,
                search=search,
                page=page,
                page_size=page_size,
                hide_archived=not include_archived,
            )
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取 PT 任务状态机失败：{exc}") from exc

    def sync_pt_tasks(self) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                result = pt_pipeline.sync_pipeline_state(store, now=now_ms())
                return {"synced": True, **result}
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"同步 PT 任务状态机失败：{exc}") from exc

    def read_pt_failed_tasks(self, limit: PageSize = 50) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"items": [], "total": 0}
        try:
            return pt_pipeline.list_failed_tasks(store, limit=limit)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取失败任务列表失败：{exc}") from exc

    def retry_pt_task(self, pipeline_id: str) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                return pt_pipeline.retry_pipeline_task(store, pipeline_id, now=now_ms())
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"重试任务失败：{exc}") from exc

    def retransfer_pt_task(self, pipeline_id: str) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                return pt_pipeline.retransfer_untransferred_files(store, pipeline_id, now=now_ms())
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"补整理失败：{exc}") from exc

    def dismiss_pt_task(self, pipeline_id: str) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                return pt_pipeline.dismiss_pipeline_task(store, pipeline_id, now=now_ms())
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"清除异常任务失败：{exc}") from exc

    def dismiss_abnormal_pt_tasks(self) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                return pt_pipeline.dismiss_abnormal_tasks(store, now=now_ms())
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"批量忽略异常任务失败：{exc}") from exc

    def verify_pt_task(self, pipeline_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        pipeline_id = str(pipeline_id or "").strip()
        cloud_verify = opts.get("cloud_verify") is True
        # 默认纯本地核对。清理页显式请求 cloud_verify 时，执行云端存在/大小/SHA1 核验。
        enable_ffprobe = opts.get("enable_ffprobe", False) is True
        sync_ledger = opts.get("sync_ledger", True) is not False
        async_mode = opts.get("async_mode") is True and enable_ffprobe
        run_async = async_mode or cloud_verify
        if run_async:
            existing_id = self._pt_verify_jobs.get(pipeline_id)
            if not existing_id:
                latest = core_jobs.get_latest_job(self._read_store(), "pt_verify")
                if latest and latest.get("status") == "running" and str(
                    (latest.get("progress") or {}).get("pipeline_id") or ""
                ) == pipeline_id:
                    existing_id = str(latest["job_id"])
                    self._pt_verify_jobs[pipeline_id] = existing_id
            if existing_id:
                existing = core_jobs.get_job(self._read_store(), existing_id)
                if existing and existing.get("status") == "running":
                    return {**existing, "already_running": True, "pipeline_id": pipeline_id}
                self._pt_verify_jobs.pop(pipeline_id, None)

            def _runner(report, cancel):
                report("verifying", {"pipeline_id": pipeline_id, "message": f"正在后台串行校验任务 {pipeline_id}…"})
                try:
                    with self._writable_store() as store:
                        pt_pipeline.sync_pipeline_upload_projection(store, pipeline_id, now=now_ms())
                        res = pt_verifier.verify_pipeline_task(
                            store,
                            pipeline_id,
                            enable_ffprobe=enable_ffprobe,
                            local_fast=False if cloud_verify else None,
                            sync_ledger=sync_ledger,
                            on_progress=lambda p: report("verifying", p),
                            cancel_event=cancel,
                            now=now_ms(),
                        )
                finally:
                    self._pt_verify_jobs.pop(pipeline_id, None)
                msg = (
                    f"校验已触发 115 风控熔断：{res.get('last_error')}"
                    if res.get("circuit_broken")
                    else f"校验完成：状态 {res.get('state')}（通过 {res.get('verified_files')}/{res.get('total_files')}，回写账本 {res.get('ledger_synced', 0)} 项）"
                )
                return res, {"processed_files": res.get("processed_files", 0), "total_files": res.get("total_files", 0), "message": msg}
            dedupe_key = f"single:{pipeline_id}:{'strict' if cloud_verify else 'fast'}:{'ff' if enable_ffprobe else 'no'}"
            try:
                job = self._core_jobs.submit("pt_verify", _runner, dedupe_key=dedupe_key)
                if job.get("job_id"):
                    self._pt_verify_jobs[pipeline_id] = str(job["job_id"])
                return {**job, "pipeline_id": pipeline_id}
            except core_jobs.JobConflictError as exc:
                raise HTTPException(409, str(exc)) from exc
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise HTTPException(503, f"提交后台校验任务失败：{exc}") from exc
        try:
            with self._writable_store() as store:
                pt_pipeline.sync_pipeline_upload_projection(store, pipeline_id, now=now_ms())
                return pt_verifier.verify_pipeline_task(
                    store,
                    pipeline_id,
                    enable_ffprobe=enable_ffprobe,
                    local_fast=False if cloud_verify else None,
                    sync_ledger=sync_ledger,
                    now=now_ms(),
                )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"校验任务失败：{exc}") from exc

    def verify_pending_pt_tasks(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        limit = max(1, min(200, int(opts.get("limit", 100) or 100)))
        raw_pids = opts.get("pipeline_ids")
        pipeline_ids = [str(p).strip() for p in raw_pids if str(p or "").strip()] if isinstance(raw_pids, list) else None
        # 默认纯本地毫秒级核对（关闭 ffprobe 与 115 API 调用，零风控、1秒内完成全部任务）；
        # 显式传入 cloud_verify=True 时透传 local_fast=False 执行串行限速 strict 云端核验。
        cloud_verify = opts.get("cloud_verify") is True
        enable_ffprobe = opts.get("enable_ffprobe", False) is True
        local_fast = False if cloud_verify else (not enable_ffprobe)
        # 仅当调用方显式要求 force_reverify=True 时强制全量重算；默认保留「已通过 strict 且未过期文件跳过」优化，
        # 存量 local_fast / verified_at=0 / 过期 / 缺云端证据文件仍会自动重新执行 strict 核验。
        force_reverify = opts.get("force_reverify") is True
        sync_ledger = opts.get("sync_ledger", True) is not False
        async_mode = opts.get("async_mode") is True and (enable_ffprobe or cloud_verify)
        if async_mode:
            def _runner(report, cancel):
                mode_label = "strict 云端" if cloud_verify else "画质抽检"
                target_count = len(pipeline_ids) if pipeline_ids is not None else limit
                report("verifying", {
                    "processed_files": 0,
                    "total_files": target_count,
                    "verified": 0,
                    "failed": 0,
                    "message": f"正在后台串行批量校验（{mode_label}）最多 {target_count} 条任务…",
                })
                with self._writable_store() as store:
                    res = pt_verifier.verify_pending_tasks(
                        store,
                        limit=max(limit, len(pipeline_ids) if pipeline_ids else limit),
                        pipeline_ids=pipeline_ids,
                        enable_ffprobe=enable_ffprobe,
                        local_fast=local_fast,
                        force_reverify=force_reverify,
                        sync_ledger=sync_ledger,
                        on_progress=lambda p: report("verifying", p),
                        cancel_event=cancel,
                        now=now_ms(),
                    )
                msg = (
                    f"批量校验遇 115 风控已自动熔断：{res.get('circuit_reason')}"
                    if res.get("circuit_broken")
                    else f"批量校验完成：检查 {res.get('checked', 0)}，通过 {res.get('verified', 0)}，失败 {res.get('failed', 0)}，回写账本 {res.get('ledger_synced', 0)}"
                )
                return res, {
                    "processed_files": res.get("checked", 0),
                    "total_files": res.get("total", res.get("checked", 0)),
                    "verified": res.get("verified", 0),
                    "failed": res.get("failed", 0),
                    "message": msg,
                }
            target_sig = ",".join(sorted(pipeline_ids)) if pipeline_ids is not None else f"pending:{limit}"
            dedupe_key = f"batch:{target_sig}:{'strict' if cloud_verify else 'fast'}:{'ff' if enable_ffprobe else 'no'}:{'f' if force_reverify else 'n'}"
            try:
                return self._core_jobs.submit("pt_verify", _runner, dedupe_key=dedupe_key)
            except core_jobs.JobConflictError as exc:
                raise HTTPException(409, str(exc)) from exc
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise HTTPException(503, f"提交后台批量校验失败：{exc}") from exc
        try:
            with self._writable_store() as store:
                return pt_verifier.verify_pending_tasks(
                    store,
                    limit=max(limit, len(pipeline_ids) if pipeline_ids else limit),
                    pipeline_ids=pipeline_ids,
                    enable_ffprobe=enable_ffprobe,
                    local_fast=local_fast,
                    force_reverify=force_reverify,
                    sync_ledger=sync_ledger,
                    now=now_ms(),
                )
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"批量校验待核验任务失败：{exc}") from exc

    def preview_pt_cleanup(self, phase: str = "full") -> dict[str, Any]:
        path_maps = getattr(self._settings, "path_maps", ()) or ()
        if self._collector is not None:
            try:
                return pt_cleanup.preview_cleanup(
                    self._collector.store, phase=phase, now=now_ms(), path_maps=path_maps,
                )
            except (OSError, sqlite3.Error) as exc:
                raise HTTPException(503, f"读取清理预检失败：{exc}") from exc
        db_file = Path(self.get_data_path()) / "pt115.sqlite3"
        if not db_file.is_file():
            return {
                "phase": phase, "cleanup_enabled": False, "cleanup_dry_run": True,
                "cleanup_timing_policy": "after_seed",
                "total_candidates": 0, "eligible_count": 0, "blocked_count": 0, "completed_count": 0,
                "items": [], "completed_items": [],
            }
        try:
            with self._writable_store(allow_when_disabled=True) as store:
                return pt_cleanup.preview_cleanup(store, phase=phase, now=now_ms(), path_maps=path_maps)
        except (OSError, sqlite3.Error, StoreError) as exc:
            raise HTTPException(503, f"读取清理预检失败：{exc}") from exc

    def run_pt_cleanup(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        phase = str(opts.get("phase") or "full")
        dry_run = opts.get("dry_run", True) is not False
        confirmed = opts.get("confirmed") is True
        pids = opts.get("pipeline_ids") if isinstance(opts.get("pipeline_ids"), list) else None
        clean_pids = [str(p).strip() for p in (pids or []) if str(p).strip()]
        async_mode = opts.get("async_mode") is True
        # D (F01/F02/F03)：API 触发真实删除必须明确 confirmed=True 且提供非空 pipeline_ids，
        # 严禁将未确认请求隐式转为 auto 或将空数组归一化为 None 扩大为全库扫描
        if not dry_run:
            if not confirmed:
                raise HTTPException(403, "真实清理操作需要明确确认（confirmed=true），已阻断")
            if not clean_pids:
                raise HTTPException(422, "手动真实清理必须明确勾选至少一项任务，禁止空列表扩大到全部任务")
        if async_mode:
            def _runner(report, cancel):
                mode_lbl = "Dry-Run 模拟演练" if dry_run else "真实彻底清理"
                report("cleaning", {"message": f"正在后台执行 {mode_lbl} ({phase})…"})
                path_maps = getattr(self._settings, "path_maps", ()) or ()
                resolved_intent = "preview" if dry_run else "manual"
                with self._writable_store() as store:
                    res = pt_cleanup.execute_cleanup(
                        store,
                        phase=phase,
                        dry_run=dry_run,
                        confirmed=confirmed,
                        allow_auto=False,
                        intent=resolved_intent,
                        pipeline_ids=clean_pids if (not dry_run or clean_pids) else None,
                        path_maps=path_maps,
                        cancel_event=cancel,
                        now=now_ms(),
                    )
                msg = f"{mode_lbl}完成：通过 {res.get('eligible_count', 0)}，阻断 {res.get('blocked_count', 0)}，逻辑删除 {res.get('logical_bytes', 0)}B，实际释放 {res.get('freed_bytes', 0)}B"
                return res, {"processed_files": res.get("cleaned_count", 0), "total_files": res.get("eligible_count", 0), "message": msg}
            try:
                return self._core_jobs.submit("pt_cleanup", _runner)
            except core_jobs.JobConflictError as exc:
                raise HTTPException(409, str(exc)) from exc
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise HTTPException(503, f"提交后台清理任务失败：{exc}") from exc
        try:
            path_maps = getattr(self._settings, "path_maps", ()) or ()
            resolved_intent = "preview" if dry_run else ("manual" if (confirmed and clean_pids) else "auto")
            with self._writable_store() as store:
                return pt_cleanup.execute_cleanup(
                    store,
                    phase=phase,
                    dry_run=dry_run,
                    confirmed=confirmed,
                    intent=resolved_intent,
                    pipeline_ids=clean_pids if clean_pids else None,
                    path_maps=path_maps,
                    now=now_ms(),
                )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError, RuntimeError) as exc:
            raise HTTPException(503, f"执行清理失败：{exc}") from exc

    def read_pt_cleanup_runs(self, limit: PageSize = 30) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"total": 0, "items": []}
        try:
            return pt_cleanup.list_cleanup_runs(store, limit=limit)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取清理审计记录失败：{exc}") from exc

    def scan_pt_orphan_residuals(self) -> dict[str, Any]:
        store = self._collector.store if self._collector is not None else self._read_store()
        if store is None:
            return {
                "scanned_roots": [], "orphan_videos": [], "sidecar_dirs": [],
                "safe_video_count": 0, "safe_video_bytes": 0,
                "sidecar_dir_count": 0, "sidecar_bytes": 0, "real_115_writes": 0,
            }
        try:
            return pt_cleanup.scan_orphan_library_residuals(store)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"扫描整理目录存量残留失败：{exc}") from exc

    def clean_pt_orphan_residuals(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        video_paths = opts.get("video_paths") if isinstance(opts.get("video_paths"), list) else []
        dir_paths = opts.get("dir_paths") if isinstance(opts.get("dir_paths"), list) else []
        dry_run = opts.get("dry_run", True) is not False
        confirmed = opts.get("confirmed") is True
        try:
            with self._writable_store() as store:
                return pt_cleanup.clean_orphan_library_residuals(
                    store,
                    video_paths=video_paths,
                    dir_paths=dir_paths,
                    dry_run=dry_run,
                    confirmed=confirmed,
                    now=now_ms(),
                )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"清理整理目录存量残留失败：{exc}") from exc

    def read_pt_schedule_queue(self, status: str = "", page: Page = 1, page_size: PageSize = 30) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"total": 0, "page": page, "page_size": page_size, "total_pages": 0, "status_counts": {}, "items": [], "backpressure": {}, "chart_status": {}}
        try:
            return pt_scheduler.list_batch_queue(store, status=status, page=page, page_size=page_size)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取片单调度队列失败：{exc}") from exc

    def read_pt_schedule_discover(
        self,
        provider: str = "douban",
        media_type: str = "movie",
        sort: str = "score",
        min_rating: float = 0.0,
        genre: str = "",
        region: str = "",
        year: str = "",
        exclude_genres: str = pt_scheduler.DEFAULT_DISCOVER_EXCLUDE_GENRES,
        page: Page = 1,
        count: int = 60,
    ) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"provider": provider, "media_type": media_type, "total": 0, "items": [], "error": "插件数据库尚未初始化"}
        try:
            return pt_scheduler.discover_media(
                store,
                provider=provider,
                media_type=media_type,
                sort=sort,
                min_rating=min_rating,
                genre=genre,
                region=region,
                year=year,
                exclude_genres=exclude_genres,
                page=page,
                count=count,
            )
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"探索选片失败：{exc}") from exc

    def read_pt_schedule_charts(self) -> dict[str, Any]:
        store = self._read_store()
        if store is None:
            return {"auto_enabled": False, "interval_hours": 24, "enabled_sources": [], "charts": {}}
        try:
            return pt_scheduler.get_chart_import_status(store)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, f"读取榜单导入状态失败：{exc}") from exc

    def import_pt_schedule_items(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        source = str(opts.get("source") or "manual")
        items = opts.get("items") if isinstance(opts.get("items"), list) else None
        page = max(1, int(opts.get("page", 1) or 1))
        count = max(1, min(250, int(opts.get("count", 25) or 25)))
        async_mode = opts.get("async_mode") is True
        if async_mode:
            def _runner(report, _cancel):
                report("importing", {"message": f"正在后台拉取并去重片单 ({source})…"})
                with self._writable_store() as store:
                    res = pt_scheduler.import_batch_items(
                        store, source=source, items=items, page=page, count=count, now=now_ms(),
                    )
                msg = f"片单导入完成：新增入队 {res.get('imported', 0)}，已在115跳过 {res.get('skipped_in_library', 0)}，已在MP订阅跳过 {res.get('skipped_subscribed', 0)}"
                return res, {"processed_files": res.get("total_received", 0), "total_files": res.get("total_received", 0), "message": msg}
            try:
                return self._core_jobs.submit("pt_import", _runner)
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise HTTPException(503, f"提交后台导入任务失败：{exc}") from exc
        try:
            with self._writable_store() as store:
                return pt_scheduler.import_batch_items(
                    store, source=source, items=items, page=page, count=count, now=now_ms(),
                )
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"导入片单失败：{exc}") from exc

    def run_pt_schedule_tick(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        async_mode = opts.get("async_mode") is True
        if async_mode:
            def _runner(report, _cancel):
                report("scheduling", {"message": "正在后台执行背压感知分批订阅调度…"})
                with self._writable_store() as store:
                    res = pt_scheduler.run_scheduler_tick(store, now=now_ms())
                msg = (
                    f"调度已拦截：{'；'.join(res.get('reasons') or [])}"
                    if res.get("blocked")
                    else f"本轮调度完成：成功提交订阅 {res.get('submitted', 0)}，跳过 {res.get('skipped', 0)}，失败 {res.get('failed', 0)}"
                )
                return res, {"processed_files": res.get("submitted", 0), "total_files": res.get("submitted", 0), "message": msg}
            try:
                return self._core_jobs.submit("pt_schedule", _runner)
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise HTTPException(503, f"提交后台调度任务失败：{exc}") from exc
        try:
            with self._writable_store() as store:
                return pt_scheduler.run_scheduler_tick(store, now=now_ms())
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"执行片单调度失败：{exc}") from exc

    def toggle_pt_scheduler(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = body if isinstance(body, dict) else {}
        enabled = opts.get("schedule_enabled") if "schedule_enabled" in opts else None
        paused = opts.get("schedule_paused") if "schedule_paused" in opts else None
        try:
            with self._writable_store() as store:
                return pt_scheduler.toggle_scheduler(store, enabled=enabled, paused=paused)
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"切换调度状态失败：{exc}") from exc

    def remove_pt_schedule_item(self, item_id: int) -> dict[str, Any]:
        try:
            with self._writable_store() as store:
                return pt_scheduler.remove_batch_item(store, item_id)
        except (StoreError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, f"移除片单条目失败：{exc}") from exc
