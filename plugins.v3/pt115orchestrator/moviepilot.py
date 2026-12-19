"""MoviePilot 事件投影与有界历史回补。"""

from collections.abc import Callable, Mapping
from datetime import datetime
from enum import Enum
import hashlib
import re
import sqlite3
from threading import Event
from typing import Any
from zoneinfo import ZoneInfo

from app.sdk import queries

from .config import Settings, absolute_path
from .presentation import poster, store_presentation
from .store import Store


HISTORY_SOURCES = {
    "download": queries.list_download_history,
    "transfer": queries.list_transfer_history,
}
HASH = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", re.ASCII)
DOWNLOAD_EVENT_KEY = re.compile(r"download\.added:([1-9][0-9]*):[a-f0-9]{32}:v1")
SENSITIVE = re.compile(
    r"://|(?:cookie|passkey|password|token|apikey|api_key)\s*=",
    re.IGNORECASE,
)
ACTIONS = {"created", "appended", "resumed", "reused"}
PAGE_SIZE = 100
MAX_PAGES = 10


def field(model: Any, name: str) -> Any:
    return model.get(name) if isinstance(model, Mapping) else getattr(model, name, None)


def text(value: object, limit: int = 1024) -> str | None:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, str) and 0 < len(value) <= limit and value.strip():
        if not any(ord(c) < 32 for c in value) and not SENSITIVE.search(value):
            return value
    return None


def number(value: object, *, minimum: int = 0) -> int | None:
    return value if type(value) is int and minimum <= value <= 2**63 - 1 else None


def size_bytes(value: object) -> int | None:
    if type(value) is float and 0 <= value < 2**53 and value.is_integer():
        return int(value)
    return number(value)


