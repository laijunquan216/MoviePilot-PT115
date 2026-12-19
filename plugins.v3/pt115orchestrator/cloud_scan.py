"""有界的后台目录扫描。远端 I/O 永远不在数据库事务内。"""

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import sqlite3
from threading import Event, Lock
from time import monotonic, time

from .cloud_index import Item, Root, identifier, observe
from .cloud_verify import link_upload, parse_origin, review_strms
from .config import _integer, absolute_path
from .store import Store


MAX_ACTIVE = 16
MAX_DIRECTORIES = 100_000
PAGE_SIZE = 200
RETRY_DELAYS = (2_000, 10_000, 60_000)


def now_ms() -> int:
    return int(time() * 1000)


@dataclass(frozen=True)
class CloudSettings:
    enabled: bool = False
    roots: tuple[Root, ...] = ()
    roots_json: str = ""
    strm_origin: str = ""
    strm_probe: bool = False
    strm_redirects: tuple[str, ...] = ()
    native: bool = False
    native_rpm: int = 12

    @classmethod
    def load(cls, config: dict | None) -> "CloudSettings":
        if config is not None and not isinstance(config, dict):
            raise ValueError("插件配置必须是结构化对象")
        raw = config or {}
        enabled = raw.get("cloud_enabled", False)
        roots_json = raw.get("cloud_roots_json", "")
        if type(enabled) is not bool or not isinstance(roots_json, str) or len(roots_json) > 16384:
            raise ValueError("无效的云端索引配置")
        try:
            rows = json.loads(roots_json) if roots_json.strip() else []
        except (ValueError, RecursionError) as exc:
            raise ValueError("云端索引根需要 JSON 数组") from exc
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError("每个实例最多配置 32 个云端索引根")
        roots = tuple(Root.load(row) for row in rows)
        if enabled and not roots:
            raise ValueError("启用云端索引前须指定索引根")
        identities = {}
        for root in roots:
            key = (root.storage, root.provider_id, root.role)
            if key in identities:
                raise ValueError("索引根重复")
            identities[key] = root.path
            for other in roots:
                if root.storage != other.storage:
                    continue
                if root.provider_id == other.provider_id and root.path != other.path:
                    raise ValueError("同一目录 ID 不能配置不同路径")
                if {root.role, other.role} == {"library", "package"}:
                    left, right = PurePosixPath(root.path), PurePosixPath(other.path)
                    if left.is_relative_to(right) or right.is_relative_to(left):
                        raise ValueError("正式媒体库与资源包目录不能重叠")
        origin = raw.get("cloud_strm_origin", "")
        if not isinstance(origin, str) or len(origin) > 1024:
            raise ValueError("无效的 STRM 跳转源站")
        probe = raw.get("cloud_strm_probe", False)
        redirect_text = raw.get("cloud_strm_redirects", "")
        if type(probe) is not bool or not isinstance(redirect_text, str) or len(redirect_text) > 2048:
            raise ValueError("STRM 网络校验配置无效")
        redirects = tuple(dict.fromkeys(parse_origin(line.strip()) for line in redirect_text.splitlines()
                                        if line.strip()))
        if len(redirects) > 8 or any(not item.startswith("https://") for item in redirects):
            raise ValueError("最多配置八个 HTTPS 跳转源站")
        parsed = parse_origin(origin.strip())
        if probe and (not parsed or not redirects):
            raise ValueError("网络校验须明确配置助手源站与 HTTPS 跳转白名单")
        native = raw.get("cloud_native", False)
        if type(native) is not bool:
            raise ValueError("增强索引开关无效")
        rpm = _integer(raw.get("cloud_native_rpm", 12), "115 增强索引每分钟请求数", 3, 30)
        return cls(enabled, roots, roots_json, parsed, probe, redirects, native, rpm)


@dataclass(frozen=True)
class NativeReceipt:
    offset: int
    limit: int
    total: int
    terminal: bool


@dataclass(frozen=True)
class Page:
    items: tuple[Item, ...]
    next_cursor: str | None
    snapshot: str | None
    expected: int | None
    authoritative: bool
    verified_account: str | None = None
    native: NativeReceipt | None = None
    native_calls: int = 0


class CoverageError(ValueError):
    def __init__(self, code: str, retry: bool = False, native_calls: int = 0):
        super().__init__(code)
        self.code = code
        self.retry = retry
        self.native_calls = native_calls


