"""有界的后台目录扫描。远端 I/O 永远不在数据库事务内。"""

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import sqlite3
from threading import Event
from time import monotonic, time

from .cloud_index import Item, Root, identifier, observe
from .cloud_verify import link_upload, parse_origin, review_strms
from .config import absolute_path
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
        return cls(enabled, roots, roots_json, parsed, probe, redirects)


@dataclass(frozen=True)
class Page:
    items: tuple[Item, ...]
    next_cursor: str | None
    snapshot: str | None
    expected: int | None
    authoritative: bool
    verified_account: str | None = None


class CoverageError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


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


def _finish(db: sqlite3.Connection, scan_id: int, now: int) -> None:
    if db.execute("SELECT 1 FROM cloud_scan_dirs WHERE scan_id=? AND state='queued' LIMIT 1", (scan_id,)).fetchone():
        return
    incomplete = db.execute("""
        SELECT problem FROM cloud_scan_dirs WHERE scan_id=? AND state='partial'
        ORDER BY provider_id LIMIT 1
    """, (scan_id,)).fetchone()
    db.execute("UPDATE cloud_scans SET state=?,updated_at=?,problem=? WHERE id=?",
               ("partial" if incomplete else "complete", now, incomplete[0] if incomplete else None, scan_id))
    db.execute("DELETE FROM cloud_scan_entries WHERE scan_id=?", (scan_id,))


def _accept(db: sqlite3.Connection, job: sqlite3.Row, page: Page, now: int) -> None:
    scan_id, directory = job["scan_id"], job["provider_id"]
    cursor = page.next_cursor
    if len(page.items) > PAGE_SIZE or cursor is not None and (not cursor or len(cursor) > 256):
        raise CoverageError("invalid_page")
    if page.expected is not None and (type(page.expected) is not int or page.expected < 0):
        raise CoverageError("invalid_page_total")
    if page.snapshot is not None and (not page.snapshot or len(page.snapshot) > 256):
        raise CoverageError("invalid_snapshot")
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
        if prior:
            if prior["path"] != item.path:
                raise CoverageError("conflicting_page_entry")
            continue
        try:
            _, revision = observe(db, job, item, now)
            link_upload(db, job, revision, item, now)
        except ValueError as exc:
            raise CoverageError("conflicting_object_identity") from exc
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
        if not page.authoritative or page.snapshot is None or page.expected is None:
            problem = "provider_coverage_unverified"
        elif seen != page.expected:
            problem = "page_total_mismatch"
        state = "partial" if problem else "complete"
    db.execute("""
        UPDATE cloud_scan_dirs SET cursor=?,snapshot=?,expected=?,observed=?,attempts=0,
          retry_at=0,state=?,problem=?,files=?,bytes_known=?,unknown_sizes=? WHERE scan_id=? AND provider_id=?
    """, (cursor, snapshot_key, page.expected, seen, state, problem, files,
          str(bytes_known) if files is not None else None, unknown_sizes, scan_id, directory))
    db.execute("UPDATE cloud_scans SET updated_at=? WHERE id=?", (now, scan_id))
    _finish(db, scan_id, now)


def _problem(db: sqlite3.Connection, job: sqlite3.Row, code: str, now: int, retry: bool) -> None:
    if code in {"provider_account_changed", "provider_account_unverified"}:
        db.execute("UPDATE cloud_scope_accounts SET invalidated=1 WHERE scope_id=?", (job["scope_id"],))
    attempts = job["attempts"] + 1
    waiting = retry and attempts <= len(RETRY_DELAYS)
    delay = RETRY_DELAYS[attempts - 1] if waiting else 0
    db.execute("""
        UPDATE cloud_scan_dirs SET attempts=?,retry_at=?,state=?,problem=? WHERE scan_id=? AND provider_id=?
    """, (attempts, now + delay, "queued" if waiting else "partial", code, job["scan_id"], job["provider_id"]))
    db.execute("UPDATE cloud_scans SET updated_at=?,problem=?,failure_count=failure_count+1 WHERE id=?", (now, code, job["scan_id"]))
    _finish(db, job["scan_id"], now)


def scan_once(store: Store, reader: Callable[[sqlite3.Row], Page], now: int,
              stopping: Event, storage: str | None = None, strm_origin: str = "") -> bool:
    with store.write() as db:
        job = db.execute("""
            SELECT d.*,r.id,r.scope_id,r.strm_root,r.role,c.storage,r.provider_id AS root_provider_id,
                   r.path AS root_path
            FROM cloud_scan_dirs d JOIN cloud_scans s ON s.id=d.scan_id
            JOIN cloud_roots r ON r.id=s.root_id JOIN cloud_scopes c ON c.id=r.scope_id
            WHERE d.state='queued' AND s.state IN ('queued','running') AND r.active=1
              AND d.retry_at<=? AND (? IS NULL OR c.storage=?)
            ORDER BY s.updated_at,s.id,d.provider_id LIMIT 1
        """, (now, storage, storage)).fetchone()
        if job is None or stopping.is_set():
            return False
        db.execute("UPDATE cloud_scans SET state='running',updated_at=?,request_count=request_count+1 WHERE id=?", (now, job["scan_id"]))
    try:
        page = reader(job)
        if stopping.is_set():
            return False
        with store.write() as db:
            _accept(db, job, page, now)
    except CoverageError as exc:
        with store.write() as db:
            _problem(db, job, exc.code, now, False)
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
                    processed = scan_once(self.store, self.reader, now_ms(), self.stopping, storage,
                                          self.settings.strm_origin)
                except sqlite3.Error:
                    processed = False
                deadline[storage] = monotonic() + (1 if processed else 2)
            self.stopping.wait(0.25)