def normalized_hash(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and HASH.fullmatch(value.lower()) else None


def path(value: object) -> str | None:
    value = text(value)
    if value:
        try:
            return str(absolute_path(value))
        except ValueError:
            pass
    return None


def milliseconds(value: object, timezone: str | None = None) -> int | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None and timezone is not None:
                stamp = stamp.replace(tzinfo=ZoneInfo(timezone))
            return int(stamp.replace(microsecond=0).timestamp()) * 1000 + stamp.microsecond // 1000
        except (ValueError, OverflowError, OSError):
            pass
    return None


def media(model: Any) -> dict[str, Any]:
    source = text(field(model, "media_source"), 50)
    identity = field(model, "media_id")
    if not identity and source == "themoviedb":
        identity = field(model, "tmdb_id")
    identity = str(identity) if number(identity, minimum=1) else text(identity, 100)
    year = field(model, "year")
    return {
        "title": text(field(model, "title"), 300),
        "poster": poster(field(model, "poster") or field(model, "poster_path")),
        "original_title": text(field(model, "original_title"), 300),
        "media_type": text(field(model, "type"), 50),
        "year": str(year) if number(year) is not None else text(year, 20),
        "media_source": source,
        "media_id": identity if source and identity != "0" else None,
    }


def project_event(kind: str, event: Any, now: int,
                  downloaders: tuple[str, ...]) -> tuple[str, dict[str, Any]] | None:
    data = field(event, "event_data")
    downloader = text(field(data, "downloader"), 200)
    if not downloaders or (downloader not in downloaders and (downloader is not None or kind == "download")):
        return None
    key = field(data, "idempotency_key")
    key = key if isinstance(key, str) and 0 < len(key) <= 256 else field(event, "event_id")
    if not isinstance(key, str) or not key or len(key) > 256:
        return None
    event_key = hashlib.sha256(key.encode()).hexdigest()
    if kind == "download":
        context = field(data, "context")
        torrent = field(context, "torrent_info")
        action = text(field(data, "task_action"), 20)
        match = DOWNLOAD_EVENT_KEY.fullmatch(key)
        info_hash = normalized_hash(field(data, "hash"))
        if info_hash is None:
            return None
        factor = field(torrent, "downloadvolumefactor")
        # Host parsers can default the ordinary multiplier to 1 without site evidence.
        multiplier = {0: 0, 0.5: 500000}.get(factor) if type(factor) in (float, int) else None
        raw_factor = float(factor) if type(factor) in (float, int) and 0 <= float(factor) <= 10 else None
        body = {
            **media(field(context, "media_info")),
            "downloader": downloader, "info_hash": info_hash,
            "history_id": number(int(match[1]), minimum=1) if match else None,
            "action": action if action in ACTIONS else None,
            "site_id": number(field(torrent, "site"), minimum=1),
            "site_name": text(field(torrent, "site_name"), 256),
            "torrent_name": text(field(torrent, "title")),
            "search_size": size_bytes(field(torrent, "size")),
            "multiplier_ppm": multiplier,
            "raw_volume_factor": raw_factor,
            "promotion_expires": milliseconds(field(torrent, "freedate")),
        }
    else:
        tinfo = field(data, "transferinfo")
        tmode = text(field(tinfo, "transfer_type") or field(data, "mode"), 32)
        body = {
            **media(field(data, "mediainfo")),
            "downloader": downloader, "info_hash": normalized_hash(field(data, "download_hash")),
            "history_id": number(field(data, "transfer_history_id"), minimum=1),
            "src": path(field(field(data, "fileitem"), "path")),
            "dest": path(field(field(tinfo, "target_item"), "path")),
            "transfer_mode": tmode.lower() if tmode else None,
            "success": kind == "transfer_complete",
        }
        kind = "transfer"
    if downloader is None and not body.get("src"):
        return None
    return event_key, {"kind": kind, "observed_at": now, **body}


def project_history(kind: str, row: Any, now: int, timezone: str | None = None) -> dict[str, Any] | None:
    history_id = number(field(row, "id"), minimum=1)
    if history_id is None:
        return None
    body = {
        **media(row), "kind": kind, "observed_at": now, "history_id": history_id,
        "downloader": text(field(row, "downloader"), 200),
        "info_hash": normalized_hash(field(row, "download_hash")),
        "occurred_at": milliseconds(field(row, "date"), timezone),
    }
    if kind == "download":
        return {**body, "site_name": text(field(row, "torrent_site"), 256),
                "torrent_name": text(field(row, "torrent_name")), "src": path(field(row, "path"))}
    tmode = text(field(row, "mode"), 32)
    return {
        **body,
        "src": path(field(field(row, "src_fileitem"), "path")) or path(field(row, "src")),
        "dest": path(field(field(row, "dest_fileitem"), "path")) or path(field(row, "dest")),
        "transfer_mode": tmode.lower() if tmode else None,
        "success": field(row, "status") is True,
    }


def scoped(db: sqlite3.Connection, row: dict, settings: Settings) -> bool:
    downloader = row.get("downloader")
    if downloader:
        return downloader in settings.downloaders
    if row["kind"] != "transfer" or not row.get("src"):
        return False
    source_path = row["src"]
    mapped = str(settings.map_path(absolute_path(source_path)))
    candidates = db.execute(
        """
        SELECT DISTINCT t.downloader,t.info_hash FROM task_files f
        JOIN torrent_tasks t ON t.id=f.task_id
        WHERE f.full_path IN (?,?) AND t.status<>'MISSING' AND f.selected=1
          AND f.revision=(SELECT revision FROM download_samples WHERE task_id=t.id ORDER BY id DESC LIMIT 1)
        LIMIT 2
        """, (source_path, mapped),
    ).fetchall()
    if len(candidates) != 1 or candidates[0]["downloader"] not in settings.downloaders:
        return False
    candidate = candidates[0]["info_hash"]
    if row.get("info_hash") not in (None, candidate):
        return False
    row.update(downloader=candidates[0]["downloader"], info_hash=candidate)
    return True


def record(db: sqlite3.Connection, event_key: str, row: dict, origin: str) -> None:
    kind = row["kind"]
    now = row["observed_at"]
    # Replayed broadcasts preserve their first observation. History can update fields on reconciliation.
    if origin == "event" and not Store.evidence(db, f"mp_{kind}", event_key, now, row):
        return
    store_presentation(db, row, now)
    record_key = f"history:{row['history_id']}" if row.get("history_id") else f"event:{event_key}"
    columns = {
        "kind": kind, "record_key": record_key, "first_observed": now,
        **{key: row.get(key) for key in (
            "history_id", "downloader", "info_hash", "occurred_at", "media_source", "media_id",
            "media_type", "title", "year", "action", "site_id", "site_name", "torrent_name",
            "search_size", "multiplier_ppm", "raw_volume_factor", "promotion_expires",
            "src", "dest", "transfer_mode", "success",
        )},
    }
    updates = []
    for col in columns:
        if col in {"kind", "record_key", "first_observed"}:
            continue
        incoming, saved = f"excluded.{col}", f"mp_observations.{col}"
        if origin == "event":
            incoming, saved = saved, incoming
        updates.append(f"{col}=COALESCE({incoming}, {saved})")
    fields = ", ".join(columns)
    placeholders = ", ".join(f":{col}" for col in columns)
    db.execute(
        f"INSERT INTO mp_observations ({fields}) VALUES ({placeholders}) "
        f"ON CONFLICT(kind, record_key) DO UPDATE SET {', '.join(updates)}", columns,
    )


def backfill(store: Store, kind: str, settings: Settings,
             now: int, stopping: Event, query: Callable | None = None) -> None:
    query = query if query is not None else HISTORY_SOURCES[kind]
    source = f"mp_{kind}_history"
    cutoff = now - settings.history_days * 86_400_000
    exhausted = False
    for page in range(1, MAX_PAGES + 1):
        if stopping.is_set():
            return
        response = query(page={"page": page, "count": PAGE_SIZE,
                               "sort": {"field": "date", "direction": "desc"}})
        if stopping.is_set():
            return
        with store.write() as db:
            for item in response.items:
                row = project_history(kind, item, now, settings.log_timezone)
                if row is None:
                    continue
                occurred_at = row["occurred_at"]
                if occurred_at is not None and occurred_at < cutoff:
                    exhausted = True
                    continue
                if scoped(db, row, settings):
                    record(db, "", row, "history")
            Store.cursor(db, source, str(page), now)
        if exhausted or not response.has_next:
            exhausted = True
            break
    with store.write() as db:
        if exhausted:
            db.execute("UPDATE source_gaps SET resolved_at=? WHERE source=? AND resolved_at IS NULL",
                       (now, source))
        else:
            Store.gap(db, source, "history_window_page_limit", now)
