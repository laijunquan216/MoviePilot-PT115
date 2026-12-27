"""单写入器后台采集，宿主事件只传递白名单投影。"""

from collections import deque
import inspect
from pathlib import PurePosixPath
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time

from .cloud_scan import CloudWorker
from .config import Settings
from .moviepilot import backfill, record, scoped
from . import pt_scheduler
from . import pt_cleanup
from . import pt_verifier
from . import pt_pipeline
from .pt_pipeline import load_pt_config, sync_pipeline_state
from .qb import poll as poll_qb
from .store import Store
from .upload import replay_pending, request_replay, scan


ReplayJob = tuple[PurePosixPath, int | None, int | None]


def now_ms() -> int:
    return int(time() * 1000)


class Collector:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self.queue: Queue[tuple[str, dict]] = Queue(maxsize=256)
        self.replay_jobs: Queue[ReplayJob] = Queue(maxsize=16)
        self._replay_guard = Lock()
        self._replay_waiting: set[PurePosixPath] = set()
        self.stopping = Event()
        self.dropped = Event()
        self.thread = Thread(target=self._run, name="PT115-collector", daemon=True)
        self.health = "starting"
        self.cloud: CloudWorker | None = None
        self._last_schedule_mono = 0.0
        self._last_auto_verify_mono: float | None = None
        self._auto_verify_failures: int = 0
        self._last_auto_verify_error: str = ""
        self._last_auto_cleanup_mono: float | None = None
        self._last_auto_cleanup_ms: int = 0
        self._retransfer_attempts: dict[str, tuple[int, float]] = {}
        self._last_chart_import_check_mono: float = 0.0

    def start(self) -> None:
        self.thread.start()

    def offer(self, item: tuple[str, dict]) -> None:
        if not self.stopping.is_set():
            try:
                self.queue.put_nowait(item)
            except Full:
                self.dropped.set()

    def offer_replay(self, location: PurePosixPath, start: int | None, end: int | None) -> bool:
        if self.stopping.is_set():
            return False
        with self._replay_guard:
            if location in self._replay_waiting or replay_pending(self.store, location):
                return False
            try:
                self.replay_jobs.put_nowait((location, start, end))
            except Full:
                return False
            self._replay_waiting.add(location)
        return True

    def stop(self) -> bool:
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=1)
        return not self.thread.is_alive()

    def _run(self) -> None:
        next_poll = monotonic()
        pending = None
        logs = deque()
        next_log = next_poll
        replay = None
        cloud_thread = None
        try:
            if self.cloud is not None:
                cloud_thread = Thread(target=self.cloud.run, name="PT115-cloud-index", daemon=True)
                cloud_thread.start()
            while not self.stopping.is_set():
                try:
                    if pending is None:
                        pending = self.queue.get(timeout=0.25)
                    key, row = pending
                    with self.store.write() as db:
                        if scoped(db, row, self.settings):
                            record(db, key, row, "event")
                    pending = None
                except Empty:
                    pass
                except (OSError, sqlite3.Error):
                    self.health = "storage_unavailable"
                    self.stopping.wait(1)
                    continue
                if monotonic() >= next_poll and not self.stopping.is_set():
                    self._poll()
                    next_poll = monotonic() + self.settings.poll_seconds
                    logs.extend(location for location in self.settings.active_logs if location not in logs)
                if self.stopping.is_set():
                    break
                try:
                    if replay is None:
                        replay = self.replay_jobs.get_nowait()
                    location, start, end = replay
                    request_replay(self.store, location, start, end, now_ms())
                    with self._replay_guard:
                        self._replay_waiting.discard(location)
                    if location not in logs:
                        logs.append(location)
                    replay = None
                except Empty:
                    pass
                except (OSError, sqlite3.Error):
                    self.health = "storage_unavailable"
                if logs and monotonic() >= next_log:
                    location = logs.popleft()
                    if self._scan_log(location):
                        logs.append(location)
                    next_log = monotonic() + 0.25
            self._flush(pending)
            self._flush_replays(replay)
        finally:
            self.stopping.set()
            if cloud_thread is not None and cloud_thread.ident is not None:
                cloud_thread.join()
            self.store.stop()

    def _flush(self, pending: tuple[str, dict] | None) -> None:
        events = [pending] if pending is not None else []
        while True:
            try:
                events.append(self.queue.get_nowait())
            except Empty:
                break
        if not events:
            return
        try:
            with self.store.write() as db:
                for key, row in events:
                    if scoped(db, row, self.settings):
                        record(db, key, row, "event")
        except (OSError, sqlite3.Error):
            self._gap("mp_events", "stop_flush_failed", now_ms())

    def _flush_replays(self, pending: ReplayJob | None) -> None:
        # Journal accepted commands before handing the writer to the next collector generation.
        jobs = [pending] if pending is not None else []
        while True:
            try:
                jobs.append(self.replay_jobs.get_nowait())
            except Empty:
                break
        for location, start, end in jobs:
            try:
                request_replay(self.store, location, start, end, now_ms())
            except (OSError, sqlite3.Error):
                self._gap(f"115:{location}", "log_replay_request_failed", now_ms())

    def _poll(self) -> None:
        now = now_ms()
        self.health = "observing"
        for kind in ("download", "transfer") if self.settings.downloaders and self.settings.history_enabled else ():
            try:
                backfill(self.store, kind, self.settings, now, self.stopping)
            except Exception:
                self.health = "source_unavailable"
                self._gap(f"mp_{kind}_history", "read_failed", now)
            if self.stopping.is_set():
                return
        include_all = False
        try:
            include_all = load_pt_config(self.store).observe_all_qb_torrents
        except (OSError, sqlite3.Error):
            include_all = False
        for downloader in self.settings.downloaders if self.settings.qb_enabled else ():
            if self.stopping.is_set():
                return
            try:
                if include_all and "include_all_torrents" in inspect.signature(poll_qb).parameters:
                    poll_qb(
                        self.store,
                        downloader,
                        self.settings,
                        now,
                        self.stopping,
                        include_all_torrents=True,
                    )
                else:
                    poll_qb(self.store, downloader, self.settings, now, self.stopping)
            except Exception:
                self.health = "source_unavailable"
                self._gap(f"qb:{downloader}", "read_failed", now)
        try:
            sync_pipeline_state(self.store, now=now)
        except (OSError, sqlite3.Error):
            pass
        # 自动检测同任务已有其他集成功整理/上传但个别集漏整理（nlink==1）的已下载文件，按冷却与次数上限触发 MP 原生补整理
        try:
            self._maybe_auto_retransfer_untransferred(now)
        except (OSError, sqlite3.Error, RuntimeError):
            pass
        # 后台同步后对账检查已标 TORRENT_CLEANED 但 qB/本地文件仍在的误标任务，只恢复状态绝不删除
        try:
            pt_cleanup.reconcile_false_cleaned_tasks(
                self.store, now=now, path_maps=self.settings.path_maps,
            )
        except (OSError, sqlite3.Error):
            pass
        # 新上传/待核验任务在后台自动串行 strict 核验并推进状态（失败/熔断自动指数退避，零删除）
        try:
            self._maybe_auto_verify_uploaded(now)
        except (OSError, sqlite3.Error, RuntimeError):
            self.health = "source_unavailable"
        # 榜单定时增量导入（按配置开关与周期小时数执行，默认关闭；进程内每 30 分钟检查一次是否到期）
        try:
            current_chart_mono = monotonic()
            if current_chart_mono - self._last_chart_import_check_mono >= 1800.0:
                self._last_chart_import_check_mono = current_chart_mono
                pt_scheduler.run_chart_auto_import_if_due(self.store, now=now)
        except (OSError, sqlite3.Error, RuntimeError):
            pass
        # 片单调度在用户明确开启后按采集轮次分批提交，默认关闭。每轮受磁盘、并发和预算背压保护。
        try:
            schedule_cfg = load_pt_config(self.store)
            if schedule_cfg.schedule_enabled and not schedule_cfg.schedule_paused:
                current = monotonic()
                if current - self._last_schedule_mono >= 60.0:
                    self._last_schedule_mono = current
                    pt_scheduler.run_scheduler_tick(self.store, now=now)
        except (OSError, sqlite3.Error, RuntimeError):
            self.health = "source_unavailable"
        try:
            self._maybe_run_auto_cleanup(now)
        except (OSError, sqlite3.Error, RuntimeError, PermissionError):
            self.health = "source_unavailable"

        if self.dropped.is_set():
            self.dropped.clear()
            self._gap("mp_events", "event_queue_full", now)

    def _maybe_auto_retransfer_untransferred(
        self,
        now: int,
        *,
        cooldown_seconds: float = 1800.0,
        max_attempts_per_file: int = 2,
        stale_seconds: int = 600,
        transfer_runner=None,
    ) -> dict[str, object]:
        """自动检测「已下载完成且同任务已有其他集整理/上传，但个别文件仍 nlink=1 未整理」的漏整理文件，
        在冷却期（30 分钟）与单文件最多 2 次保护下调用 MP 原生补整理，防止永久卡死。
        """
        current = monotonic()
        triggered = 0
        succeeded = 0
        failed = 0
        with self.store.read() as db:
            has_tbl = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pt_pipeline_tasks'"
            ).fetchone()
            if not has_tbl:
                return {"status": "empty", "triggered": 0, "succeeded": 0, "failed": 0}
            tasks = [
                dict(r)
                for r in db.execute(
                    """
                    SELECT t.*, tt.status AS qb_status
                    FROM pt_pipeline_tasks t
                    LEFT JOIN torrent_tasks tt ON tt.id = t.torrent_task_id
                    WHERE t.state IN ('DOWNLOADED', 'TRANSFERRED', 'UPLOADING', 'UPLOADED')
                    ORDER BY t.updated_at DESC
                    LIMIT 50
                    """
                ).fetchall()
            ]
            files_by_pid: dict[str, list[dict]] = {}
            if tasks:
                pids = [str(t["pipeline_id"]) for t in tasks]
                placeholders = ",".join("?" for _ in pids)
                for frow in db.execute(
                    f"SELECT * FROM pt_pipeline_files WHERE pipeline_id IN ({placeholders}) ORDER BY id ASC",
                    pids,
                ).fetchall():
                    files_by_pid.setdefault(str(frow["pipeline_id"]), []).append(dict(frow))

        for t in tasks:
            if self.stopping.is_set():
                break
            pid = str(t["pipeline_id"])
            files = files_by_pid.get(pid) or []
            has_sibling = any(
                bool(str(f.get("transfer_dest_path") or "").strip())
                or bool(str(f.get("cloud_path") or "").strip())
                or str(f.get("upload_status") or "").upper() == "SUCCESS"
                for f in files
            )
            if not has_sibling:
                continue
            untransferred = pt_pipeline._detect_untransferred_files(
                t, files, now_ms=now, stale_seconds=stale_seconds,
            )
            eligible_keys: list[str] = []
            for u in untransferred:
                if not u.get("exists") or u.get("nlink") != 1:
                    continue
                key = f"{pid}:{u['file_key']}"
                cnt, last_ts = self._retransfer_attempts.get(key, (0, 0.0))
                if cnt >= max_attempts_per_file:
                    continue
                if last_ts > 0 and (current - last_ts) < cooldown_seconds:
                    continue
                eligible_keys.append(u["file_key"])
                self._retransfer_attempts[key] = (cnt + 1, current)
            if not eligible_keys:
                continue
            res = pt_pipeline.retransfer_untransferred_files(
                self.store,
                pid,
                transfer_runner=transfer_runner,
                file_keys=eligible_keys,
                now=now,
            )
            triggered += int(res.get("triggered") or 0)
            succeeded += int(res.get("succeeded") or 0)
            failed += int(res.get("failed") or 0)
            if int(res.get("failed") or 0) > 0:
                self._gap("pt_retransfer", f"retransfer_failed:{pid[:24]}", now)
        return {
            "status": "ok" if failed == 0 else "partial_failed",
            "triggered": triggered,
            "succeeded": succeeded,
            "failed": failed,
        }

    def _maybe_auto_verify_uploaded(
        self,
        now: int,
        *,
        base_interval_seconds: float = 180.0,
        max_backoff_seconds: float = 1800.0,
        batch_limit: int = 10,
    ) -> dict[str, object]:
        """自动追片链路自洽：后台定期对新上传完成/超期/存量 local_fast 任务执行 strict 云端核验，
        自动推进状态到 VERIFIED 并回写账本；核验失败或熔断时记录可见 gap 并按指数退避自动重试。
        本路径严禁触发任何删除或清理动作。
        """
        backoff_mult = 2 ** min(self._auto_verify_failures, 3)
        interval_sec = min(max_backoff_seconds, max(30.0, float(base_interval_seconds)) * backoff_mult)
        current = monotonic()
        if self._last_auto_verify_mono is not None and (current - self._last_auto_verify_mono) < interval_sec:
            return {
                "status": "throttled",
                "failures": self._auto_verify_failures,
                "next_in_seconds": round(interval_sec - (current - self._last_auto_verify_mono), 2),
            }

        self._last_auto_verify_mono = current
        verify_res = pt_verifier.verify_pending_tasks(
            self.store,
            limit=max(1, int(batch_limit)),
            local_fast=False,
            cancel_event=self.stopping,
            now=now,
        )
        if verify_res.get("circuit_broken"):
            self._auto_verify_failures += 1
            reason = str(verify_res.get("circuit_reason") or "circuit_broken")
            self._last_auto_verify_error = reason
            self._gap("pt_verify", f"circuit_broken:{reason[:120]}", now)
            return {
                "status": "circuit_broken",
                "failures": self._auto_verify_failures,
                "error": reason,
                "verify": verify_res,
            }
        if int(verify_res.get("failed") or 0) > 0:
            self._auto_verify_failures += 1
            reason = f"verify_failed:{int(verify_res.get('failed') or 0)}"
            self._last_auto_verify_error = reason
            self._gap("pt_verify", reason, now)
            return {
                "status": "failed",
                "failures": self._auto_verify_failures,
                "error": reason,
                "verify": verify_res,
            }
        self._auto_verify_failures = 0
        self._last_auto_verify_error = ""
        return {
            "status": "ok",
            "failures": 0,
            "verify": verify_res,
        }

    def _maybe_run_auto_cleanup(self, now: int) -> dict[str, object]:
        """按 auto_cleanup_interval_minutes 节流执行自动清理：
        1) 仅当策略为 after_verified 或 after_seed+auto_cleanup_enabled 时触发；
        2) 清理前先对候选任务串行限速跑 strict 云端核验（local_fast=False，含超期 VERIFIED 与存量 local_fast）；
        3) 核验熔断或存在失败时本轮不执行清理；
        4) 自动清理完全由清理策略决定（已移除历史 cleanup_dry_run 全局拦截），不再绕过门禁。
        """
        cleanup_cfg = load_pt_config(self.store)
        # 显式区分预览/手动/自动：必须显式开启 auto_cleanup_enabled 且策略非 manual_only，
        # 且旧配置 cleanup_dry_run=True 在升级后默认暂停自动删除，待用户重新保存确认后才生效。
        if cleanup_cfg.cleanup_timing_policy == "manual_only" or not cleanup_cfg.auto_cleanup_enabled:
            return {"status": "skipped", "reason": "disabled"}
        if cleanup_cfg.cleanup_dry_run:
            return {"status": "skipped", "reason": "dry_run_guard"}

        interval_sec = max(5, int(cleanup_cfg.auto_cleanup_interval_minutes or 60)) * 60.0
        current = monotonic()
        if self._last_auto_cleanup_mono is not None and (current - self._last_auto_cleanup_mono) < interval_sec:
            return {
                "status": "throttled",
                "last_run_ms": self._last_auto_cleanup_ms,
                "next_in_seconds": round(interval_sec - (current - self._last_auto_cleanup_mono), 2),
            }

        self._last_auto_cleanup_mono = current
        self._last_auto_cleanup_ms = now

        verify_res = pt_verifier.verify_pending_tasks(
            self.store,
            local_fast=False,
            enable_ffprobe=bool(cleanup_cfg.require_ffprobe_for_cleanup),
            cancel_event=self.stopping,
            now=now,
        )
        if verify_res.get("circuit_broken") or int(verify_res.get("failed") or 0) > 0:
            return {
                "status": "aborted_verify",
                "verify": verify_res,
                "last_run_ms": self._last_auto_cleanup_ms,
            }

        # P0-E：显式收集本轮授权进入自动清理的任务 ID（仅本轮核验通过或可信缓存复用且通过 auto 门禁的项），
        # 空清单绝不扩大为全库扫描
        with self.store.read() as db:
            cand_rows = db.execute(
                """
                SELECT pipeline_id FROM pt_pipeline_tasks
                WHERE state IN ('VERIFIED', 'LOCAL_CLEANED', 'SEEDING')
                ORDER BY updated_at ASC
                """
            ).fetchall()
        authorized_ids: list[str] = []
        for row in cand_rows:
            pid = str(row["pipeline_id"])
            ev = pt_cleanup.evaluate_cleanup_gates(
                self.store, pid, cleanup_cfg, phase="full", intent="auto", now=now,
            )
            if ev.get("eligible"):
                authorized_ids.append(pid)

        if not authorized_ids:
            return {
                "status": "executed",
                "verify": verify_res,
                "cleanup": {
                    "mode": "live",
                    "phase": "full",
                    "intent": "auto",
                    "eligible_count": 0,
                    "cleaned_count": 0,
                    "blocked_count": len(cand_rows),
                    "logical_bytes": 0,
                    "freed_bytes": 0,
                    "items": [],
                    "real_115_writes": 0,
                },
                "last_run_ms": self._last_auto_cleanup_ms,
            }

        cleanup_res = pt_cleanup.execute_cleanup(
            self.store,
            phase="full",
            dry_run=False,
            allow_auto=True,
            intent="auto",
            pipeline_ids=authorized_ids,
            cancel_event=self.stopping,
            now=now,
        )
        return {
            "status": "executed",
            "verify": verify_res,
            "cleanup": cleanup_res,
            "last_run_ms": self._last_auto_cleanup_ms,
        }

    def _scan_log(self, location: PurePosixPath) -> bool:
        try:
            return scan(self.store, location, self.settings, now_ms(), self.stopping)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.health = "source_unavailable"
            reason = {
                FileNotFoundError: "log_missing", PermissionError: "log_permission_denied",
                sqlite3.Error: "log_database_error", ValueError: "log_state_error",
            }
            with_reason = next((name for cls, name in reason.items() if isinstance(error, cls)), "log_read_error")
            self._gap(f"115:{location}", with_reason, now_ms())
            return False

    def _gap(self, source: str, reason: str, now: int) -> None:
        try:
            with self.store.write() as db:
                Store.gap(db, source, reason, now)
        except (OSError, sqlite3.Error):
            self.health = "storage_unavailable"
