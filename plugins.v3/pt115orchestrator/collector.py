"""单写入器后台采集，宿主事件只传递白名单投影。"""

from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Thread
from time import monotonic, time

from .cloud_scan import CloudWorker
from .config import Settings
from .moviepilot import backfill, record, scoped
from .qb import poll as poll_qb
from .store import Store
from .upload import scan


def now_ms() -> int:
    return int(time() * 1000)


class Collector:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self.queue: Queue[tuple[str, dict]] = Queue(maxsize=256)
        self.stopping = Event()
        self.dropped = Event()
        self.thread = Thread(target=self._run, name="PT115-collector", daemon=True)
        self.health = "starting"
        self.cloud: CloudWorker | None = None

    def start(self) -> None:
        self.thread.start()

    def offer(self, item: tuple[str, dict]) -> None:
        if not self.stopping.is_set():
            try:
                self.queue.put_nowait(item)
            except Full:
                self.dropped.set()

    def stop(self) -> bool:
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=1)
        return not self.thread.is_alive()

    def _run(self) -> None:
        next_poll = monotonic()
        pending = None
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
            self._flush(pending)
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

    def _poll(self) -> None:
        now = now_ms()
        self.health = "observing"
        for kind in ("download", "transfer") if self.settings.history_enabled and self.settings.downloaders else ():
            try:
                backfill(self.store, kind, self.settings, now, self.stopping)
            except Exception:
                self.health = "source_unavailable"
                self._gap(f"mp_{kind}_history", "read_failed", now)
            if self.stopping.is_set():
                return
        for downloader in self.settings.downloaders if self.settings.qb_enabled else ():
            if self.stopping.is_set():
                return
            try:
                poll_qb(self.store, downloader, self.settings, now, self.stopping)
            except Exception:
                self.health = "source_unavailable"
                self._gap(f"qb:{downloader}", "read_failed", now)
        for location in self.settings.upload_logs if self.settings.upload_enabled else ():
            if self.stopping.is_set():
                return
            try:
                scan(self.store, location, self.settings, now, self.stopping)
            except (OSError, sqlite3.Error, ValueError):
                self.health = "source_unavailable"
                self._gap(f"115:{location}", "read_failed", now)
        if self.dropped.is_set():
            self.dropped.clear()
            self._gap("mp_events", "event_queue_full", now)

    def _gap(self, source: str, reason: str, now: int) -> None:
        try:
            with self.store.write() as db:
                Store.gap(db, source, reason, now)
        except (OSError, sqlite3.Error):
            self.health = "storage_unavailable"
