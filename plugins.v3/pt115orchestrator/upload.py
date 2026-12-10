"""解析助手只读日志，保存可追溯的文件级证据。"""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import PurePosixPath
import re
import sqlite3
import stat
from threading import Event

from .config import Settings
from .moviepilot import milliseconds, path, text
from .store import Store


MAX_LINE = 16_384
MAX_BATCH = 262_144
MAX_ROTATIONS = 20
ANCHOR = 128
MAX_PROVABLE_PREFIX = 8 * 1024 * 1024
TIMEOUT = 6 * 3_600_000
PREFIX = re.compile(r"^【\w+】(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:[,\.]\d+)?) \[([\w-]{1,128})\] - ")
DIRECTORY = (
    ("success", re.compile(r"(.+) 上传到网盘 (.+) 成功")),
    ("failure", re.compile(r"(.+) 上传网盘失败")),
    ("strm", re.compile(r"生成 STRM 成功: (.+)")),
    ("metadata", re.compile(r"(.+) 复制到 (.+) 成功")),
    ("metadata_failure", re.compile(r"(.+) 复制失败: .+")),
    ("delete_intent", re.compile(r"删除源文件[：:]\s*(.+)")),
    ("delete_directory_intent", re.compile(r"删除空目录[：:]\s*(.+)")),
)
DRIVER = (
    ("begin", re.compile(r"开始上传: (.+) -> (.+?)(?:，分片大小：.+)?")),
    ("instant", re.compile(r"(.+) 秒传成功")),
    ("normal", re.compile(r"(.+) 上传成功")),
    ("normal_to_instant", re.compile(r"(.+) 分片上传期间命中秒传，中止剩余分片")),
    ("driver_failure", re.compile(r"上传失败: (.+?) - .+")),
    ("driver_failure", re.compile(r"(.+) 上传失败(?:[，,：:].+)?")),
)


@dataclass(frozen=True)
class UploadEvent:
    kind: str
    time: int | None
    scope: str | None
    driver: str | None = None
    src: str | None = None
    dest: str | None = None
    name: str | None = None


def parse(line: str) -> UploadEvent | None:
    prefix = PREFIX.match(line)
    event_time = milliseconds(prefix[1]) if prefix else None
    scope = hashlib.sha256(prefix[2].encode()).hexdigest() if prefix and prefix[2] != "-" else None
    content = line[prefix.end():] if prefix else line
    marker = re.search(r"【(目录上传|P115Open|P115Disk|115|302跳转服务)】", content)
    if not marker:
        return None
    backend = marker[1]
    message = content[marker.end():].strip()
    if backend == "302跳转服务":
        if re.fullmatch(r"从 115 获取下载地址成功[：:]\s*\S+(?:\s+.+)?", message):
            return UploadEvent("redirect_resolved", event_time, scope)
        return None
    for kind, pattern in DIRECTORY if backend == "目录上传" else DRIVER:
        match = pattern.fullmatch(message)
        if not match:
            continue
        if backend == "目录上传" or kind == "begin":
            first = path(match[1])
            second = path(match[2]) if match.lastindex == 2 else None
            if first is None or (match.lastindex == 2 and second is None):
                return None
            return UploadEvent(kind, event_time, scope, None if backend == "目录上传" else backend,
                               None if kind == "strm" else first, first if kind == "strm" else second)
        name = path(match[1]) or text(match[1], 255)
        return UploadEvent(kind, event_time, scope, backend, name=name) if name else None
    return None


