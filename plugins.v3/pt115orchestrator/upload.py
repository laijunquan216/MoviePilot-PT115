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
from uuid import uuid4

from .config import Settings
from .moviepilot import milliseconds, path, text
from .presentation import VIDEO
from .store import Store


MAX_LINE = 16_384
MAX_BATCH = 262_144
MAX_ROTATIONS = 20
ANCHOR = 128
MAX_PROVABLE_PREFIX = 8 * 1024 * 1024
TIMEOUT = 6 * 3_600_000
PARSER_VERSION = 3
MARKER = re.compile(r"【(目录上传|P115Open|P115Disk|115|302跳转服务)】")
PREFIX = re.compile(r"^【\w+】(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:[,\.]\d+)?) \[([\w.:-]{1,128})\] - ")
DIRECTORY = (
    ("success", re.compile(r"(.+) 上传到网盘 (.+) 成功")),
    ("failure", re.compile(r"(.+) 上传网盘失败")),
    ("pending", re.compile(r"(.+) 已等待 \d+s 仍未稳定，继续等待")),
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


def parse(line: str, timezone: str = "Asia/Shanghai") -> UploadEvent | None:
    line = line.removeprefix("\ufeff")
    marker = MARKER.search(line)
    if not marker:
        return None
    prefix = PREFIX.match(line)
    event_time = milliseconds(prefix[1], timezone) if prefix else None
    scope = hashlib.sha256(prefix[2].encode()).hexdigest() if prefix and prefix[2] != "-" else None
    if prefix and marker.start() < prefix.end():
        marker = MARKER.search(line, prefix.end())
        if not marker:
            return None
    backend = marker[1]
    message = line[marker.end():].strip()
    if backend == "302跳转服务":
        # Download URLs and pickcodes are deliberately never projected.
        return UploadEvent("redirect_resolved", event_time, scope) if re.fullmatch(
            r"从 115 获取下载地址成功[：:]\s*\S+.*", message
        ) else None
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
          AND ((f.full_path=? AND EXISTS (
                SELECT 1 FROM download_samples s
                WHERE s.task_id=t.id AND s.revision=f.revision AND s.observed_at<=?
          )) OR EXISTS (
              SELECT 1 FROM mp_observations m WHERE m.kind='transfer' AND m.success=1
                AND m.dest=? AND m.src=f.full_path
                AND (m.downloader=t.downloader OR m.downloader IS NULL)
                AND (m.info_hash=t.info_hash OR m.info_hash IS NULL)
                AND m.occurred_at IS NOT NULL AND m.occurred_at<=?
                AND (EXISTS (SELECT 1 FROM download_samples s
                             WHERE s.task_id=t.id AND s.revision=f.revision AND s.observed_at<=?)
                     OR (f.revision=1 AND m.downloader=t.downloader AND m.info_hash=t.info_hash
                         AND t.added_at IS NOT NULL AND t.added_at<=m.occurred_at
                         AND (SELECT count(*) FROM torrent_tasks g
                              WHERE g.downloader=t.downloader AND g.info_hash=t.info_hash)=1))
          ))
        LIMIT 2
        """, (normalized, occurred_at, normalized, occurred_at, occurred_at),
    ).fetchall()
    return tuple(candidates[0]) if len(candidates) == 1 else None


def _apply(db: sqlite3.Connection, settings: Settings, source: str, stream: str, offset: int,
           end: int, event: UploadEvent, now: int) -> tuple[bool, bool]:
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
    if inserted is None:
        return False, False
    if event.kind not in {"pending", "begin", "success", "failure"}:
        return True, False
    if not event.src or (event.kind in {"pending", "begin"} and PurePosixPath(event.src).suffix.lower() not in VIDEO):
        return True, False
    attempt = None
    if event.scope and event.time is not None and event.kind in {"success", "failure"}:
        matches = db.execute(
            """
            SELECT id FROM upload_attempts
            WHERE source=? AND scope=? AND src=? AND ended_at IS NULL AND result='UPLOADING'
              AND (dest=? OR ? IS NULL) AND started_at BETWEEN ? AND ?
            LIMIT 2
            """, (source, event.scope, event.src, event.dest, event.dest,
                  event.time - TIMEOUT, event.time),
        ).fetchall()
        attempt = matches[0][0] if len(matches) == 1 else None
    result = {"pending": "PENDING", "begin": "UPLOADING", "success": "SUCCESS", "failure": "FAILED"}[event.kind]
    if attempt is not None:
        mode = _mode(db, attempt, source, event)
        db.execute(
            """
            UPDATE upload_attempts SET ended_at=?, result=?, mode=?, result_event_id=?,
                                       task_id=?, file_key=?, revision=?
            WHERE id=?
            """, (event.time, result, mode, inserted[0], *(file or (None, None, None)), attempt),
        )
        return True, False
    terminal = event.kind in {"success", "failure"}
    db.execute(
        """
        INSERT INTO upload_attempts(source, scope, src, dest, driver, started_at, ended_at, result,
                                    mode, start_event_id, result_event_id, task_id, file_key, revision)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (source, event.scope, event.src, event.dest, event.driver,
              None if terminal else event.time,
              event.time if terminal else None, result, "UNKNOWN",
              None if terminal else inserted[0],
              inserted[0] if terminal else None, *(file or (None, None, None))),
    )
    return True, True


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
    # The production direct/converted instant markers carry a basename, not an upload-attempt ID.
    return "NORMAL" if len(markers) == 1 and markers[0][0] == "normal" else "UNKNOWN"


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


