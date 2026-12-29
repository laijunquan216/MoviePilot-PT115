"""PT115 实例数据库、事务和采集所有权。"""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock, RLock, local
from time import sleep
from .cloud_schema import SCHEMA_V5, SCHEMA_V6, SCHEMA_V7
from .package_schema import SCHEMA_V8, SCHEMA_V9, SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, SCHEMA_V14, SCHEMA_V15, SCHEMA_V16, SCHEMA_V17, SCHEMA_V18, SCHEMA_V19, SCHEMA_V20, SCHEMA_V21, SCHEMA_V22, SCHEMA_V23, SCHEMA_V24, SCHEMA_V25, SCHEMA_V26, SCHEMA_V27, SCHEMA_V28, SCHEMA_V29, SCHEMA_V30
from .pt_schema import SCHEMA_V31, SCHEMA_V32, SCHEMA_V33


SCHEMA_V1 = (
    """
    CREATE TABLE source_streams (
        name TEXT PRIMARY KEY,
        cursor TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE source_gaps (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        reason TEXT NOT NULL,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        resolved_at INTEGER
    )
    """,
    "CREATE UNIQUE INDEX one_open_gap ON source_gaps (source, reason) WHERE resolved_at IS NULL",
    """
    CREATE TABLE evidence (
        source TEXT NOT NULL,
        event_key TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY (source, event_key)
    ) WITHOUT ROWID
    """,
)
SCHEMA_V2 = (
    """
    CREATE TABLE mp_observations (
        kind TEXT NOT NULL CHECK(kind IN ('download', 'transfer')),
        record_key TEXT NOT NULL,
        first_observed INTEGER NOT NULL,
        history_id INTEGER,
        downloader TEXT,
        info_hash TEXT,
        occurred_at INTEGER,
        media_source TEXT,
        media_id TEXT,
        media_type TEXT,
        title TEXT,
        year TEXT,
        action TEXT,
        site_id INTEGER,
        site_name TEXT,
        torrent_name TEXT,
        search_size INTEGER,
        multiplier_ppm INTEGER,
        promotion_expires INTEGER,
        src TEXT,
        dest TEXT,
        success INTEGER,
        PRIMARY KEY (kind, record_key)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX mp_by_task ON mp_observations(downloader, info_hash, kind)",
    "CREATE INDEX mp_by_source ON mp_observations(src, kind)",
)
SCHEMA_V3 = (
    """
    CREATE TABLE torrent_tasks (
        id INTEGER PRIMARY KEY,
        downloader TEXT NOT NULL,
        info_hash TEXT NOT NULL,
        generation INTEGER NOT NULL,
        title TEXT,
        status TEXT NOT NULL,
        last_seen INTEGER NOT NULL,
        missing_count INTEGER NOT NULL DEFAULT 0,
        added_at INTEGER,
        completed_at INTEGER,
        first_active INTEGER,
        first_complete INTEGER,
        UNIQUE (downloader, info_hash, generation)
    )
    """,
    """
    CREATE TABLE task_files (
        task_id INTEGER NOT NULL REFERENCES torrent_tasks(id),
        file_key TEXT NOT NULL,
        revision INTEGER NOT NULL,
        name TEXT NOT NULL,
        full_path TEXT,
        size INTEGER,
        selected INTEGER,
        complete INTEGER,
        PRIMARY KEY (task_id, file_key, revision)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX task_files_by_path ON task_files(full_path)",
    """
    CREATE TABLE download_samples (
        id INTEGER PRIMARY KEY,
        task_id INTEGER NOT NULL REFERENCES torrent_tasks(id),
        observed_at INTEGER NOT NULL,
        revision INTEGER NOT NULL,
        manifest TEXT,
        status TEXT NOT NULL,
        total_bytes INTEGER,
        selected_bytes INTEGER,
        completed_bytes INTEGER,
        downloaded_bytes INTEGER
    )
    """,
    "CREATE INDEX downloads_by_task ON download_samples(task_id, id)",
    """
    CREATE TABLE pt_usage (
        sample_id INTEGER PRIMARY KEY REFERENCES download_samples(id),
        site_name TEXT,
        counted_bytes INTEGER,
        multiplier_ppm INTEGER,
        estimated_bytes INTEGER,
        estimated_remainder INTEGER,
        attribution TEXT NOT NULL,
        actual_billed_bytes INTEGER CHECK(actual_billed_bytes IS NULL)
    )
    """,
)
SCHEMA_V4 = (
    """
    CREATE TABLE upload_events (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        stream TEXT NOT NULL,
        byte_start INTEGER NOT NULL,
        byte_end INTEGER NOT NULL,
        occurred_at INTEGER,
        observed_at INTEGER NOT NULL,
        kind TEXT NOT NULL,
        scope TEXT,
        driver TEXT,
        src TEXT,
        dest TEXT,
        name TEXT,
        task_id INTEGER REFERENCES torrent_tasks(id),
        file_key TEXT,
        revision INTEGER,
        UNIQUE (stream, byte_start)
    )
    """,
    "CREATE INDEX upload_events_scope ON upload_events(source, scope, occurred_at)",
    """
    CREATE TABLE upload_attempts (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        scope TEXT,
        src TEXT,
        dest TEXT,
        driver TEXT,
        started_at INTEGER,
        ended_at INTEGER,
        result TEXT NOT NULL,
        mode TEXT NOT NULL,
        start_event_id INTEGER REFERENCES upload_events(id),
        result_event_id INTEGER REFERENCES upload_events(id),
        task_id INTEGER REFERENCES torrent_tasks(id),
        file_key TEXT,
        revision INTEGER
    )
    """,
    "CREATE INDEX upload_attempt_scope ON upload_attempts(source, scope, src)",
    "CREATE INDEX upload_attempt_file ON upload_attempts(task_id, file_key, revision, id)",
)
MIGRATIONS = (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_V9, SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, SCHEMA_V14, SCHEMA_V15, SCHEMA_V16, SCHEMA_V17, SCHEMA_V18, SCHEMA_V19, SCHEMA_V20, SCHEMA_V21, SCHEMA_V22, SCHEMA_V23, SCHEMA_V24, SCHEMA_V25, SCHEMA_V26, SCHEMA_V27, SCHEMA_V28, SCHEMA_V29, SCHEMA_V30, SCHEMA_V31, SCHEMA_V32, SCHEMA_V33)


class StoreError(RuntimeError):
    """可对管理员报告的存储故障。"""


class Store:
    _PATH_LOCKS_GUARD = RLock()
    _PATH_WRITE_LOCKS: dict[Path, RLock] = {}

    @classmethod
    def _write_lock_for(cls, path: Path) -> RLock:
        resolved = path.resolve()
        with cls._PATH_LOCKS_GUARD:
            lock = cls._PATH_WRITE_LOCKS.get(resolved)
            if lock is None:
                lock = RLock()
                cls._PATH_WRITE_LOCKS[resolved] = lock
            return lock

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock_fd: int | None = None
        self._session: object | None = None
        self._write_lock = self._write_lock_for(path)
        self._pool_lock = Lock()
        self._pooled_conns: set[sqlite3.Connection] = set()
        self._conn_epoch = 0
        self._local = local()

    def _close_all_pooled_conns(self) -> None:
        pool_lock = getattr(self, "_pool_lock", None)
        pooled = getattr(self, "_pooled_conns", None)
        if pool_lock is None or pooled is None:
            return
        with pool_lock:
            self._conn_epoch += 1
            conns = list(pooled)
            pooled.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self._close_all_pooled_conns()
        except Exception:
            pass

    def start(self) -> None:
        if self._lock_fd is not None:
            return
        lock = self.path.with_suffix(".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StoreError("同一插件数据库已有活动写入器") from exc
            db_fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(db_fd)
            with closing(self._connect()) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if 0 < version < len(MIGRATIONS):
                    self._backup(db, version)
                self._migrate(db)
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise StoreError("插件数据库所在卷未能启用 WAL")
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd
        self._session = object()
        with self._pool_lock:
            self._conn_epoch += 1

    def stop(self) -> None:
        self._close_all_pooled_conns()
        if self._lock_fd is not None:
            self._session = None
            os.close(self._lock_fd)
            self._lock_fd = None

    @contextmanager
    def guard_session(self) -> Iterator[Callable[[], None]]:
        """只允许同一次启动内完成查询，文件描述符可能在重启后复用。"""
        session = self._session
        if session is None:
            raise PermissionError("存储已停止或重启")

        def check_session() -> None:
            if self._session is not session:
                raise PermissionError("存储已停止或重启")

        yield check_session
        check_session()

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        uri = f"{self.path.absolute().as_uri()}?mode={'ro' if read_only else 'rw'}"
        # 连接仍按线程隔离复用（threading.local），check_same_thread=False 仅允许主线程 stop() 安全关闭工作线程遗留连接
        db = sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA cache_size=-16000")
            db.execute("PRAGMA temp_store=MEMORY")
            if not read_only:
                # WAL 模式下 synchronous=NORMAL 为 SQLite 官方推荐配置，防损库且大幅降低每事务 fsync 抖动
                db.execute("PRAGMA synchronous=NORMAL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def _pooled_connection(self, *, read_only: bool) -> Iterator[sqlite3.Connection]:
        """线程内长连接复用：已启动的 Store 按线程缓存 rw/ro 连接（stop() 统一关闭）；
        未启动的临时只读 Store 或同线程嵌套调用回退到独立短连接，避免事务冲突与句柄泄漏。
        """
        if self._lock_fd is None:
            with closing(self._connect(read_only=read_only)) as db:
                yield db
            return
        attr_conn = "ro_conn" if read_only else "rw_conn"
        attr_epoch = "ro_epoch" if read_only else "rw_epoch"
        attr_busy = "ro_busy" if read_only else "rw_busy"
        if getattr(self._local, attr_busy, False):
            with closing(self._connect(read_only=read_only)) as db:
                yield db
            return

        epoch = self._conn_epoch
        conn = getattr(self._local, attr_conn, None)
        conn_epoch = getattr(self._local, attr_epoch, -1)
        if conn is None or conn_epoch != epoch:
            conn = self._connect(read_only=read_only)
            with self._pool_lock:
                if self._conn_epoch == epoch:
                    self._pooled_conns.add(conn)
                    setattr(self._local, attr_conn, conn)
                    setattr(self._local, attr_epoch, epoch)
                else:
                    # 并发 stop() 期间回退为短连接
                    with closing(conn):
                        yield conn
                    return

        setattr(self._local, attr_busy, True)
        broken = False
        try:
            yield conn
        except sqlite3.ProgrammingError:
            broken = True
            raise
        finally:
            setattr(self._local, attr_busy, False)
            if broken:
                setattr(self._local, attr_conn, None)
                with self._pool_lock:
                    self._pooled_conns.discard(conn)
                try:
                    conn.close()
                except Exception:
                    pass

    def _backup(self, source: sqlite3.Connection, version: int) -> None:
        target = self.path.with_name(f"{self.path.stem}.pre-v{version}.sqlite3")
        with NamedTemporaryFile(dir=self.path.parent, prefix=".pt115-backup-", delete=False) as file:
            staging = Path(file.name)
        try:
            with closing(sqlite3.connect(staging)) as copied:
                source.backup(copied)
                if copied.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise StoreError("迁移前备份未通过完整性检查")
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        db.execute("BEGIN IMMEDIATE")
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise StoreError("数据库版本高于当前插件支持版本")
            for number, statements in enumerate(MIGRATIONS[version:], start=version + 1):
                for statement in statements:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={number}")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise StoreError("插件数据库包含无效关联")
            db.commit()
        except BaseException:
            db.rollback()
            raise

    @staticmethod
    def _is_transient_lock_error(exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        text = str(exc).lower()
        return "locked" in text or "busy" in text

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        if self._lock_fd is None:
            raise StoreError("插件数据库写入器未启用")
        with self._write_lock:
            with self._pooled_connection(read_only=False) as db:
                for attempt in range(5):
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if not self._is_transient_lock_error(exc) or attempt >= 4:
                            raise
                        sleep(0.1 * (2 ** attempt))
                try:
                    yield db
                    if db.in_transaction:
                        db.commit()
                except BaseException:
                    if db.in_transaction:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                    raise

    @contextmanager
    def watch_changes(self) -> Iterator[sqlite3.Connection]:
        """跨业务读连接关闭观察 data_version，不持有读事务。"""
        with closing(self._connect(read_only=True)) as db:
            yield db

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._pooled_connection(read_only=True) as db:
            db.execute("BEGIN")
            try:
                yield db
            finally:
                if db.in_transaction:
                    try:
                        db.rollback()
                    except Exception:
                        pass

    @staticmethod
    def evidence(db: sqlite3.Connection, source: str, key: str, observed_at: int,
                 body: dict) -> bool:
        result = db.execute(
            "INSERT INTO evidence VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (source, key, observed_at, json.dumps(body, ensure_ascii=False, sort_keys=True)),
        )
        return result.rowcount == 1

    @staticmethod
    def cursor(db: sqlite3.Connection, source: str, value: str, observed_at: int) -> None:
        db.execute(
            """
            INSERT INTO source_streams VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET cursor=excluded.cursor, updated_at=excluded.updated_at
            """,
            (source, value, observed_at),
        )

    @staticmethod
    def gap(db: sqlite3.Connection, source: str, reason: str, now: int) -> None:
        db.execute(
            """
            INSERT INTO source_gaps(source, reason, first_seen, last_seen) VALUES (?, ?, ?, ?)
            ON CONFLICT(source, reason) WHERE resolved_at IS NULL
            DO UPDATE SET last_seen=excluded.last_seen
            """, (source, reason, now, now),
        )