def _find_file(db: sqlite3.Connection, settings: Settings,
               source_path: str, occurred_at: int | None) -> tuple[int, str, int] | None:
    if occurred_at is None:
        return None
    normalized = str(settings.map_path(PurePosixPath(source_path)))
    candidates = db.execute(
        """
        SELECT DISTINCT f.task_id, f.file_key, f.revision
        FROM task_files f JOIN torrent_tasks t ON t.id=f.task_id
        JOIN download_samples current ON current.id=(
            SELECT max(s.id) FROM download_samples s WHERE s.task_id=t.id
        ) AND current.revision=f.revision
        WHERE t.status NOT IN ('MISSING', 'ERROR') AND f.selected=1
          AND EXISTS (SELECT 1 FROM download_samples s
                      WHERE s.task_id=t.id AND s.revision=f.revision AND s.observed_at<=?)
          AND (f.full_path=? OR EXISTS (
              SELECT 1 FROM mp_observations m WHERE m.kind='transfer' AND m.success=1
                AND m.dest=? AND m.src=f.full_path
                AND (m.downloader=t.downloader OR m.downloader IS NULL)
                AND (m.info_hash=t.info_hash OR m.info_hash IS NULL)
                AND m.occurred_at IS NOT NULL AND m.occurred_at<=?
          ))
        LIMIT 2
        """, (occurred_at, normalized, normalized, occurred_at),
    ).fetchall()
    return tuple(candidates[0]) if len(candidates) == 1 else None