def _replay_cursor(cursor: dict, request: dict | None) -> dict | None:
    target = request["id"] if request else None
    if cursor["offset"] == 0:
        return None
    automatic = cursor.get("parser", 1) < PARSER_VERSION
    if not automatic and (target is None or cursor.get("replay_done") == target):
        return None
    current = cursor.get("replay")
    if current and current["id"] == target and current["automatic"] == automatic:
        return current
    return {"id": target, "automatic": automatic, "offset": 0, "discard": False}


def replay_pending(store: Store, location: PurePosixPath) -> bool:
    with store.read() as db:
        row = db.execute(
            "SELECT cursor FROM source_streams WHERE name=?", (f"115:{location}:request",)
        ).fetchone()
        return bool(row and json.loads(row[0]).get("pending"))


def request_replay(store: Store, location: PurePosixPath, start: int | None,
                   end: int | None, now: int) -> bool:
    key = f"115:{location}:request"
    with store.write() as db:
        row = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
        if row and json.loads(row[0]).get("pending"):
            return False
        Store.cursor(db, key, json.dumps({
            "id": uuid4().hex, "start": start, "end": end, "pending": True,
            "phase": "queued", "requested_at": now,
        }), now)
    return True



def cancel_replay(store: Store, location: PurePosixPath, now: int) -> bool:
    key = f"115:{location}:request"
    with store.write() as db:
        row = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
        request = json.loads(row[0]) if row else None
        if not request or not request["pending"]:
            return False
        request["cancel_requested"] = True
        Store.cursor(db, key, json.dumps(request), now)
    return True


def _cancel_requested(db, key) -> bool:
    row = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
    return bool(row and json.loads(row[0]).get("cancel_requested"))