def enqueue(db: sqlite3.Connection, root_id: int, target_id: str | None, mode: str, now: int) -> int:
    if mode not in ("incremental", "rescan"):
        raise ValueError("扫描模式无效")
    root = db.execute("SELECT * FROM cloud_roots WHERE id=? AND active=1", (root_id,)).fetchone()
    if root is None:
        raise ValueError("索引根未配置或已停用")
    provider_id, path = root["provider_id"], root["path"]
    if target_id is not None and target_id != provider_id:
        provider_id = identifier(target_id)
        row = db.execute("""
            SELECT p.path FROM cloud_objects o JOIN cloud_paths p ON p.object_id=o.id
            JOIN cloud_memberships m ON m.object_id=o.id
            WHERE o.scope_id=? AND o.provider_id=? AND o.kind='dir' AND p.until IS NULL AND m.root_id=?
        """, (root["scope_id"], provider_id, root_id)).fetchone()
        if row is None or not absolute_path(row["path"]).is_relative_to(absolute_path(path)):
            raise ValueError("子目录不在已授权索引根内")
        path = row["path"]
    pending = db.execute("""
        SELECT id FROM cloud_scans WHERE root_id=? AND target_id=? AND state IN ('queued','running')
    """, (root_id, provider_id)).fetchone()
    if pending:
        if db.execute("SELECT 1 FROM pkg_snapshot WHERE scan_id=?", (pending[0],)).fetchone():
            raise ValueError("目标已由资源包任务占用")
        return pending[0]
    if db.execute("SELECT count(*) FROM cloud_scans WHERE state IN ('queued','running')").fetchone()[0] >= MAX_ACTIVE:
        raise ValueError("扫描队列已满")
    # 只有完整扫过同一路径的旧目录才可作为增量扫描的参考；读取仍须以当前证据为准。
    scan = db.execute("""
        INSERT INTO cloud_scans(root_id,target_id,target_path,mode,state,requested_at,updated_at)
        VALUES (?,?,?,?,'queued',?,?) RETURNING id
    """, (root_id, provider_id, path, mode, now, now)).fetchone()[0]
    db.execute("""
        INSERT INTO cloud_scan_dirs(scan_id,provider_id,path,state) VALUES (?,?,?,'queued')
    """, (scan, provider_id, path))
    return scan


def set_scan_paused(db: sqlite3.Connection, scan_id: int, paused: bool, now: int) -> bool:
    """在事务内切换扫描暂停状态，仅作用于排队或运行中的任务。"""
    return bool(db.execute(
        "UPDATE cloud_scans SET paused=?,updated_at=? WHERE id=? AND state IN ('queued','running')",
        (int(bool(paused)), int(now), int(scan_id)),
    ).rowcount)


def _finish(db: sqlite3.Connection, scan_id: int, now: int, *, package_digest: str | None = None) -> None:
    if db.execute("SELECT 1 FROM cloud_scan_dirs WHERE scan_id=? AND state='queued' LIMIT 1", (scan_id,)).fetchone():
        return
    incomplete = db.execute("""
        SELECT problem FROM cloud_scan_dirs WHERE scan_id=? AND state='partial'
        ORDER BY provider_id LIMIT 1
    """, (scan_id,)).fetchone()
    db.execute("UPDATE cloud_scans SET state=?,updated_at=?,problem=? WHERE id=?",
               ("partial" if incomplete else "complete", now, incomplete[0] if incomplete else None, scan_id))
    scan = db.execute("""
        SELECT s.*,r.scope_id,n.scope_id AS native,COALESCE(a.invalidated,0) AS invalidated
        FROM cloud_scans s JOIN cloud_roots r ON r.id=s.root_id
        LEFT JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
        LEFT JOIN cloud_scope_accounts a ON a.scope_id=r.scope_id WHERE s.id=?
    """, (scan_id,)).fetchone()
    if scan["native"] is not None and not incomplete and not scan["invalidated"]:
        previous = db.execute("""
            SELECT c.id,old.digest FROM cloud_scans c
            LEFT JOIN pkg_snapshot old ON old.scan_id=c.id
            LEFT JOIN pkg_snapshot cur ON cur.scan_id=?
            WHERE c.root_id=? AND c.target_id=? AND c.target_path=?
              AND c.id<? AND c.coverage_level>=2 AND c.state='complete'
              AND old.grant_id IS cur.grant_id AND old.position_id IS cur.position_id
              AND old.digest_version IS cur.digest_version
            ORDER BY c.id DESC LIMIT 1
        """, (scan_id, scan["root_id"], scan["target_id"], scan["target_path"], scan_id)).fetchone()
        level = 2
        if previous and previous["digest"] == package_digest:
            directories = """
                SELECT directory_id,page_offset,page_limit,total,entry_count,terminal,content_hash
                FROM cloud_native_pages WHERE scan_id=?
            """
            same = not any(db.execute(f"SELECT 1 FROM ({directories} EXCEPT {directories}) LIMIT 1",
                                      (a, b)).fetchone()
                           for a, b in ((scan_id, previous[0]), (previous[0], scan_id)))
            if same:
                level = 3
        db.execute("UPDATE cloud_scans SET coverage_level=? WHERE id=?", (level, scan_id))
    db.execute("DELETE FROM cloud_scan_entries WHERE scan_id=?", (scan_id,))


