"""qBittorrent 只读任务及文件合同和 PT 计量。"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import PurePosixPath
import sqlite3
from threading import Event
from typing import Any
from urllib.parse import urlsplit

from app.sdk.services import DownloaderHelper
from qbittorrentapi import Client

from .config import Settings
from .moviepilot import field, normalized_hash, number, path, text
from .store import Store


MAX_TASKS = 40
MISSING_LIMIT = 3
DOWNLOADING = {"downloading", "stalleddl", "queueddl", "forceddl", "metadl", "forcedmetadl"}
PAUSED = {"pauseddl", "stoppeddl", "pausedup", "stoppedup"}
COMPLETION_STATES = {"uploading", "stalledup", "queuedup", "forcedup"} | PAUSED
UNCERTAIN_STATES = {"checkingdl", "checkingup", "checkingresumedata", "moving", "allocating"}


@dataclass(frozen=True)
class TorrentFile:
    key: str
    name: str
    full_path: str | None
    size: int | None
    selected: bool | None
    complete: bool | None


class QbReader:
    """构造观察专用客户端，避免宿主连接初始化同步下载器设置。"""

    def __init__(self, downloader: str) -> None:
        config = DownloaderHelper().get_config(downloader)
        if config is None or config.type != "qbittorrent" or not config.config:
            raise ValueError("配置的 qBittorrent 实例不可用")
        settings = config.config
        host = settings.get("host")
        if not isinstance(host, str) or not host.strip():
            raise ValueError("qBittorrent 实例缺少地址")
        host = host.strip()
        parsed = urlsplit(host if "://" in host else f"http://{host}")
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("qBittorrent 地址格式无效")
        api_key = settings.get("apikey")
        inherited_credentials = (
            (api_key, ("QBITTORRENTAPI_API_KEY",)),
            (settings.get("username"), ("QBITTORRENTAPI_USERNAME", "PYTHON_QBITTORRENTAPI_USERNAME")),
            (settings.get("password"), ("QBITTORRENTAPI_PASSWORD", "PYTHON_QBITTORRENTAPI_PASSWORD")),
        )
        if any(not value and any(os.environ.get(key) for key in names)
               for value, names in inherited_credentials):
            raise ValueError("qBittorrent 客户端存在非实例配置的凭据")
        self.client = Client(
            host=parsed.geturl(), port=settings.get("port"), username=settings.get("username"),
            password=settings.get("password"), api_key=api_key,
            REQUESTS_ARGS={"timeout": (2, 4), "allow_redirects": False, "verify": True},
            HTTPADAPTER_ARGS={"max_retries": 0}, FORCE_SCHEME_FROM_HOST=True,
        )

    def torrents(self, hashes: list[str]):
        return self.client.torrents_info(torrent_hashes=hashes)

    def all_torrents(self, *, limit: int = 500):
        """完整分页拉取 qBittorrent 全部种子快照，记录 last_snapshot_complete 防止截断/超时误标 MISSING。"""
        self.last_snapshot_complete = False
        step = max(1, int(limit or 500))
        collected: list[Any] = []
        seen_hashes: set[str] = set()
        offset = 0
        # 优先使用 limit+offset 分页；若旧版/精简客户端不支持 offset，回退单次 limit 并在满页时标不完整
        use_offset = True
        while True:
            try:
                if use_offset:
                    try:
                        batch = self.client.torrents_info(limit=step, offset=offset)
                    except TypeError:
                        use_offset = False
                        batch = self.client.torrents_info(limit=step)
                else:
                    batch = self.client.torrents_info(limit=step)
            except Exception:
                self.last_snapshot_complete = False
                raise
            if batch is None:
                self.last_snapshot_complete = False
                return None
            rows = list(batch)
            new_in_page = 0
            for raw in rows:
                ih = normalized_hash(field(raw, "hash"))
                if ih and ih not in seen_hashes:
                    seen_hashes.add(ih)
                    collected.append(raw)
                    new_in_page += 1
                elif not ih:
                    collected.append(raw)
            if not use_offset:
                # 客户端不支持 offset 分页：仅当返回数严格小于 limit 时才能确认快照完整
                self.last_snapshot_complete = len(rows) < step
                break
            if len(rows) < step:
                self.last_snapshot_complete = True
                break
            if new_in_page == 0:
                # S09/S14：客户端接受 offset 却重复返回同一满页（无新增 hash），快照视为不完整，禁止累计失踪
                self.last_snapshot_complete = False
                break
            offset += len(rows)
            if offset >= 50_000:
                self.last_snapshot_complete = False
                break
        return collected

    def files(self, info_hash: str):
        return self.client.torrents_files(torrent_hash=info_hash)


def _float_metric(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0 and value == value:
        return round(float(value), 4)
    return None


def _tracker_host(value: object) -> str | None:
    """仅提取 tracker 纯主机名，100% 剥离 passkey/token/userinfo/path/query/fragment。"""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().splitlines()[0].strip()
    # 先剥离任何 query/fragment，防止畸形 URL 在 urlsplit 阶段残留敏感串
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw if "://" in raw else f"http://{raw}")
        host = (parsed.hostname or "").strip().lower()
        if not host or any(ch in host for ch in ("@", "/", "?", "#", "=", "&", " ", "\t")):
            return None
        return host[:255]
    except ValueError:
        return None


def timestamp(value: object) -> int | None:
    seconds = number(value, minimum=1)
    return seconds * 1000 if seconds is not None and seconds <= 253402300799 else None


def file_projection(rows: Any, task: Any, settings: Settings) -> tuple[TorrentFile, ...] | None:
    if rows is None or len(rows) == 0:
        return None
    save = path(field(task, "save_path"))
    content = path(field(task, "content_path"))
    projected = {}
    seen_names = set()
    for row in rows:
        name = text(field(row, "name"))
        if name is None or "\\" in name:
            return None
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or relative == PurePosixPath("."):
            return None
        priority = number(field(row, "priority"))
        size = number(field(row, "size"))
        progress = field(row, "progress")
        progress = progress if type(progress) in (float, int) and 0 <= progress <= 1 else None
        index = number(field(row, "index"))
        key = f"id:{index}" if index is not None else f"path:{relative}"
        if key in projected or relative in seen_names:
            return None
        candidate = PurePosixPath(save) / relative if save else None
        if len(rows) == 1 and content and candidate != PurePosixPath(content):
            # A renamed single file can be trusted only inside the reported save directory.
            candidate = None
        if candidate is not None:
            candidate = settings.map_path(candidate)
        projected[key] = TorrentFile(key, str(relative), str(candidate) if candidate else None,
                                     size, None if priority is None else priority > 0,
                                     None if progress is None else progress == 1)
        seen_names.add(relative)
    return tuple(projected[key] for key in sorted(projected))


def _status(raw: str, files: tuple[TorrentFile, ...] | None, remaining: int | None) -> str:
    if raw in {"error", "missingfiles"}:
        return "ERROR"
    if raw in UNCERTAIN_STATES:
        return "UNKNOWN"
    if files and remaining == 0 and raw in COMPLETION_STATES:
        selected = [item for item in files if item.selected]
        if selected and all(item.selected is not None for item in files) and all(
            item.complete for item in selected
        ):
            return "COMPLETE" if len(selected) == len(files) else "SELECTION_COMPLETE"
    if raw in PAUSED:
        return "PAUSED"
    if raw in DOWNLOADING:
        return "DOWNLOADING"
    return "UNKNOWN"


def estimate(counted: int, multiplier: int | None) -> tuple[int, int] | None:
    """返回整数部分与百万分之一字节余数，供查询汇总后取整。"""
    return divmod(counted * multiplier, 1_000_000) if multiplier is not None else None


def _submission(db: sqlite3.Connection, downloader: str, info_hash: str,
                added: int | None, start: int, end: int) -> tuple[str | None, int | None]:
    candidates = db.execute(
        """
        SELECT site_name, multiplier_ppm, promotion_expires, action, first_observed, occurred_at
        FROM mp_observations WHERE kind='download' AND downloader=? AND info_hash=?
        """, (downloader, info_hash),
    ).fetchall()
    sites = {row["site_name"] for row in candidates if row["site_name"]}
    site = next(iter(sites)) if len(sites) == 1 else None
    distinct = [row for row in candidates if row["action"] is not None]
    if site is None or added is None or len(distinct) != 1:
        return site, None
    row = distinct[0]
    accepted = row["occurred_at"] or row["first_observed"]
    if (row["action"] != "created" or row["site_name"] != site
            or abs(added - accepted) > 600_000 or start < added
            or (row["promotion_expires"] is not None and end > row["promotion_expires"])):
        return site, None
    return site, row["multiplier_ppm"]


def observe(db: sqlite3.Connection, downloader: str, info_hash: str, raw: Any,
            files: tuple[TorrentFile, ...] | None, now: int) -> None:
    previous = db.execute(
        "SELECT * FROM torrent_tasks WHERE downloader=? AND info_hash=? ORDER BY generation DESC LIMIT 1",
        (downloader, info_hash),
    ).fetchone()
    if raw is None:
        if previous is not None:
            missing = previous["missing_count"] + 1
            db.execute("UPDATE torrent_tasks SET missing_count=?, status=? WHERE id=?",
                       (missing, "MISSING" if missing >= MISSING_LIMIT else "UNKNOWN", previous["id"]))
        return
    added = timestamp(field(raw, "added_on"))
    generation = previous["generation"] if previous is not None else 1
    if previous is not None and (
        (added is not None and previous["added_at"] is not None and added != previous["added_at"])
        or (previous["missing_count"] >= MISSING_LIMIT
            and (added is None or previous["added_at"] is None))
    ):
        db.execute("UPDATE torrent_tasks SET status='MISSING' WHERE id=?", (previous["id"],))
        generation += 1
        previous = None
    raw_state = (text(field(raw, "state"), 32) or "").lower()
    status = _status(raw_state, files, number(field(raw, "amount_left")))
    total = number(field(raw, "total_size"))
    selected = number(field(raw, "size"))
    completed = number(field(raw, "completed"))
    downloaded = number(field(raw, "downloaded"))
    uploaded = number(field(raw, "uploaded"))
    ratio = _float_metric(field(raw, "ratio"))
    seeding_time = number(field(raw, "seeding_time"))
    time_active = number(field(raw, "time_active"))
    tracker = _tracker_host(field(raw, "tracker"))
    tags_raw = field(raw, "tags")
    tags = text(tags_raw, 512) if isinstance(tags_raw, str) else None
    category = text(field(raw, "category"), 256)
    save_path = path(field(raw, "save_path"))
    if selected is not None and total is not None and selected > total:
        selected = None
    if completed is not None and (selected is None or completed > selected):
        completed = None
    finished = timestamp(field(raw, "completion_on"))
    manifest = None
    if files:
        manifest = hashlib.sha256(json.dumps([
            (f.key, f.name, f.full_path, f.size, f.selected) for f in files
        ], ensure_ascii=False).encode()).hexdigest()
    first_active = now if status == "DOWNLOADING" else None
    first_complete = now if status in {"COMPLETE", "SELECTION_COMPLETE"} else None
    task_id = db.execute(
        """
        INSERT INTO torrent_tasks(downloader, info_hash, generation, title, status, last_seen,
                                  added_at, completed_at, first_active, first_complete,
                                  tracker_host, tags, category, save_path,
                                  uploaded_bytes, ratio, seeding_time_sec, time_active_sec)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(downloader, info_hash, generation) DO UPDATE SET
          title=COALESCE(excluded.title, torrent_tasks.title), status=excluded.status,
          last_seen=excluded.last_seen, missing_count=0,
          added_at=COALESCE(excluded.added_at, torrent_tasks.added_at),
          completed_at=excluded.completed_at,
          first_active=COALESCE(torrent_tasks.first_active, excluded.first_active),
          first_complete=COALESCE(torrent_tasks.first_complete, excluded.first_complete),
          tracker_host=COALESCE(excluded.tracker_host, torrent_tasks.tracker_host),
          tags=COALESCE(excluded.tags, torrent_tasks.tags),
          category=COALESCE(excluded.category, torrent_tasks.category),
          save_path=COALESCE(excluded.save_path, torrent_tasks.save_path),
          uploaded_bytes=COALESCE(excluded.uploaded_bytes, torrent_tasks.uploaded_bytes),
          ratio=COALESCE(excluded.ratio, torrent_tasks.ratio),
          seeding_time_sec=COALESCE(excluded.seeding_time_sec, torrent_tasks.seeding_time_sec),
          time_active_sec=COALESCE(excluded.time_active_sec, torrent_tasks.time_active_sec)
        RETURNING id
        """,
        (downloader, info_hash, generation, text(field(raw, "name")), status, now,
         added, finished, first_active, first_complete,
         tracker, tags, category, save_path, uploaded, ratio, seeding_time, time_active),
    ).fetchone()[0]
    prior = db.execute("SELECT * FROM download_samples WHERE task_id=? ORDER BY id DESC LIMIT 1",
                       (task_id,)).fetchone()
    revision = (prior["revision"] + (manifest != prior["manifest"])) if prior else 1
    unchanged = (
        prior is not None and previous["missing_count"] == 0
        and (prior["manifest"], prior["status"], prior["total_bytes"], prior["selected_bytes"],
             prior["completed_bytes"], prior["downloaded_bytes"],
             prior["uploaded_bytes"], prior["seeding_time_sec"])
        == (manifest, status, total, selected, completed, downloaded, uploaded, seeding_time)
    )
    if files:
        db.executemany(
            """
            INSERT INTO task_files(task_id, file_key, revision, name, full_path, size, selected, complete)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id, file_key, revision) DO UPDATE SET complete=excluded.complete
            WHERE task_files.complete IS NOT excluded.complete
            """, [(task_id, f.key, revision, f.name, f.full_path, f.size, f.selected, f.complete) for f in files],
        )
    if unchanged:
        return
    sample_id = db.execute(
        """
        INSERT INTO download_samples(task_id, observed_at, revision, manifest, status, total_bytes,
                                     selected_bytes, completed_bytes, downloaded_bytes,
                                     uploaded_bytes, ratio, seeding_time_sec, time_active_sec)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
        """, (task_id, now, revision, manifest, status, total, selected, completed, downloaded,
              uploaded, ratio, seeding_time, time_active),
    ).fetchone()[0]
    baseline = prior is None
    counted = completed if baseline else None
    if prior and completed is not None and prior["completed_bytes"] is not None:
        counted = max(0, completed - prior["completed_bytes"])
    site, multiplier = _submission(db, downloader, info_hash, added,
                                   previous["last_seen"] if previous is not None else now, now)
    counter_ok = (prior is not None and counted is not None and prior["downloaded_bytes"] is not None
                  and downloaded is not None and downloaded - prior["downloaded_bytes"] == counted)
    attributable = (
        not baseline and manifest is not None and revision == prior["revision"] and counter_ok
        and previous["missing_count"] == 0
        and status not in {"UNKNOWN", "ERROR"} and prior["status"] not in {"UNKNOWN", "ERROR"}
    )
    attribution = "baseline" if baseline else "known" if attributable and multiplier is not None else "unknown"
    if baseline or counted or counted is None:
        value = estimate(counted, multiplier) if attribution == "known" else None
        db.execute(
            """
            INSERT INTO pt_usage(sample_id, site_name, counted_bytes, multiplier_ppm, estimated_bytes,
                                 estimated_remainder, attribution)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sample_id, site, counted, multiplier if attributable else None,
             value[0] if value else None, value[1] if value else None, attribution),
        )