def _scan_file(store: Store, folder: int, name: str, source: str, cfg: Settings, now: int,
               stopping: Event, copy: dict | None = None, request: dict | None = None) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as file:
        fd = file.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("日志来源必须为常规文件")
        key = f"{source}:{_identity(info)}"
        with store.read() as db:
            row = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
        cursor = json.loads(row[0]) if row else {"offset": 0, "generation": 1, "discard": False, "parser": PARSER_VERSION}
        if (row is None and copy and copy.get("digest")
                and copy["digest"] == _fingerprint(fd, copy["offset"])):
            cursor = dict(copy)
        offset = cursor["offset"]
        truncated = offset > info.st_size or (offset and cursor["anchor"] != _anchor(fd, offset))
        if truncated:
            cursor = {"offset": 0, "generation": cursor["generation"] + 1, "discard": False,
                      "parser": PARSER_VERSION}
            offset = 0
        stream = cursor.get("stream") or f"{key}:{cursor['generation']}"
        cursor["stream"] = stream
        live_offset = offset
        initial_anchor = _anchor(fd, live_offset)
        replay = _replay_cursor(cursor, request)
        proof_problem = False
        if replay is not None:
            # The tail anchor proves continuity at the live offset, not the historical prefix being replayed.
            prior_digest = cursor.get("digest")
            if not prior_digest or _fingerprint(fd, live_offset) != prior_digest:
                cursor.pop("replay", None)
                cursor["parser"] = PARSER_VERSION
                if request is not None:
                    cursor["replay_done"] = request["id"]
                replay, proof_problem = None, True
        measuring = request is not None and (replay is not None or proof_problem)
        reader = replay if replay is not None else cursor
        offset = reader["offset"]
        file.seek(offset)
        records, problems = [], set()
        lines = unknown = malformed = unrelated = suspected = 0
        if truncated:
            problems.add("log_truncated_or_replaced")
        if proof_problem:
            problems.add("log_replay_prefix_unverified")
        while file.tell() - offset < MAX_BATCH and not stopping.is_set():
            start = file.tell()
            if replay is not None and start >= live_offset:
                break
            line = file.readline(MAX_LINE + 1)
            if not line:
                break
            if reader["discard"] or len(line) > MAX_LINE:
                reader["discard"] = not line.endswith(b"\n")
                reader["offset"] = file.tell()
                if not reader["discard"]:
                    lines += 1
                    unknown += 1
                    malformed += 1
                problems.add("log_line_too_long")
                continue
            if not line.endswith(b"\n"):
                break
            reader["offset"] = file.tell()
            lines += 1
            decoded = None
            try:
                decoded = line.decode("utf-8").rstrip("\r\n")
                event = parse(decoded, cfg.log_timezone)
            except UnicodeDecodeError:
                event = None
                problems.add("invalid_log_encoding")
            if event is None:
                unknown += 1
                if decoded is None:
                    malformed += 1
                elif MARKER.search(decoded):
                    suspected += 1
                else:
                    unrelated += 1
            elif replay is None or replay["automatic"] or (
                (request["start"] is None or (event.time is not None and event.time >= request["start"]))
                and (request["end"] is None or (event.time is not None and event.time < request["end"]))
            ):
                records.append((start, file.tell(), event))
        boundary = reader["offset"]
        if replay is not None:
            if boundary >= live_offset:
                cursor.pop("replay", None)
                cursor["parser"] = PARSER_VERSION
                if request is not None:
                    cursor["replay_done"] = request["id"]
            else:
                cursor["replay"] = replay
        else:
            cursor["anchor"] = _anchor(fd, boundary)
            if boundary != offset or "digest" not in cursor:
                cursor["digest"] = _fingerprint(fd, boundary)
            if request is not None:
                cursor["replay_done"] = request["id"]
        final = os.fstat(fd)
        prefix_changed = (replay is not None and final.st_mtime_ns != info.st_mtime_ns
                          and _fingerprint(fd, live_offset) != cursor["digest"])
        if final.st_size < max(boundary, live_offset) or _anchor(fd, live_offset) != initial_anchor or prefix_changed:
            with store.write() as db:
                Store.gap(db, source, "log_changed_during_read", now)
            return True
        cursor["bytes_scanned"] = cursor.get("bytes_scanned", 0) + boundary - offset
        cursor["lines"] = cursor.get("lines", 0) + lines
        cursor["unknown"] = cursor.get("unknown", 0) + unknown
        cursor["size"] = info.st_size
        for counter, value in (("irrelevant", unrelated), ("suspected", suspected), ("malformed", malformed)):
            cursor[counter] = cursor.get(counter, 0) + value
        more = replay is not None or file.tell() - offset >= MAX_BATCH
        cursor["more"] = more
        with store.write() as db:
            added_events = added_attempts = 0
            for start, end, event in records:
                added, attempt_added = _apply(db, cfg, source, stream, start, end, event, now)
                added_events += added
                added_attempts += attempt_added
            if measuring:
                request["cancel_requested"] = _cancel_requested(db, f"{source}:request")
                request.setdefault("started_at", now)
                request["phase"] = "running"
                for counter, value in (("bytes", boundary - offset if not proof_problem else 0),
                                   ("lines", lines if not proof_problem else 0),
                                   ("events", added_events if not proof_problem else 0),
                                   ("attempts", added_attempts if not proof_problem else 0),
                                   ("duplicates", len(records) - added_events if not proof_problem else 0)):
                    request[counter] = request.get(counter, 0) + value
                if proof_problem:
                    request["error"] = "log_replay_prefix_unverified"
                Store.cursor(db, f"{source}:request", json.dumps(request), now)
            if added_events:
                cursor["last_recognized_at"] = now
            for problem in problems:
                Store.gap(db, source, problem, now)
            Store.cursor(db, key, json.dumps(cursor), now)
        return more


