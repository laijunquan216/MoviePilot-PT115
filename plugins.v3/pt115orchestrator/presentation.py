"""用于管理员工作台的只读展示证据。"""

import json
from pathlib import PurePosixPath
import re
import sqlite3
from urllib.parse import urlsplit


VIDEO = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".webm", ".iso", ".m4v", ".mpg", ".mpeg", ".rmvb", ".flv", ".vob"}
SUBTITLE = {".srt", ".ass", ".ssa", ".vtt", ".sup", ".idx", ".sub"}
AUDIO = {".aac", ".ac3", ".eac3", ".dts", ".dtshd", ".flac", ".mka", ".mp3", ".wav"}
RESOLUTION = re.compile(r"(?<![a-z0-9])(4320p|2160p|1080[pi]|720p|4k|8k)(?![a-z0-9])", re.I)
CODEC = re.compile(r"(?<![a-z0-9])(x26[45]|h[. ]?26[45]|hevc|avc|av1|vc-1)(?![a-z0-9])", re.I)


def file_role(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in VIDEO:
        return "video"
    if suffix in SUBTITLE:
        return "subtitle"
    if suffix in AUDIO:
        return "audio"
    if suffix == ".nfo":
        return "nfo"
    if suffix in {".md5", ".sfv", ".sha1", ".sha256"}:
        return "checksum"
    return "attachment"


def poster(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 400:
        return None
    if re.fullmatch(r"/[A-Za-z0-9._-]+\.(?:jpg|jpeg|png|webp)", value, re.I):
        return "https://image.tmdb.org/t/p/w185" + value
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (url.scheme == "https" and url.netloc == "image.tmdb.org" and not url.query and not url.fragment
            and re.fullmatch(r"/t/p/(?:w[0-9]+|original)/[A-Za-z0-9._-]+\.(?:jpg|jpeg|png|webp)", url.path, re.I)):
        return value
    return None


def evidence_key(downloader: str, info_hash: str) -> str:
    return json.dumps([downloader, info_hash], ensure_ascii=False)


def store_presentation(db: sqlite3.Connection, row: dict, now: int) -> None:
    payload = {key: row.get(key) for key in ("poster", "original_title") if row.get(key)}
    if row["kind"] != "download" or not payload or not row.get("downloader") or not row.get("info_hash"):
        return
    db.execute("""
        INSERT INTO evidence(source,event_key,observed_at,body) VALUES ('mp_presentation',?,?,?)
        ON CONFLICT(source,event_key) DO UPDATE SET body=json_patch(evidence.body,excluded.body),
            observed_at=excluded.observed_at
    """, (evidence_key(row["downloader"], row["info_hash"]), now, json.dumps(payload, ensure_ascii=False)))


def decorate_task(db: sqlite3.Connection, item: dict) -> None:
    identity = (item["downloader"], item["info_hash"])
    observed = db.execute("""
        SELECT title,year,torrent_name FROM mp_observations
        WHERE kind='download' AND downloader=? AND info_hash=?
        ORDER BY (title IS NOT NULL) DESC, first_observed DESC, record_key DESC LIMIT 1
    """, identity).fetchone()
    saved = db.execute("""
        SELECT body FROM evidence WHERE source='mp_presentation' AND event_key=?
    """, (evidence_key(*identity),)).fetchone()
    exact = json.loads(saved[0]) if saved else {}
    name = item.get("title") or (observed["torrent_name"] if observed else None) or ""
    resolution = RESOLUTION.search(name)
    codec = CODEC.search(name)
    item["media"] = {
        "title": observed["title"] if observed else None,
        "year": observed["year"] if observed else None,
        "original_title": exact.get("original_title"),
        "poster": exact.get("poster"),
        "resolution_hint": resolution.group().upper() if resolution else None,
        "codec_hint": codec.group().upper() if codec else None,
    }