def poll(store: Store, downloader: str, settings: Settings, now: int, stopping: Event,
         reader_factory=QbReader, *, include_all_torrents: bool = False) -> None:
    source = f"qb:{downloader}"
    with store.read() as db:
        cursor = db.execute("SELECT cursor FROM source_streams WHERE name=?", (source,)).fetchone()
        selection = """
            SELECT DISTINCT info_hash FROM mp_observations
            WHERE kind='download' AND downloader=? AND info_hash>? ORDER BY info_hash LIMIT ?
        """
        hashes = [row[0] for row in db.execute(selection, (downloader, cursor[0] if cursor else "", MAX_TASKS))]
        if not hashes and cursor and cursor[0]:
            hashes = [row[0] for row in db.execute(selection, (downloader, "", MAX_TASKS))]
    if not hashes and not include_all_torrents:
        return
    if stopping.is_set():
        return
    reader = reader_factory(downloader)
    tasks: dict[str, Any] = {}
    snapshot_complete = True
    if include_all_torrents and callable(getattr(type(reader), "all_torrents", None)):
        all_resp = reader.all_torrents()
        if all_resp is None:
            raise ValueError("qBittorrent 全量任务查询无有效响应")
        snapshot_complete = bool(getattr(reader, "last_snapshot_complete", True))
        for raw in all_resp:
            ih = normalized_hash(field(raw, "hash"))
            if ih:
                tasks[ih] = raw
        # 采集快照不完整（如截断或客户端不支持 offset 分页）时，只更新已采到的种子，严禁对未采到的种子累计 missing_count
        target_hashes = sorted(set(hashes) | set(tasks.keys())) if snapshot_complete else sorted(tasks.keys())
    else:
        response = reader.torrents(hashes)
        if response is None:
            raise ValueError("qBittorrent 任务查询无有效响应")
        tasks = {normalized_hash(field(raw, "hash")): raw for raw in response}
        if not tasks.keys() <= set(hashes) or len(tasks) != len(response):
            raise ValueError("qBittorrent 任务查询返回重复或未请求的身份")
        target_hashes = hashes
    for info_hash in target_hashes:
        if stopping.is_set():
            return
        raw = tasks.get(info_hash)
        files = None
        if raw is not None:
            try:
                files = file_projection(reader.files(info_hash), raw, settings)
            except Exception:
                files = None
        if stopping.is_set():
            return
        with store.write() as db:
            observe(db, downloader, info_hash, raw, files, now)
            file_source = f"{source}:{info_hash}"
            if raw is not None and files is None:
                Store.gap(db, file_source, "file_manifest_unavailable", now)
            elif files is not None:
                db.execute("UPDATE source_gaps SET resolved_at=? WHERE source=? AND resolved_at IS NULL",
                           (now, file_source))
            db.execute(
                "UPDATE source_gaps SET resolved_at=? WHERE source=? AND reason='read_failed' AND resolved_at IS NULL",
                (now, source),
            )
            Store.cursor(db, source, info_hash, now)