def scan(store: Store, location: PurePosixPath, cfg: Settings, now: int, stopping: Event) -> bool:
    source = f"115:{location}"
    with _directory(location.parent) as folder:
        names = os.listdir(folder)
        try:
            active = os.stat(location.name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            active = None
        identity = _identity(active) if active is not None else None
        with store.read() as db:
            prior = db.execute("SELECT cursor FROM source_streams WHERE name=?", (source,)).fetchone()
            queued = db.execute("SELECT cursor FROM source_streams WHERE name=?", (f"{source}:request",)).fetchone()
            active_cursor = db.execute("SELECT cursor FROM source_streams WHERE name=?",
                                       (f"{source}:{identity}",)).fetchone()
        request = json.loads(queued[0]) if queued else None
        if request and request["pending"] and request.get("cancel_requested"):
            with store.write() as db:
                request.update(pending=False, phase="cancelled", finished_at=now)
                Store.cursor(db, f"{source}:request", json.dumps(request), now)
            request = None
        elif request and not request["pending"]:
            request = None
        if identity is not None and prior and prior[0] != identity:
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
        if active is not None and active_cursor:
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
        ordered = [name for _, name in numbered[-MAX_ROTATIONS:]]
        if active is not None:
            ordered.append(location.name)
        elif not ordered:
            raise FileNotFoundError(location)
        else:
            with store.write() as db:
                Store.gap(db, source, "log_missing", now)
        for name in ordered:
            candidate = copy if name == f"{location.name}.1" else None
            if stopping.is_set():
                return False
            if _scan_file(store, folder, name, source, cfg, now, stopping, candidate, request):
                with store.write() as db:
                    if identity is not None:
                        Store.cursor(db, source, identity, now)
                    Store.cursor(db, f"{source}:pass", name, now)
                return True
    with store.write() as db:
        if identity is not None:
            Store.cursor(db, source, identity, now)
        Store.cursor(db, f"{source}:pass", "", now)
        linked = _reconcile(db, source, cfg, now, request)
        if request is not None:
            request["pending"] = False
            request["phase"] = ("cancelled" if _cancel_requested(db, f"{source}:request")
                                else "failed" if request.get("error") else "complete")
            request["finished_at"] = now
            request["reassociated"] = linked
            request["unassigned_terminals"] = db.execute("""
                SELECT count(*) FROM upload_events WHERE source=? AND task_id IS NULL AND kind IN ('success','failure')
            """, (source,)).fetchone()[0]
            Store.cursor(db, f"{source}:request", json.dumps(request), now)
        db.execute(
            "UPDATE upload_attempts SET result='TIMED_OUT' WHERE source=? AND result='UPLOADING' AND started_at<?",
            (source, now - TIMEOUT),
        )
        db.execute(
            """
            UPDATE source_gaps SET resolved_at=? WHERE source=? AND reason IN (
                'read_failed','log_permission_denied','log_database_error','log_state_error','log_read_error'
            ) AND resolved_at IS NULL
            """,
            (now, source),
        )
        if identity is not None:
            db.execute("""
                UPDATE source_gaps SET resolved_at=?
                WHERE source=? AND reason='log_missing' AND resolved_at IS NULL
                """, (now, source))

    return False


def _reconcile(db: sqlite3.Connection, source: str, cfg: Settings, now: int, receipt: dict | None = None) -> int:
    # 已先读到日志、后收到整理历史时重试路径关联。没有同一文件版本的时间证据则保留未知。
    key = f"{source}:reconcile"
    cursor = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key,)).fetchone()
    last_id = int(cursor[0]) if cursor else 0
    events = db.execute(
        """
        SELECT id, src, occurred_at FROM upload_events
        WHERE id>? AND source=? AND task_id IS NULL AND src IS NOT NULL AND occurred_at IS NOT NULL
          AND kind IN ('success','failure','pending','begin','metadata','metadata_failure','delete_intent')
        ORDER BY id LIMIT 128
        """, (last_id, source),
    ).fetchall()
    if receipt is not None:
        receipt["examined_batch"] = len(events)
    linked = 0
    for event_id, origin, occurred_at in events:
        file = _find_file(db, cfg, origin, occurred_at)
        if file is None:
            continue
        linked += 1
        db.execute("UPDATE upload_events SET task_id=?, file_key=?, revision=? WHERE id=?",
                   (*file, event_id))
        db.execute(
            """
            UPDATE upload_attempts SET task_id=?, file_key=?, revision=?
            WHERE result_event_id=? OR (result_event_id IS NULL AND start_event_id=?)
            """, (*file, event_id, event_id),
        )
    Store.cursor(db, key, str(events[-1][0]) if len(events) == 128 else "0", now)
    return linked


