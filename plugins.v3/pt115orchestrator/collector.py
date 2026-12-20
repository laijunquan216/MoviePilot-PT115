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
from . import pt_cleanup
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
        self._last_auto_cleanup_mono = 0.0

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
        try:
            pt_cfg = load_pt_config(self.store)
            if pt_cfg.auto_cleanup_enabled:
                interval_sec = max(300.0, float(pt_cfg.auto_cleanup_interval_minutes) * 60.0)
                if monotonic() - self._last_auto_cleanup_mono >= interval_sec:
                    self._last_auto_cleanup_mono = monotonic()
                    res = pt_cleanup.execute_cleanup(
                        self.store, phase="full", dry_run=False, allow_auto=True, now=now,
                    )
                    if res.get("cleaned_count", 0) > 0:
                        self._notify_auto_cleanup(res)
        except Exception:
            pass

    @staticmethod
    def _notify_auto_cleanup(res: dict) -> None:
        try:
            from app.chain import ChainBase  # type: ignore
            from app.schemas.types import NotificationType  # type: ignore

            freed_gb = round(int(res.get("freed_bytes") or 0) / (1024 ** 3), 2)
            ChainBase().post_message(
                mtype=NotificationType.Plugin,
                title="PT115 定时自动空间清理完成",
                text=f"本次自动彻底清理 {res.get('cleaned_count', 0)} 个达标种子，释放本地磁盘空间约 {freed_gb} GB。",
            )
        except Exception:
            pass
        if self.dropped.is_set():
            self.dropped.clear()
            self._gap("mp_events", "event_queue_full", now)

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