def _accept(db: sqlite3.Connection, job: sqlite3.Row, page: Page, now: int) -> None:
    record_page(db, job, page, now)
    _finish(db, job["scan_id"], now)


def page_hash(page: Page) -> str:
    return hashlib.sha256(json.dumps([vars(item) for item in page.items], sort_keys=True).encode()).hexdigest()


def record_page(db: sqlite3.Connection, job: sqlite3.Row, page: Page, now: int, *,
                member: Callable[[Item, int, int], None] | None = None) -> None:
    """提交一页索引证据。包扫描由调用方冻结成员并在核对完整性后单独结束。"""
    scan_id, directory = job["scan_id"], job["provider_id"]
    cursor = page.next_cursor
    if len(page.items) > PAGE_SIZE or cursor is not None and (not cursor or len(cursor) > 256):
        raise CoverageError("invalid_page")
    if page.expected is not None and (type(page.expected) is not int or page.expected < 0):
        raise CoverageError("invalid_page_total")
    if page.snapshot is not None and (not page.snapshot or len(page.snapshot) > 256):
        raise CoverageError("invalid_snapshot")
    native = page.native
    if job["native"] is not None and native is None:
        raise CoverageError("native_receipt_required")
    if native is not None:
        if (job["native"] is None or page.verified_account is None
                or native.limit != PAGE_SIZE or native.offset != job["observed"]
                or native.total != page.expected or native.total < native.offset
                or len(page.items) != min(native.limit, native.total - native.offset)
                or native.terminal != (native.offset + len(page.items) == native.total)
                or cursor != (None if native.terminal else str(native.offset + len(page.items)))):
            raise CoverageError("native_receipt_invalid")
    snapshot_key = f"{int(page.authoritative)}:{page.snapshot}" if page.snapshot is not None else None
    if job["cursor"] is not None and (snapshot_key != job["snapshot"] or page.expected != job["expected"]):
        raise CoverageError("snapshot_changed")
    # Only a vetted reader may attest a stable provider account identifier.
    claim = db.execute("SELECT account_fingerprint FROM cloud_scope_accounts WHERE scope_id=?",
                       (job["scope_id"],)).fetchone()
    if page.verified_account is not None:
        try:
            account = identifier(page.verified_account)
        except ValueError as exc:
            raise CoverageError("provider_account_unverified") from exc
        fingerprint = hashlib.sha256(f"u115:account:{account}".encode()).hexdigest()
        if claim and claim[0] != fingerprint:
            raise CoverageError("provider_account_changed")
        if not claim and db.execute("SELECT 1 FROM cloud_objects WHERE scope_id=? LIMIT 1",
                                    (job["scope_id"],)).fetchone():
            raise CoverageError("historical_account_unconfirmed")
        db.execute("""
            INSERT INTO cloud_scope_accounts(scope_id,account_fingerprint,verified_at) VALUES (?,?,?)
            ON CONFLICT(scope_id) DO UPDATE SET verified_at=excluded.verified_at,invalidated=0
        """, (job["scope_id"], fingerprint, now))
    elif claim:
        raise CoverageError("provider_account_unverified")

    seen = job["observed"]
    files = job["files"]
    bytes_known = int(job["bytes_known"] or 0)
    unknown_sizes = job["unknown_sizes"]
    # Preserve the unknown prefix of resumed jobs created by V5.
    if job["cursor"] is None:
        files, unknown_sizes = 0, 0
    new_directories = set()
    for raw in page.items:
        try:
            item = raw.normalized(directory, job["path"])
        except (ValueError, TypeError) as exc:
            raise CoverageError("invalid_item") from exc
        if item.provider_id == directory:
            raise CoverageError("directory_cycle")
        prior = db.execute("""
            SELECT p.path FROM cloud_scan_entries e
            JOIN cloud_scans s ON s.id=e.scan_id JOIN cloud_roots r ON r.id=s.root_id
            JOIN cloud_objects o ON o.scope_id=r.scope_id AND o.provider_id=e.provider_id
            JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
            WHERE e.scan_id=? AND e.directory_id=? AND e.provider_id=?
        """, (scan_id, directory, item.provider_id)).fetchone()
        if native is not None and db.execute(
            "SELECT 1 FROM cloud_scan_entries WHERE scan_id=? AND provider_id=?", (scan_id, item.provider_id),
        ).fetchone():
            raise CoverageError("native_duplicate_entry")
        if prior:
            if prior["path"] != item.path:
                raise CoverageError("conflicting_page_entry")
            continue
        try:
            object_id, revision = observe(db, job, item, now)
            if member is None:
                link_upload(db, job, revision, item, now)
        except ValueError as exc:
            raise CoverageError("conflicting_object_identity") from exc
        if member is not None:
            member(item, object_id, revision)
        db.execute("INSERT INTO cloud_scan_entries VALUES (?,?,?)", (scan_id, directory, item.provider_id))
        seen += 1
        if item.kind == "file" and files is not None:
            files += 1
            bytes_known += item.size or 0
            unknown_sizes += item.size is None
        if item.kind == "dir":
            prior_dir = db.execute("SELECT path FROM cloud_scan_dirs WHERE scan_id=? AND provider_id=?",
                                   (scan_id, item.provider_id)).fetchone()
            if prior_dir and prior_dir["path"] != item.path:
                raise CoverageError("conflicting_directory_entry")
            if prior_dir is None:
                new_directories.add((item.provider_id, item.path))
    if cursor is not None and (cursor == job["cursor"] or seen == job["observed"]):
        raise CoverageError("page_no_progress")
    if new_directories:
        count = db.execute("SELECT count(*) FROM cloud_scan_dirs WHERE scan_id=?", (scan_id,)).fetchone()[0]
        if count + len(new_directories) > MAX_DIRECTORIES:
            raise CoverageError("directory_limit")
        db.executemany("INSERT INTO cloud_scan_dirs(scan_id,provider_id,path,state) VALUES (?,?,?,'queued')",
                       [(scan_id, provider_id, path) for provider_id, path in sorted(new_directories)])
    problem = None
    state = "queued"
    if cursor is None:
        if native is None and (not page.authoritative or page.snapshot is None or page.expected is None):
            problem = "provider_coverage_unverified"
        elif seen != page.expected:
            problem = "page_total_mismatch"
        state = "partial" if problem else "complete"
    db.execute("""
        UPDATE cloud_scan_dirs SET cursor=?,snapshot=?,expected=?,observed=?,attempts=0,
          retry_at=0,state=?,problem=?,files=?,bytes_known=?,unknown_sizes=? WHERE scan_id=? AND provider_id=?
    """, (cursor, snapshot_key, page.expected, seen, state, problem, files,
          str(bytes_known) if files is not None else None, unknown_sizes, scan_id, directory))
    if native is not None:
        manifest = page_hash(page)
        db.execute("INSERT INTO cloud_native_pages VALUES (?,?,?,?,?,?,?,?,?)",
                   (scan_id, directory, native.offset, native.limit, native.total, len(page.items),
                    native.terminal, manifest, now))
        db.execute("UPDATE cloud_scans SET coverage_level=1,native_requests=native_requests+?,problem=NULL WHERE id=?",
                   (page.native_calls, scan_id))
    db.execute("UPDATE cloud_scans SET updated_at=? WHERE id=?", (now, scan_id))