def probe(location: PurePosixPath) -> dict:
    try:
        with _directory(location.parent) as folder:
            info = os.stat(location.name, dir_fd=folder, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return {"exists": True, "readable": False, "error": "log_not_regular"}
            fd = os.open(location.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return {"exists": True, "readable": False, "error": "log_not_regular"}
                os.pread(fd, 1, 0)
                return {"exists": True, "readable": True, "size": info.st_size,
                        "identity": _identity(info), "error": None}
            finally:
                os.close(fd)
    except FileNotFoundError:
        return {"exists": False, "readable": False, "error": "log_missing"}
    except PermissionError:
        return {"exists": None, "readable": False, "error": "log_permission_denied"}
    except OSError:
        return {"exists": None, "readable": False, "error": "log_read_error"}


def diagnostics(db: sqlite3.Connection | None, location: PurePosixPath, enabled: bool) -> dict:
    info = probe(location)
    identity = info.pop("identity", None)
    source = f"115:{location}"
    result = {"path": str(location), "enabled": enabled, **info, "offset": 0, "bytes_scanned": 0,
              "lines": 0, "unknown": 0, "recognized": 0, "unassigned": 0, "files_seen": 0,
              "last_scan": None, "last_commit": None, "last_error": None, "rotation": None,
              "scanning_file": None, "replay_offset": None, "replay_target": None, "backfill": "waiting" if enabled else "disabled"}
    if db is None:
        return result
    key = f"{source}:"
    files = []
    latest_replay = None
    for row in db.execute(
        "SELECT name,cursor,updated_at FROM source_streams WHERE name>=? AND name<?", (key, f"{source};")
    ):
        suffix = row["name"].removeprefix(key)
        if re.fullmatch(r"\d+:\d+", suffix):
            cursor = json.loads(row["cursor"])
            files.append(cursor)
            result["last_scan"] = max(result["last_scan"] or 0, row["updated_at"])
            if cursor.get("replay") and (latest_replay is None or latest_replay[0] < row["updated_at"]):
                latest_replay = (row["updated_at"], cursor["replay"]["offset"], cursor["offset"])
            if suffix == identity:
                result["offset"] = cursor["offset"]
                result["rotation"] = cursor["generation"]
    queued = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key + "request",)).fetchone()
    scan_state = db.execute("SELECT cursor FROM source_streams WHERE name=?", (key + "pass",)).fetchone()
    result["scanning_file"] = (scan_state[0] or None) if scan_state else None
    result["replay_job"] = json.loads(queued[0]) if queued else None
    pending = bool(result["replay_job"] and result["replay_job"]["pending"])
    recovering = bool(result["scanning_file"] and latest_replay)
    if recovering and latest_replay:
        _, result["replay_offset"], result["replay_target"] = latest_replay
    catching_up = bool(result["scanning_file"])
    if enabled and not info["readable"]:
        result["backfill"] = "unavailable"
    elif enabled and (pending or recovering or catching_up or (not files and info.get("size"))):
        result["backfill"] = "replaying" if pending or recovering else "catching_up"
    elif enabled:
        result["backfill"] = "caught_up"
    result["files_seen"] = len(files)
    for count in ("bytes_scanned", "lines", "unknown", "irrelevant", "suspected", "malformed"):
        result[count] = sum(cursor.get(count, 0) for cursor in files)
    result["last_commit"] = max((cursor.get("last_recognized_at", 0) for cursor in files), default=0) or None
    result["recognized"], result["unassigned"] = db.execute("""
        SELECT count(*), count(CASE WHEN task_id IS NULL AND kind IN ('success','failure') THEN 1 END)
        FROM upload_events WHERE source=?
        """, (source,)).fetchone()
    gap = db.execute("""
        SELECT reason,last_seen,resolved_at FROM source_gaps WHERE source=? ORDER BY last_seen DESC,id DESC LIMIT 1
        """, (source,)).fetchone()
    result["last_error"] = dict(gap) if gap else None
    return result