def _apply(db: sqlite3.Connection, settings: Settings, source: str, stream: str, offset: int,
           end: int, event: UploadEvent, now: int) -> None:
    file = _find_file(db, settings, event.src, event.time) if event.src else None
    if event.kind == "strm" and event.scope and event.dest and event.time is not None:
        # A scoped publication can be attributed only to one fully linked attempt with the exact stem.
        compatible = db.execute("""
            SELECT dest,task_id,file_key,revision FROM upload_attempts
            WHERE source=? AND scope=? AND result='SUCCESS' AND ended_at BETWEEN ? AND ?
            LIMIT 2
        """, (source, event.scope, event.time - TIMEOUT, event.time)).fetchall()
        if len(compatible) == 1:
            candidate = compatible[0]
            stem = PurePosixPath(candidate["dest"]).stem if candidate["dest"] else None
            if candidate["task_id"] is not None and stem == PurePosixPath(event.dest).stem:
                file = (candidate["task_id"], candidate["file_key"], candidate["revision"])
    inserted = db.execute(
        """
        INSERT INTO upload_events(source, stream, byte_start, byte_end, occurred_at, observed_at,
                                  kind, scope, driver, src, dest, name, task_id, file_key, revision)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(stream, byte_start) DO NOTHING RETURNING id
        """, (source, stream, offset, end, event.time, now, event.kind, event.scope, event.driver,
              event.src, event.dest, event.name, *(file or (None, None, None))),
    ).fetchone()
    if inserted is None or event.kind not in {"begin", "success", "failure"}:
        return
    attempt = None
    if event.scope and event.time is not None:
        matches = db.execute(
            """
            SELECT id FROM upload_attempts
            WHERE source=? AND scope=? AND src=? AND ended_at IS NULL
              AND (dest=? OR ? IS NULL) AND started_at BETWEEN ? AND ?
            LIMIT 2
            """, (source, event.scope, event.src, event.dest, event.dest,
                  event.time - TIMEOUT, event.time),
        ).fetchall()
        attempt = matches[0][0] if len(matches) == 1 else None
    result = {"begin": "UPLOADING", "success": "SUCCESS", "failure": "FAILED"}[event.kind]
    if attempt is not None and event.kind != "begin":
        mode = _mode(db, attempt, source, event)
        db.execute(
            """
            UPDATE upload_attempts SET ended_at=?, result=?, mode=?, result_event_id=?,
                                       task_id=?, file_key=?, revision=?
            WHERE id=?
            """, (event.time, result, mode, inserted[0], *(file or (None, None, None)), attempt),
        )
        return
    db.execute(
        """
        INSERT INTO upload_attempts(source, scope, src, dest, driver, started_at, ended_at, result,
                                    mode, start_event_id, result_event_id, task_id, file_key, revision)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (source, event.scope, event.src, event.dest, event.driver,
              event.time if event.kind == "begin" else None,
              event.time if event.kind != "begin" else None, result, "UNKNOWN",
              inserted[0] if event.kind == "begin" else None,
              inserted[0] if event.kind != "begin" else None, *(file or (None, None, None))),
    )


def _mode(db: sqlite3.Connection, attempt: int, source: str, event: UploadEvent) -> str:
    if event.kind != "success" or not event.dest:
        return "UNKNOWN"
    competing = db.execute(
        """
        SELECT 1 FROM upload_attempts other, upload_attempts current
        WHERE current.id=? AND other.id<>current.id AND other.source=current.source
          AND other.scope=current.scope AND other.started_at<=?
          AND (other.ended_at IS NULL OR other.ended_at>=current.started_at)
        LIMIT 1
        """, (attempt, event.time),
    ).fetchone()
    if competing:
        return "UNKNOWN"
    markers = db.execute(
        """
        SELECT e.kind FROM upload_events e JOIN upload_attempts a ON a.id=?
        WHERE e.source=? AND e.scope=? AND e.driver=a.driver
          AND e.name=? AND e.occurred_at BETWEEN a.started_at AND ?
          AND e.kind IN ('instant', 'normal', 'normal_to_instant')
        LIMIT 2
        """, (attempt, source, event.scope, PurePosixPath(event.dest).name, event.time),
    ).fetchall()
    return markers[0][0].upper() if len(markers) == 1 else "UNKNOWN"


@contextmanager
def _directory(path: PurePosixPath):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def _anchor(fd: int, offset: int) -> str:
    length = min(offset, ANCHOR)
    return hashlib.sha256(os.pread(fd, length, offset - length)).hexdigest()


def _identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _fingerprint(fd: int, end: int) -> str | None:
    if end > MAX_PROVABLE_PREFIX:
        return None
    digest = hashlib.sha256()
    offset = 0
    while offset < end:
        content = os.pread(fd, min(MAX_BATCH, end - offset), offset)
        if not content:
            return None
        digest.update(content)
        offset += len(content)
    return digest.hexdigest()


def _scan_file(store: Store, folder: int, name: str, source: str, cfg: Settings, now: int,
               stopping: Event, copy: dict | None = None) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as file:
        fd = file.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("日志来源必须为常规文件")
        key = f"{source}:{_identity(info)}"
        with store.read() as db:
            row = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
        cursor = json.loads(row[0]) if row else {"offset": 0, "generation": 1, "discard": False}
        if (row is None and copy and copy.get("digest")
                and copy["digest"] == _fingerprint(fd, copy["offset"])):
            cursor = dict(copy)
        offset = cursor["offset"]
        truncated = offset > info.st_size or (offset and cursor["anchor"] != _anchor(fd, offset))
        if truncated:
            cursor = {"offset": 0, "generation": cursor["generation"] + 1, "discard": False}
            offset = 0
        stream = cursor.get("stream") or f"{key}:{cursor['generation']}"
        cursor["stream"] = stream
        initial_anchor = _anchor(fd, offset)
        file.seek(offset)
        records = []
        problems = set()
        if truncated:
            problems.add("log_truncated_or_replaced")
        while file.tell() - offset < MAX_BATCH and not stopping.is_set():
            start = file.tell()
            line = file.readline(MAX_LINE + 1)
            if not line:
                break
            if cursor["discard"] or len(line) > MAX_LINE:
                cursor["discard"] = not line.endswith(b"\n")
                cursor["offset"] = file.tell()
                problems.add("log_line_too_long")
                continue
            if not line.endswith(b"\n"):
                break
            cursor["offset"] = file.tell()
            try:
                event = parse(line.decode("utf-8").rstrip("\r\n"))
            except UnicodeDecodeError:
                problems.add("invalid_log_encoding")
                continue
            if event is not None:
                records.append((start, file.tell(), event))
        boundary = cursor["offset"]
        cursor["anchor"] = _anchor(fd, boundary)
        if boundary != offset or "digest" not in cursor:
            cursor["digest"] = _fingerprint(fd, boundary)
        if os.fstat(fd).st_size < boundary or _anchor(fd, offset) != initial_anchor:
            with store.write() as db:
                Store.gap(db, source, "log_changed_during_read", now)
            return True
        with store.write() as db:
            for start, end, event in records:
                _apply(db, cfg, source, stream, start, end, event, now)
            for problem in problems:
                Store.gap(db, source, problem, now)
            Store.cursor(db, key, json.dumps(cursor), now)
        return file.tell() - offset >= MAX_BATCH


def scan(store: Store, location: PurePosixPath, cfg: Settings, now: int, stopping: Event) -> None:
    source = f"115:{location}"
    with _directory(location.parent) as folder:
        names = os.listdir(folder)
        active = os.stat(location.name, dir_fd=folder, follow_symlinks=False)
        identity = _identity(active)
        with store.read() as db:
            prior = db.execute("SELECT cursor FROM source_streams WHERE name=?", (source,)).fetchone()
            active_cursor = db.execute("SELECT cursor FROM source_streams WHERE name=?",
                                       (f"{source}:{identity}",)).fetchone()
        if prior and prior[0] != identity:
            visible = False
            for name in names:
                if not re.fullmatch(re.escape(location.name) + r"\.[1-9][0-9]{0,2}", name):
                    continue
                try:
                    visible |= _identity(os.stat(name, dir_fd=folder, follow_symlinks=False)) == prior[0]
                except FileNotFoundError:
                    pass
            if not visible:
                with store.write() as db:
                    Store.gap(db, source, "previous_rotation_unavailable", now)
        copy = None
        if prior and prior[0] == identity and active_cursor:
            previous = json.loads(active_cursor[0])
            with os.fdopen(os.open(location.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   dir_fd=folder), "rb") as current:
                if previous["offset"] and (active.st_size < previous["offset"]
                        or previous["anchor"] != _anchor(current.fileno(), previous["offset"])):
                    copy = previous
        rotations = re.compile(re.escape(location.name) + r"\.([1-9][0-9]{0,2})$")
        numbered = sorted(
            ((int(match[1]), name) for name in names if (match := rotations.fullmatch(name))),
            reverse=True,
        )
        if len(numbered) > MAX_ROTATIONS:
            with store.write() as db:
                Store.gap(db, source, "rotation_limit", now)
        ordered = [name for _, name in numbered[-MAX_ROTATIONS:]] + [location.name]
        for name in ordered:
            candidate = copy if name == f"{location.name}.1" else None
            if stopping.is_set() or _scan_file(store, folder, name, source, cfg, now, stopping, candidate):
                return
    with store.write() as db:
        Store.cursor(db, source, identity, now)
        _reconcile(db, source, cfg, now)
        db.execute(
            "UPDATE upload_attempts SET result='TIMED_OUT' WHERE source=? AND result='UPLOADING' AND started_at<?",
            (source, now - TIMEOUT),
        )
        db.execute(
            "UPDATE source_gaps SET resolved_at=? WHERE source=? AND reason='read_failed' AND resolved_at IS NULL",
            (now, source),
        )


def _reconcile(db: sqlite3.Connection, source: str, cfg: Settings, now: int) -> None:
    # 已先读到日志、后收到整理历史时重试路径关联。没有同一文件版本的时间证据则保留未知。
    key = f"{source}:reconcile"
    cursor = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
    last_id = int(cursor[0]) if cursor else 0
    events = db.execute(
        """
        SELECT id, src, occurred_at FROM upload_events
        WHERE id>? AND source=? AND task_id IS NULL AND src IS NOT NULL AND occurred_at IS NOT NULL
          AND kind IN ('success','failure','begin','metadata','metadata_failure','delete_intent')
        ORDER BY id LIMIT 128
        """, (last_id, source),
    ).fetchall()
    for event_id, origin, occurred_at in events:
        file = _find_file(db, cfg, origin, occurred_at)
        if file is None:
            continue
        db.execute("UPDATE upload_events SET task_id=?, file_key=?, revision=? WHERE id=?",
                   (*file, event_id))
        db.execute(
            """
            UPDATE upload_attempts SET task_id=?, file_key=?, revision=?
            WHERE result_event_id=? OR (result_event_id IS NULL AND start_event_id=?)
            """, (*file, event_id, event_id),
        )
    Store.cursor(db, key, str(events[-1][0]) if len(events) == 128 else "0", now)