def _count_discarded(db: sqlite3.Connection, job: sqlite3.Row, calls: int) -> None:
    # 暂停期间只记录在途页已发生的调用，不推进检查点。
    db.execute("UPDATE cloud_scans SET native_requests=native_requests+? WHERE id=? AND paused=1",
               (calls, job["scan_id"]))


def _problem(db: sqlite3.Connection, job: sqlite3.Row, code: str, now: int, retry: bool, native_calls: int = 0) -> None:
    state = db.execute("SELECT state,paused FROM cloud_scans WHERE id=?", (job["scan_id"],)).fetchone()
    if code in {"provider_account_changed", "provider_account_unverified"}:
        db.execute("UPDATE cloud_scope_accounts SET invalidated=1 WHERE scope_id=?", (job["scope_id"],))
    if state is None or state["state"] != "running" or state["paused"]:
        if state and state["paused"] and native_calls:
            _count_discarded(db, job, native_calls)
        return
    if job["native"] is not None:
        db.execute("INSERT INTO cloud_native_diagnostics(scope_id,scan_id,reason,checked_at) VALUES (?,?,?,?)",
                   (job["scope_id"], job["scan_id"], code, now))
        db.execute("DELETE FROM cloud_native_diagnostics WHERE id <= (SELECT max(id)-2000 FROM cloud_native_diagnostics)")
    attempts = job["attempts"] + 1
    waiting = retry and attempts <= len(RETRY_DELAYS)
    delay = RETRY_DELAYS[attempts - 1] if waiting else 0
    if waiting and job["native"] is not None:
        delay = max(delay, 60_000)
    db.execute("""
        UPDATE cloud_scan_dirs SET attempts=?,retry_at=?,state=?,problem=? WHERE scan_id=? AND provider_id=?
    """, (attempts, now + delay, "queued" if waiting else "partial", code, job["scan_id"], job["provider_id"]))
    db.execute("UPDATE cloud_scans SET updated_at=?,problem=?,failure_count=failure_count+1,native_requests=native_requests+? WHERE id=?",
               (now, code, native_calls, job["scan_id"]))
    _finish(db, job["scan_id"], now)


def scan_once(store: Store, reader: Callable[[sqlite3.Row], Page], now: int,
              stopping: Event, storage: str | None = None, strm_origin: str = "") -> bool:
    with store.write() as db:
        job = db.execute("""
            SELECT d.*,r.id,r.scope_id,r.strm_root,r.role,COALESCE(n.storage,c.storage) AS storage,n.scope_id AS native,a.account_fingerprint,r.provider_id AS root_provider_id,
                   r.path AS root_path
            FROM cloud_scan_dirs d JOIN cloud_scans s ON s.id=d.scan_id
            JOIN cloud_roots r ON r.id=s.root_id JOIN cloud_scopes c ON c.id=r.scope_id
            LEFT JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
            LEFT JOIN cloud_scope_accounts a ON a.scope_id=r.scope_id
            WHERE d.state='queued' AND s.state IN ('queued','running') AND r.active=1
              AND NOT EXISTS (SELECT 1 FROM pkg_snapshot WHERE scan_id=s.id)
              AND s.paused=0 AND d.retry_at<=? AND (? IS NULL OR COALESCE(n.storage,c.storage)=?)
            ORDER BY s.updated_at,s.id,d.provider_id LIMIT 1
        """, (now, storage, storage)).fetchone()
        if job is None or stopping.is_set():
            return False
        db.execute("UPDATE cloud_scans SET state='running',updated_at=?,request_count=request_count+1 WHERE id=?", (now, job["scan_id"]))
    page = None
    try:
        page = reader(job)
        if stopping.is_set():
            return False
        with store.write() as db:
            current = db.execute("SELECT state,paused FROM cloud_scans WHERE id=?", (job["scan_id"],)).fetchone()
            if current is None or current["state"] != "running" or current["paused"]:
                if current and current["paused"] and page.native_calls:
                    _count_discarded(db, job, page.native_calls)
                return False
            _accept(db, job, page, now)
    except CoverageError as exc:
        with store.write() as db:
            _problem(db, job, exc.code, now, exc.retry, exc.native_calls or (page.native_calls if page else 0))
    except (OSError, RuntimeError, TimeoutError) as exc:
        if not stopping.is_set():
            with store.write() as db:
                _problem(db, job, "provider_timeout" if isinstance(exc, TimeoutError) else "provider_unavailable",
                         now, True)
    else:
        review_strms(store, job, page.items, now, strm_origin, stopping.is_set)
    return True


class CloudWorker:
    def __init__(self, store: Store, settings: CloudSettings, stopping: Event, reader: Callable):
        self.store = store
        self.settings = settings
        self.stopping = stopping
        self.reader = reader
        self.native = None
        self.native_lock = Lock()
        if settings.native:
            from .native_provider import NativeReader
            self.native = NativeReader(settings.native_rpm, stopping)

    def read_page(self, job):
        if job["native"] is None:
            return self.reader(job)
        if self.native is None:
            raise CoverageError("native_disabled")
        with self.native_lock:
            return self.native(job)

    def run(self) -> None:
        scopes = sorted({root.storage for root in self.settings.roots})
        deadline = {}
        while not self.stopping.is_set():
            for storage in scopes:
                if self.stopping.is_set():
                    break
                if monotonic() < deadline.get(storage, 0):
                    continue
                try:
                    processed = scan_once(self.store, self.read_page, now_ms(), self.stopping, storage,
                                          self.settings.strm_origin)
                except sqlite3.Error:
                    processed = False
                deadline[storage] = monotonic() + (1 if processed else 2)
            self.stopping.wait(0.25)
