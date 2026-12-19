"""115 资源库账本与大包扫描三态筛选引擎（新增入库 / 洗版替换 / 留在原大包）。"""
from __future__ import annotations

from collections import deque
from pathlib import Path, PurePosixPath
import re
from time import sleep, time
from typing import Callable

from .cloud_provider import configured_storages
from .core_config import CoreLoopConfig
from .core_mp_adapter import MPNativeAdapter, load_mp_transfer_history_index
from .package_groups import _VIDEOS

_VIDEO_EXTS = _VIDEOS | {"ts", "m2ts", "flv", "wmv", "rmvb", "iso"}
DEFAULT_SCAN_THROTTLE_SECONDS = 0.35
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
DEFAULT_MAX_RETRIES = 3
MAX_LIVE_SCAN_DIRS = 50000
MAX_LIVE_SCAN_FILES = 200000

_CHINESE_LANGS = frozenset({"zh", "cn", "zh-cn", "zh-tw", "zh-hk", "yue", "wuu", "cmn"})
_CHINESE_CATEGORY_HINTS = ("华语", "国产", "大陆", "港台", "中国")
_RES_PATTERNS = (
    (4320, re.compile(r"(?<![0-9])(4320p|8k)(?![a-z0-9])", re.IGNORECASE)),
    (2160, re.compile(r"(?<![0-9])(2160p|4k|uhd)(?![a-z0-9])", re.IGNORECASE)),
    (1080, re.compile(r"(?<![0-9])(1080p|1080i|fhd)(?![a-z0-9])", re.IGNORECASE)),
    (720, re.compile(r"(?<![0-9])(720p)(?![a-z0-9])", re.IGNORECASE)),
    (576, re.compile(r"(?<![0-9])(576p|576i)(?![a-z0-9])", re.IGNORECASE)),
    (480, re.compile(r"(?<![0-9])(480p|480i)(?![a-z0-9])", re.IGNORECASE)),
)


def extract_resolution(path_or_name: str) -> int:
    """从文件名或完整路径中提取分辨率等级（4320/2160/1080/720/576/480，未知返回 0）。"""
    text = str(path_or_name or "")
    for level, pattern in _RES_PATTERNS:
        if pattern.search(text):
            return level
    return 0


def resolution_label(level: int) -> str:
    return {
        4320: "8K",
        2160: "4K/2160p",
        1080: "1080p",
        720: "720p",
        576: "576p",
        480: "480p",
    }.get(int(level or 0), "未知分辨率")


def is_chinese_original(recognition: dict | None) -> bool:
    """判断 TMDB 识别结果是否为华语原声影视（用于自动补充中文字幕匹配）。"""
    if not isinstance(recognition, dict):
        return False
    lang = str(recognition.get("original_language") or "").strip().lower()
    if not lang:
        mi = recognition.get("mediainfo")
        if mi is not None:
            lang = str(
                getattr(mi, "original_language", None)
                or (getattr(mi, "tmdb_info", None) or {}).get("original_language", "")
                or ""
            ).strip().lower()
    if lang in _CHINESE_LANGS or lang.startswith("zh-"):
        return True
    category = str(recognition.get("category") or "")
    return any(hint in category for hint in _CHINESE_CATEGORY_HINTS)


def _evaluate_priority_with_compat(
    adapter: MPNativeAdapter,
    name: str,
    *,
    rule_group: str,
    size: int,
    recognition: dict,
    parent_name: str,
) -> tuple[dict | None, bool]:
    """调用 MP 原生优先级规则组求值；对华语原声影视自动补充中文字幕匹配能力。"""
    prio = adapter.evaluate_priority(
        name,
        rule_group=rule_group,
        size=size,
        mediainfo=recognition.get("mediainfo"),
        description=parent_name,
    )
    chinese_orig = is_chinese_original(recognition)
    if not chinese_orig:
        return prio, False

    augmented_desc = f"{parent_name} 中字 CHS".strip()
    augmented_name = f"{name} 中字 CHS"
    prio_zh = adapter.evaluate_priority(
        name,
        rule_group=rule_group,
        size=size,
        mediainfo=recognition.get("mediainfo"),
        description=augmented_desc,
    )
    if prio_zh is None or (prio is not None and int(prio_zh.get("pri_order") or 0) <= int(prio.get("pri_order") or 0)):
        # 兼容自定义测试/离线求值函数仅检查 file_name 的场景
        prio_zh_name = adapter.evaluate_priority(
            augmented_name,
            rule_group=rule_group,
            size=size,
            mediainfo=recognition.get("mediainfo"),
            description=augmented_desc,
        )
        if prio_zh_name is not None and (
            prio_zh is None or int(prio_zh_name.get("pri_order") or 0) > int(prio_zh.get("pri_order") or 0)
        ):
            prio_zh = prio_zh_name
    if prio_zh is not None and (prio is None or int(prio_zh.get("pri_order") or 0) > int(prio.get("pri_order") or 0)):
        return prio_zh, True
    return prio, True

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS core_library_ledger (
    work_key TEXT PRIMARY KEY,
    media_type TEXT NOT NULL,
    tmdb_id TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    season INTEGER,
    episode INTEGER,
    object_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    pickcode TEXT NOT NULL DEFAULT '',
    sha1 TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    cloud_path TEXT NOT NULL,
    rule_group TEXT NOT NULL DEFAULT '',
    priority_rank INTEGER NOT NULL DEFAULT 999,
    priority_label TEXT NOT NULL DEFAULT '未命中',
    pri_order INTEGER NOT NULL DEFAULT 0,
    strm_path TEXT NOT NULL DEFAULT '',
    strm_status TEXT NOT NULL DEFAULT 'missing',
    category TEXT NOT NULL DEFAULT '',
    poster_url TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
)
"""

_LEDGER_EXTRA_COLUMNS = (
    ("category", "TEXT NOT NULL DEFAULT ''"),
    ("poster_url", "TEXT NOT NULL DEFAULT ''"),
    ("original_name", "TEXT NOT NULL DEFAULT ''"),
)


def ensure_ledger_schema(db) -> None:
    """向后兼容增量迁移 core_library_ledger 新增列（category / poster_url / original_name）。"""
    db.execute(_LEDGER_DDL)
    existing_cols = {row[1] for row in db.execute("PRAGMA table_info(core_library_ledger)").fetchall()}
    for col_name, col_def in _LEDGER_EXTRA_COLUMNS:
        if col_name not in existing_cols:
            db.execute(f"ALTER TABLE core_library_ledger ADD COLUMN {col_name} {col_def}")


def infer_category_from_path(cloud_path: str, library_roots: tuple[str, ...]) -> str:
    """从 115 路径结构推断二级分类（如 /影视资源/电影/华语电影/片名/文件.mkv -> 华语电影）。"""
    cp = PurePosixPath(str(cloud_path or ""))
    top_folders = {"电影", "电视剧", "动漫", "综艺"}
    for root in library_roots:
        rp = PurePosixPath(root)
        if cp.is_relative_to(rp):
            rel = [p for p in cp.relative_to(rp).parts if p and p != "/"]
            # rel 形态: [一级, 二级, 影片目录, 文件] 或 [动漫, 番剧目录, Season 1, 文件]
            if len(rel) >= 4 and rel[0] in top_folders and not rel[1].lower().startswith("season"):
                return rel[1]
            if len(rel) >= 3 and rel[0] in ("动漫", "综艺"):
                return rel[0]
            if len(rel) >= 3 and rp.name in top_folders and not rel[0].lower().startswith("season"):
                return rel[0]
    return ""


def _lookup_transfer_meta(
    transfer_index: dict | None,
    *,
    cloud_path: str,
    work_key: str,
    media_type: str,
    tmdb_id: str,
) -> dict:
    if not isinstance(transfer_index, dict):
        return {"original_name": "", "category": "", "poster_url": ""}
    by_dest = transfer_index.get("by_dest") or {}
    by_work = transfer_index.get("by_work") or {}
    by_series = transfer_index.get("by_series") or {}

    clean_path = str(PurePosixPath(cloud_path)) if cloud_path else ""
    fname = PurePosixPath(clean_path).name if clean_path else ""
    hit = by_dest.get(clean_path) or by_work.get(work_key) or (by_dest.get(fname) if fname else None) or {}
    series_hit = by_series.get(f"{media_type}:{tmdb_id}") or {}
    return {
        "original_name": str(hit.get("original_name") or ""),
        "category": str(hit.get("category") or series_hit.get("category") or ""),
        "poster_url": str(hit.get("poster_url") or series_hit.get("poster_url") or ""),
    }


def build_work_key(recognition: dict) -> str | None:
    media_type = recognition.get("media_type")
    tmdb_id = str(recognition.get("tmdb_id") or "").strip()
    if media_type not in ("movie", "tv") or not tmdb_id:
        return None
    if media_type == "tv":
        season = recognition.get("season")
        episode = recognition.get("episode")
        if season is None or episode is None:
            return None
        return f"tv:{tmdb_id}:S{int(season):02d}E{int(episode):02d}"
    return f"movie:{tmdb_id}"


def is_video_file(name: str) -> bool:
    return PurePosixPath(name).suffix.lstrip(".").lower() in _VIDEO_EXTS


def compute_local_strm_path(cloud_path: str, library_roots: tuple[str, ...], local_strm_root: str) -> str:
    if not local_strm_root:
        return ""
    cp = PurePosixPath(cloud_path)
    rel = None
    for root in library_roots:
        rp = PurePosixPath(root)
        if cp.is_relative_to(rp):
            rel = cp.relative_to(rp)
            break
    if rel is None:
        rel = PurePosixPath(cp.name)
    out = PurePosixPath(local_strm_root) / rel
    return str(out.with_name(f"{out.name}.strm") if out.suffix.lower() == ".iso" else out.with_suffix(".strm"))


def _pick_library_root(media_type: str, library_roots: tuple[str, ...]) -> str:
    if not library_roots:
        return "/媒体库"
    if len(library_roots) == 1:
        return library_roots[0]
    hint = "剧" if media_type == "tv" else "电影"
    for root in library_roots:
        if hint in root:
            return root
    return library_roots[0]


def _resolve_u115_storage_id(storage: str) -> str:
    clean = str(storage or "").strip()
    if not clean:
        return ""
    try:
        entries = configured_storages()
    except Exception:
        return clean
    by_id = {entry["id"]: entry["id"] for entry in entries if entry.get("id")}
    by_name = {entry.get("name"): entry["id"] for entry in entries if entry.get("id") and entry.get("name")}
    return by_id.get(clean) or by_name.get(clean) or clean


def scan_115_roots_live(
    storage: str,
    roots: tuple[str, ...] | list[str],
    *,
    throttle_seconds: float = DEFAULT_SCAN_THROTTLE_SECONDS,
    max_dirs: int = MAX_LIVE_SCAN_DIRS,
    max_files: int = MAX_LIVE_SCAN_FILES,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    get_item_fn: Callable[[str, Path], object] | None = None,
    list_files_fn: Callable[[object], list | None] | None = None,
    sleep_fn: Callable[[float], None] = sleep,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
) -> tuple[list[dict], dict]:
    """通过 MP 原生 StorageChain 实时递归扫描 115 目录，带防风控节流、限流退避重试与明确诊断信息。"""
    clean_roots = [str(r).strip() for r in (roots or ()) if str(r).strip()]
    stats: dict[str, object] = {
        "storage": str(storage or "").strip(),
        "scanned_roots": clean_roots,
        "scanned_dirs": 0,
        "scanned_files": 0,
        "video_files": 0,
        "missing_roots": [],
        "failed_dirs": [],
        "retried_calls": 0,
        "errors": [],
        "truncated": False,
        "reason": "",
        "real_115_writes": 0,
    }
    if not stats["storage"]:
        stats["reason"] = "未配置 115 存储实例，请先在「通用配置」中选择 115 存储实例并保存"
        return [], stats
    if not clean_roots:
        stats["reason"] = "未配置待扫描的 115 目录，请先在「通用配置」中添加目录并保存"
        return [], stats

    resolved_storage = _resolve_u115_storage_id(str(stats["storage"]))
    stats["storage"] = resolved_storage

    if get_item_fn is None or list_files_fn is None:
        from app.chain.storage import StorageChain
        from app.schemas.file import FileItem

        chain = StorageChain()

        def _default_get_item(sid: str, p: Path):
            if str(p) == "/":
                return FileItem(storage=sid, path="/", type="dir", fileid="0")
            try:
                item = chain.get_file_item_strict(sid, p)
                if item is not None:
                    return item
            except Exception:
                pass
            return chain.get_file_item(sid, p)

        def _default_list_files(dir_item):
            return chain.list_files(dir_item, recursion=False)

        get_item_fn = get_item_fn or _default_get_item
        list_files_fn = list_files_fn or _default_list_files

    videos: list[dict] = []
    seen_dirs: set[str] = set()
    api_calls = 0

    def _pace() -> None:
        nonlocal api_calls
        if api_calls > 0 and throttle_seconds > 0:
            sleep_fn(throttle_seconds)
        api_calls += 1

    def _call_with_retry(fn, *args, require_list: bool = False):
        last_exc: Exception | None = None
        attempts = max(1, int(max_retries) + 1)
        for attempt in range(attempts):
            if cancel_event is not None and cancel_event.is_set():
                return None, None
            if attempt > 0:
                stats["retried_calls"] = int(stats["retried_calls"]) + 1
                backoff = retry_backoff_seconds * (2 ** (attempt - 1))
                if backoff > 0:
                    sleep_fn(backoff)
            else:
                _pace()
            try:
                val = fn(*args)
            except Exception as exc:
                last_exc = exc
                continue
            if require_list and not isinstance(val, list):
                last_exc = RuntimeError("115 返回空响应（可能触发限流或登录失效）")
                continue
            return val, None
        return None, last_exc

    for root_path in clean_roots:
        if cancel_event is not None and cancel_event.is_set():
            break
        root_item, root_err = _call_with_retry(get_item_fn, resolved_storage, Path(root_path), require_list=False)
        if root_err is not None:
            stats["failed_dirs"].append(root_path)
            stats["errors"].append(f"读取目录 {root_path} 失败（已重试 {max_retries} 次）：{root_err}")
            continue
        if root_item is None or getattr(root_item, "type", "") != "dir":
            stats["missing_roots"].append(root_path)
            continue

        queue: deque = deque([root_item])
        while queue:
            if cancel_event is not None and cancel_event.is_set():
                break
            if stats["scanned_dirs"] >= max_dirs or len(videos) >= max_files:
                stats["truncated"] = True
                for remaining in queue:
                    rem_path = str(getattr(remaining, "path", "") or "").rstrip("/") or "/"
                    if rem_path not in stats["failed_dirs"]:
                        stats["failed_dirs"].append(rem_path)
                break
            current = queue.popleft()
            cur_path = str(getattr(current, "path", "") or "").rstrip("/") or "/"
            cur_key = f"{getattr(current, 'fileid', '')}:{cur_path}"
            if cur_key in seen_dirs:
                continue
            seen_dirs.add(cur_key)

            rows, list_err = _call_with_retry(list_files_fn, current, require_list=True)
            if list_err is not None or not isinstance(rows, list):
                stats["failed_dirs"].append(cur_path)
                stats["errors"].append(f"列举目录 {cur_path} 失败（已重试 {max_retries} 次）：{list_err}")
                continue
            stats["scanned_dirs"] = int(stats["scanned_dirs"]) + 1

            for row in rows:
                row_type = getattr(row, "type", "")
                raw_path = str(getattr(row, "path", "") or "")
                clean_path = raw_path.rstrip("/") or "/"
                row_name = str(getattr(row, "name", "") or PurePosixPath(clean_path).name)
                if row_type == "dir":
                    queue.append(row)
                elif row_type == "file":
                    stats["scanned_files"] = int(stats["scanned_files"]) + 1
                    if is_video_file(row_name):
                        fid = str(getattr(row, "fileid", "") or "")
                        sha1_val = getattr(row, "sha1", None)
                        videos.append({
                            "id": fid or clean_path,
                            "provider_id": fid,
                            "kind": "file",
                            "path": clean_path,
                            "name": row_name,
                            "size": int(getattr(row, "size", 0) or 0),
                            "sha1": str(sha1_val or "").lower(),
                            "pickcode": str(getattr(row, "pickcode", "") or ""),
                        })
                        stats["video_files"] = len(videos)
            if on_progress is not None:
                on_progress({
                    "scanned_dirs": stats["scanned_dirs"],
                    "scanned_files": stats["scanned_files"],
                    "video_files": stats["video_files"],
                    "current_path": cur_path,
                    "message": f"正在递归扫描 115 目录：{cur_path}（已扫 {stats['scanned_dirs']} 目录，发现 {stats['video_files']} 个视频）",
                })

    if len(videos) == 0:
        if stats["errors"]:
            stats["reason"] = f"扫描过程中出现异常：{stats['errors'][0]}"
        elif stats["missing_roots"]:
            stats["reason"] = f"115 云端未找到以下目录：{', '.join(stats['missing_roots'])}，请检查「通用配置」中的路径是否正确"
        elif int(stats["scanned_dirs"]) == 0:
            stats["reason"] = "未能扫描到任何 115 目录，请确认 115 存储实例已登录且目录配置正确"
        elif int(stats["scanned_files"]) == 0:
            stats["reason"] = f"已实时扫描 {stats['scanned_dirs']} 个目录，但目录下暂无任何文件"
        else:
            stats["reason"] = (
                f"已实时扫描 {stats['scanned_dirs']} 个目录（共 {stats['scanned_files']} 个文件），"
                "但未发现支持的视频文件（.mkv/.mp4/.ts/.iso 等）"
            )
    return videos, stats


def collect_library_ledger_entries(
    library_files: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    now: int | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    transfer_index: dict | None = None,
    existing_ledger: dict[str, dict] | None = None,
) -> tuple[dict[str, dict], int]:
    """仅执行视频识别、关联 MP 整理历史还原原名/分类/海报、优先级求值与 STRM 检测，不持有数据库锁。"""
    stamp = int(time() * 1000) if now is None else int(now)
    best_by_work: dict[str, dict] = {}
    unrecognized = 0
    processed = 0
    total_candidates = len(library_files)
    t_index = transfer_index if transfer_index is not None else load_mp_transfer_history_index()
    prev_map = existing_ledger or {}

    for raw in library_files:
        if cancel_event is not None and cancel_event.is_set():
            break
        if raw.get("kind", "file") != "file":
            continue
        cloud_path = str(raw.get("path") or raw.get("cloud_path") or "")
        name = str(raw.get("name") or PurePosixPath(cloud_path).name)
        if not cloud_path or not is_video_file(name):
            continue
        processed += 1
        rec = adapter.recognize(cloud_path)
        work_key = build_work_key(rec) if rec else None
        if not rec or not work_key:
            unrecognized += 1
            if on_progress is not None:
                on_progress({
                    "processed_files": processed,
                    "total_files": total_candidates,
                    "recognized": len(best_by_work),
                    "unrecognized": unrecognized,
                    "current_path": cloud_path,
                    "message": f"正在识别入账本 ({processed}/{total_candidates})：{name}",
                })
            continue
        size = int(raw.get("size") or 0)
        parent_name = PurePosixPath(cloud_path).parent.name
        prev_row = prev_map.get(work_key) or {}
        t_meta = _lookup_transfer_meta(
            t_index,
            cloud_path=cloud_path,
            work_key=work_key,
            media_type=rec["media_type"],
            tmdb_id=str(rec["tmdb_id"]),
        )
        # 优先保留 PT115 自己迁移记录的原大包文件名，其次关联 MP TransferHistory 的 src 原始文件名
        original_name = str(prev_row.get("original_name") or t_meta.get("original_name") or "").strip()

        prio, _ = _evaluate_priority_with_compat(
            adapter,
            name,
            rule_group=config.priority_rule_group,
            size=size,
            recognition=rec,
            parent_name=parent_name,
        )
        if original_name and original_name != name:
            prio_orig, _ = _evaluate_priority_with_compat(
                adapter,
                original_name,
                rule_group=config.priority_rule_group,
                size=size,
                recognition=rec,
                parent_name=parent_name,
            )
            if prio_orig is not None and (
                prio is None or int(prio_orig.get("pri_order") or 0) > int(prio.get("pri_order") or 0)
            ):
                prio = prio_orig

        pri_order = int(prio["pri_order"]) if prio else 0
        rank = int(prio["rank"]) if prio else 999
        label = str(prio["label"]) if prio else "未命中"
        strm_path = compute_local_strm_path(cloud_path, config.u115_library_roots, config.local_strm_root)
        strm_status = "present" if (strm_path and Path(strm_path).is_file()) else "missing"

        rec_cat = str(rec.get("category") or "").strip("/")
        if "/" in rec_cat:
            rec_cat = rec_cat.split("/")[-1]
        inferred_cat = infer_category_from_path(cloud_path, config.u115_library_roots)
        category = str(
            t_meta.get("category")
            or prev_row.get("category")
            or inferred_cat
            or rec_cat
            or ""
        ).strip("/")
        poster_url = str(
            t_meta.get("poster_url")
            or rec.get("poster_url")
            or prev_row.get("poster_url")
            or ""
        ).strip()

        entry = {
            "work_key": work_key,
            "media_type": rec["media_type"],
            "tmdb_id": str(rec["tmdb_id"]),
            "title": str(rec.get("title") or name),
            "year": rec.get("year"),
            "season": rec.get("season"),
            "episode": rec.get("episode"),
            "object_id": str(raw.get("id", raw.get("object_id", raw.get("provider_id", "")))),
            "provider_id": str(raw.get("provider_id") or raw.get("id", "")),
            "pickcode": str(raw.get("pickcode") or ""),
            "sha1": str(raw.get("sha1") or "").lower(),
            "size": size,
            "cloud_path": cloud_path,
            "rule_group": config.priority_rule_group,
            "priority_rank": rank,
            "priority_label": label,
            "pri_order": pri_order,
            "strm_path": strm_path,
            "strm_status": strm_status,
            "category": category,
            "poster_url": poster_url,
            "original_name": original_name,
            "updated_at": stamp,
        }
        prev = best_by_work.get(work_key)
        if prev is None or entry["pri_order"] > prev["pri_order"]:
            best_by_work[work_key] = entry
        if on_progress is not None:
            on_progress({
                "processed_files": processed,
                "total_files": total_candidates,
                "recognized": len(best_by_work),
                "unrecognized": unrecognized,
                "current_path": cloud_path,
                "message": f"正在识别入账本 ({processed}/{total_candidates})：{entry['title']}",
            })
    return best_by_work, unrecognized


def persist_library_ledger_entries(
    store,
    best_by_work: dict[str, dict],
    *,
    unrecognized: int,
    rule_group: str,
) -> dict:
    with store.write() as db:
        ensure_ledger_schema(db)
        for entry in best_by_work.values():
            db.execute(
                """
                INSERT INTO core_library_ledger(
                    work_key, media_type, tmdb_id, title, year, season, episode,
                    object_id, provider_id, pickcode, sha1, size, cloud_path,
                    rule_group, priority_rank, priority_label, pri_order,
                    strm_path, strm_status, category, poster_url, original_name, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(work_key) DO UPDATE SET
                    title=excluded.title, year=excluded.year,
                    object_id=excluded.object_id, provider_id=excluded.provider_id,
                    pickcode=excluded.pickcode, sha1=excluded.sha1, size=excluded.size,
                    cloud_path=excluded.cloud_path, rule_group=excluded.rule_group,
                    priority_rank=excluded.priority_rank, priority_label=excluded.priority_label,
                    pri_order=excluded.pri_order, strm_path=excluded.strm_path,
                    strm_status=excluded.strm_status,
                    category=CASE WHEN excluded.category<>'' THEN excluded.category ELSE core_library_ledger.category END,
                    poster_url=CASE WHEN excluded.poster_url<>'' THEN excluded.poster_url ELSE core_library_ledger.poster_url END,
                    original_name=CASE WHEN excluded.original_name<>'' THEN excluded.original_name ELSE core_library_ledger.original_name END,
                    updated_at=excluded.updated_at
                """,
                (
                    entry["work_key"], entry["media_type"], entry["tmdb_id"], entry["title"],
                    entry["year"], entry["season"], entry["episode"],
                    entry["object_id"], entry["provider_id"], entry["pickcode"], entry["sha1"],
                    entry["size"], entry["cloud_path"], entry["rule_group"],
                    entry["priority_rank"], entry["priority_label"], entry["pri_order"],
                    entry["strm_path"], entry["strm_status"],
                    entry.get("category", ""), entry.get("poster_url", ""), entry.get("original_name", ""),
                    entry["updated_at"],
                ),
            )
    return {
        "indexed": len(best_by_work),
        "unrecognized": unrecognized,
        "rule_group": rule_group,
        "real_115_writes": 0,
    }


def sync_library_ledger(
    store,
    library_files: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    now: int | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    transfer_index: dict | None = None,
) -> dict:
    """将 115 资源库已索引文件同步至资源库账本，记录命中优先级档位、原始文件名、分类、海报与本地 STRM 状态。"""
    existing_by_work, _ = _load_ledger_maps(store)
    best_by_work, unrecognized = collect_library_ledger_entries(
        library_files,
        config,
        adapter,
        now=now,
        on_progress=on_progress,
        cancel_event=cancel_event,
        transfer_index=transfer_index,
        existing_ledger=existing_by_work,
    )
    return persist_library_ledger_entries(
        store, best_by_work, unrecognized=unrecognized, rule_group=config.priority_rule_group,
    )


def list_library_ledger(
    store,
    *,
    media_type: str = "",
    category: str = "",
    query: str = "",
    page: int = 1,
    page_size: int = 50,
    grouped: bool = False,
) -> dict:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {
                "total": 0, "total_works": 0, "total_movies": 0, "total_episodes": 0,
                "page": page, "page_size": page_size, "total_pages": 0, "grouped": grouped,
                "categories_by_type": {"movie": [], "tv": []}, "items": [],
            }
        cols = {row[1] for row in db.execute("PRAGMA table_info(core_library_ledger)").fetchall()}
        has_cat = "category" in cols
        all_unfiltered = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM core_library_ledger ORDER BY updated_at DESC, work_key ASC"
            ).fetchall()
        ]

    # 动态聚合全库各媒体类型下的二级分类列表
    cats_movie: list[str] = []
    cats_tv: list[str] = []
    for row in all_unfiltered:
        row.setdefault("category", "")
        row.setdefault("poster_url", "")
        row.setdefault("original_name", "")
        cat_val = str(row.get("category") or "").strip("/")
        if cat_val:
            if row["media_type"] == "movie" and cat_val not in cats_movie:
                cats_movie.append(cat_val)
            elif row["media_type"] == "tv" and cat_val not in cats_tv:
                cats_tv.append(cat_val)
    categories_by_type = {"movie": sorted(cats_movie), "tv": sorted(cats_tv)}

    q_lower = str(query or "").strip().lower()
    cat_filter = str(category or "").strip("/")
    all_rows: list[dict] = []
    for row in all_unfiltered:
        if media_type in ("movie", "tv") and row["media_type"] != media_type:
            continue
        if cat_filter and has_cat and str(row.get("category") or "").strip("/") != cat_filter:
            continue
        if q_lower:
            hay_title = str(row.get("title") or "").lower()
            hay_path = str(row.get("cloud_path") or "").lower()
            hay_orig = str(row.get("original_name") or "").lower()
            if q_lower not in hay_title and q_lower not in hay_path and q_lower not in hay_orig and str(row.get("tmdb_id") or "") != query.strip():
                continue
        all_rows.append(row)

    total_movies = sum(1 for r in all_rows if r["media_type"] == "movie")
    total_episodes = sum(1 for r in all_rows if r["media_type"] == "tv")
    distinct_works = len({(r["media_type"], r["tmdb_id"]) for r in all_rows})

    if not grouped:
        total = len(all_rows)
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0
        start = (page - 1) * page_size
        return {
            "total": total,
            "total_works": distinct_works,
            "total_movies": total_movies,
            "total_episodes": total_episodes,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "grouped": False,
            "categories_by_type": categories_by_type,
            "items": [{**r, "total_size": int(r.get("size") or 0)} for r in all_rows[start:start + page_size]],
        }

    # grouped=True：电影保持单行，剧集按 (media_type, tmdb_id) 折叠为作品汇总行并附带总大小与分集明细
    grouped_items: list[dict] = []
    tv_groups: dict[str, list[dict]] = {}
    tv_order: list[str] = []
    for row in all_rows:
        if row["media_type"] == "tv":
            tid = str(row["tmdb_id"])
            if tid not in tv_groups:
                tv_groups[tid] = []
                tv_order.append(tid)
            tv_groups[tid].append(row)
        else:
            grouped_items.append({
                **row,
                "is_series_group": False,
                "episode_count": 1,
                "total_size": int(row.get("size") or 0),
            })

    for tid in tv_order:
        eps = sorted(
            tv_groups[tid],
            key=lambda e: (int(e.get("season") or 0), int(e.get("episode") or 0), e["work_key"]),
        )
        head = eps[0]
        seasons = sorted({int(e.get("season") or 0) for e in eps if e.get("season") is not None})
        present_cnt = sum(1 for e in eps if e.get("strm_status") == "present")
        missing_cnt = len(eps) - present_cnt
        strm_status = "present" if missing_cnt == 0 else ("missing" if present_cnt == 0 else "partial")
        ranks = [int(e.get("priority_rank") or 999) for e in eps if int(e.get("pri_order") or 0) > 0]
        if not ranks:
            prio_summary = "未命中"
        elif min(ranks) == max(ranks):
            prio_summary = f"P{min(ranks)}"
        else:
            prio_summary = f"P{min(ranks)}–P{max(ranks)}"
        series_size = sum(int(e.get("size") or 0) for e in eps)
        series_cat = next((str(e.get("category") or "") for e in eps if e.get("category")), "")
        series_poster = next((str(e.get("poster_url") or "") for e in eps if e.get("poster_url")), "")
        parent_parts = [PurePosixPath(e["cloud_path"]).parent.parts for e in eps if e.get("cloud_path")]
        common_dir = head["cloud_path"]
        if parent_parts:
            common = []
            for idx in range(min(len(p) for p in parent_parts)):
                seg = parent_parts[0][idx]
                if all(p[idx] == seg for p in parent_parts):
                    common.append(seg)
                else:
                    break
            if len(common) >= 2:
                common_dir = str(PurePosixPath(*common))
        grouped_items.append({
            "work_key": f"tv:{tid}",
            "media_type": "tv",
            "tmdb_id": tid,
            "title": head["title"],
            "year": head["year"],
            "category": series_cat,
            "poster_url": series_poster,
            "is_series_group": True,
            "episode_count": len(eps),
            "seasons": seasons,
            "size": series_size,
            "total_size": series_size,
            "priority_label": prio_summary,
            "strm_status": strm_status,
            "strm_present_count": present_cnt,
            "strm_missing_count": missing_cnt,
            "cloud_path": common_dir,
            "updated_at": max(int(e.get("updated_at") or 0) for e in eps),
            "episodes": [
                {
                    "work_key": e["work_key"],
                    "season": e.get("season"),
                    "episode": e.get("episode"),
                    "size": int(e.get("size") or 0),
                    "priority_label": e.get("priority_label", "未命中"),
                    "strm_status": e.get("strm_status", "missing"),
                    "cloud_path": e.get("cloud_path", ""),
                    "original_name": e.get("original_name", ""),
                }
                for e in eps
            ],
        })

    grouped_items.sort(key=lambda item: (-int(item.get("updated_at") or 0), str(item.get("work_key") or "")))
    total = len(grouped_items)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "total_works": distinct_works,
        "total_movies": total_movies,
        "total_episodes": total_episodes,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "grouped": True,
        "categories_by_type": categories_by_type,
        "items": grouped_items[start:start + page_size],
    }


def _load_ledger_maps(store) -> tuple[dict[str, dict], set[tuple[str, int]]]:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {}, set()
        rows = [dict(r) for r in db.execute("SELECT * FROM core_library_ledger").fetchall()]
    by_work = {row["work_key"]: row for row in rows}
    exact_pairs = {(row["sha1"].lower(), int(row["size"])) for row in rows if row["sha1"] and row["size"] > 0}
    return by_work, exact_pairs


def screen_package_files(
    store,
    package_files: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
) -> dict:
    """大包扫描三态筛选引擎：输出 ADD（新增入库）/ UPGRADE（洗版替换）/ KEEP_IN_PACKAGE（留在原大包）。"""
    ledger_by_work, ledger_exact = _load_ledger_maps(store)
    results: list[dict] = []
    counts = {"ADD": 0, "UPGRADE": 0, "KEEP_IN_PACKAGE": 0}
    processed = 0
    recognized = 0
    unrecognized = 0
    total_candidates = len(package_files)

    for raw in package_files:
        if cancel_event is not None and cancel_event.is_set():
            break
        if raw.get("kind", "file") != "file":
            continue
        cloud_path = str(raw.get("path") or raw.get("cloud_path") or "")
        name = str(raw.get("name") or PurePosixPath(cloud_path).name)
        if not cloud_path or not is_video_file(name):
            continue
        processed += 1
        oid = str(raw.get("id", raw.get("object_id", raw.get("provider_id", ""))))
        provider_id = str(raw.get("provider_id") or oid)
        pickcode = str(raw.get("pickcode") or "")
        sha1 = str(raw.get("sha1") or "").lower()
        size = int(raw.get("size") or 0)

        # 1. 精确 SHA1+大小重复直接留在原大包
        if sha1 and size > 0 and (sha1, size) in ledger_exact:
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": None,
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "keep_reason_code": "NOT_BETTER_THAN_LIB",
                "manual_eligible": False,
                "reason": "与资源库现有文件完全重复（SHA1 与大小一致），留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        # 1b. .iso 蓝光原盘直接按规则排除，不再报「影视身份未确认」
        if PurePosixPath(name).suffix.lower() == ".iso":
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": None,
                "resolution": extract_resolution(cloud_path),
                "resolution_label": resolution_label(extract_resolution(cloud_path)),
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "keep_reason_code": "UNRECOGNIZED_OR_ISO",
                "manual_eligible": False,
                "reason": "蓝光原盘 (.iso) 已排除（按规则不入库），留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            if on_progress is not None:
                on_progress({
                    "processed_files": processed,
                    "total_files": total_candidates,
                    "recognized": recognized,
                    "unrecognized": unrecognized,
                    "current_path": cloud_path,
                    "message": f"蓝光原盘已排除 ({processed}/{total_candidates})：{name}",
                })
            continue

        # 2. MP 原生识别
        rec = adapter.recognize(cloud_path)
        work_key = build_work_key(rec) if rec else None
        if not rec or not work_key:
            unrecognized += 1
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": None,
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "keep_reason_code": "UNRECOGNIZED_OR_ISO",
                "manual_eligible": False,
                "reason": "影视身份未确认，留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            if on_progress is not None:
                on_progress({
                    "processed_files": processed,
                    "total_files": total_candidates,
                    "recognized": recognized,
                    "unrecognized": unrecognized,
                    "current_path": cloud_path,
                    "message": f"正在识别筛选 ({processed}/{total_candidates})：{name}",
                })
            continue
        recognized += 1

        # 3. MP 原生优先级规则组求值（传入父目录名，并对华语原声自动补充中文字幕匹配）
        parent_name = PurePosixPath(cloud_path).parent.name
        new_res = extract_resolution(cloud_path)
        lib_root = _pick_library_root(rec["media_type"], config.u115_library_roots)
        existing_cloud_paths = [str(r.get("cloud_path") or "") for r in ledger_by_work.values() if r.get("cloud_path")]
        target_info = adapter.recommend_target(
            cloud_path, rec, library_root=lib_root, existing_paths=existing_cloud_paths,
        )
        existing = ledger_by_work.get(work_key)
        item_cat = str(target_info.get("category") or rec.get("category") or "").strip("/")
        if "/" in item_cat:
            item_cat = item_cat.split("/")[-1]
        item_poster = str(rec.get("poster_url") or "")

        prio, chinese_compat = _evaluate_priority_with_compat(
            adapter,
            name,
            rule_group=config.priority_rule_group,
            size=size,
            recognition=rec,
            parent_name=parent_name,
        )
        if not prio:
            counts["KEEP_IN_PACKAGE"] += 1
            compat_note = (
                "（已为华语原声自动补充中文字幕匹配，仍未命中可能因分辨率/编码未达标或触发排除规则）"
                if chinese_compat
                else "（可能因缺少中文字幕标签、分辨率/编码未达标或触发排除规则）"
            )
            keep_code = "MISSING_NO_RULE" if existing is None else "NOT_BETTER_THAN_LIB"
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": work_key,
                "media_type": rec["media_type"],
                "tmdb_id": str(rec["tmdb_id"]),
                "title": rec["title"],
                "year": rec.get("year"),
                "season": rec.get("season"),
                "episode": rec.get("episode"),
                "category": item_cat,
                "poster_url": item_poster,
                "resolution": new_res,
                "resolution_label": resolution_label(new_res),
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "keep_reason_code": keep_code,
                "manual_eligible": True,
                "reason": f"未命中优先级规则组「{config.priority_rule_group}」{compat_note}，留在原大包（可手动勾选强行迁移）",
                "priority": None,
                "existing": existing,
                "target": None,
                "manual_target": target_info,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        if existing is None:
            decision = "ADD"
            decision_label = "新增入库"
            res_note = f"{resolution_label(new_res)} · " if new_res > 0 else ""
            reason = f"资源库缺失且命中 {res_note}{prio['label']}，建议新增入库"
            staging_path = ""
            upgrade_compare = None
        else:
            old_res = extract_resolution(existing.get("cloud_path") or "")
            new_pri = int(prio["pri_order"])
            old_pri = int(existing["pri_order"])
            allow_upgrade = False
            upgrade_reason = ""
            keep_reason = ""

            if old_res > 0 and new_res > 0 and new_res < old_res:
                # 洗版防降级硬底线：严格禁止低分辨率替换高分辨率
                allow_upgrade = False
                keep_reason = (
                    f"禁止低分辨率洗版高分辨率（新文件 {resolution_label(new_res)} 低于现库 {resolution_label(old_res)}），留在原大包"
                )
            elif old_res > 0 and new_res == 0:
                allow_upgrade = False
                keep_reason = (
                    f"新文件分辨率未知，无法确认不低于现库 {resolution_label(old_res)}，为防降级留在原大包"
                )
            elif old_res > 0 and new_res > old_res:
                allow_upgrade = True
                upgrade_reason = (
                    f"新版本分辨率 {resolution_label(new_res)}（{prio['label']}）高于现库 {resolution_label(old_res)}（{existing['priority_label']}），建议洗版替换（旧文件移入暂存区）"
                )
            elif new_res == old_res and new_pri > old_pri:
                allow_upgrade = True
                upgrade_reason = (
                    f"同分辨率（{resolution_label(new_res)}）下新版本 {prio['label']} 优于现库 {existing['priority_label']}，建议洗版替换（旧文件移入暂存区）"
                )
            elif old_res == 0 and new_res > 0 and new_pri > old_pri:
                allow_upgrade = True
                upgrade_reason = (
                    f"新版本 {resolution_label(new_res)}（{prio['label']}）优于现库 {existing['priority_label']}，建议洗版替换（旧文件移入暂存区）"
                )
            else:
                allow_upgrade = False
                keep_reason = (
                    f"新版本 {resolution_label(new_res)}（{prio['label']}）不优于现库 {resolution_label(old_res)}（{existing['priority_label']}），留在原大包"
                )

            if allow_upgrade:
                decision = "UPGRADE"
                decision_label = "洗版替换"
                reason = upgrade_reason
                staging_root = (config.u115_staging_root or "/PT115洗版暂存").rstrip("/")
                staging_path = f"{staging_root}/{PurePosixPath(existing['cloud_path']).name}"
                upgrade_compare = {
                    "old_label": existing["priority_label"],
                    "old_rank": existing["priority_rank"],
                    "old_pri_order": old_pri,
                    "old_resolution": old_res,
                    "old_resolution_label": resolution_label(old_res),
                    "new_label": prio["label"],
                    "new_rank": prio["rank"],
                    "new_pri_order": new_pri,
                    "new_resolution": new_res,
                    "new_resolution_label": resolution_label(new_res),
                    "old_cloud_path": existing["cloud_path"],
                    "old_object_id": existing["object_id"],
                }
            else:
                decision = "KEEP_IN_PACKAGE"
                decision_label = "留在原大包"
                reason = keep_reason
                staging_path = ""
                upgrade_compare = None

        counts[decision] += 1
        results.append({
            "object_id": oid,
            "provider_id": provider_id,
            "pickcode": pickcode,
            "sha1": sha1,
            "size": size,
            "name": name,
            "source_path": cloud_path,
            "work_key": work_key,
            "media_type": rec["media_type"],
            "tmdb_id": str(rec["tmdb_id"]),
            "title": rec["title"],
            "year": rec.get("year"),
            "season": rec.get("season"),
            "episode": rec.get("episode"),
            "category": item_cat,
            "poster_url": item_poster,
            "resolution": new_res,
            "resolution_label": resolution_label(new_res),
            "decision": decision,
            "decision_label": decision_label,
            "keep_reason_code": "NOT_BETTER_THAN_LIB" if decision == "KEEP_IN_PACKAGE" else "",
            "manual_eligible": decision == "KEEP_IN_PACKAGE",
            "reason": reason,
            "priority": prio,
            "existing": existing,
            "upgrade_compare": upgrade_compare,
            "target": target_info if decision in ("ADD", "UPGRADE") else None,
            "manual_target": target_info if decision == "KEEP_IN_PACKAGE" else None,
            "staging_path": staging_path,
            "real_115_writes": 0,
        })
        if on_progress is not None:
            on_progress({
                "processed_files": processed,
                "total_files": total_candidates,
                "recognized": recognized,
                "unrecognized": unrecognized,
                "current_path": cloud_path,
                "message": f"正在识别筛选 ({processed}/{total_candidates})：{rec['title']}",
            })

    # 4. 大包内部严格按 (media_type, tmdb_id, season, episode)（即 work_key）分组去重：
    #    仅允许唯一 1 个最优版本（分辨率更高 > 优先级档位更优 > 文件体积更大）进入 ADD 或 UPGRADE，
    #    同组其余重复版本一律降为 KEEP_IN_PACKAGE 并注明被哪一更优版本替代。
    groups: dict[str, list[dict]] = {}
    for row in results:
        wk = row.get("work_key")
        if wk and row.get("decision") in ("ADD", "UPGRADE"):
            groups.setdefault(wk, []).append(row)

    for wk, members in groups.items():
        if len(members) <= 1:
            continue

        def _rank_key(item: dict) -> tuple[int, int, int]:
            res_score = int(item.get("resolution") or 0)
            pri_score = int((item.get("priority") or {}).get("pri_order") or 0)
            size_score = int(item.get("size") or 0)
            return (res_score, pri_score, size_score)

        winner = max(members, key=_rank_key)
        winner_res = resolution_label(int(winner.get("resolution") or 0))
        winner_pri = str((winner.get("priority") or {}).get("label") or "未命中")
        for member in members:
            if member is winner:
                continue
            member["manual_target"] = member.get("target") or member.get("manual_target")
            member["decision"] = "KEEP_IN_PACKAGE"
            member["decision_label"] = "留在原大包"
            member["keep_reason_code"] = "INTRA_PACKAGE_DUP"
            member["manual_eligible"] = True
            member["target"] = None
            member["staging_path"] = ""
            member["upgrade_compare"] = None
            member["replaced_by"] = winner["name"]
            member["replaced_by_object_id"] = winner["object_id"]
            member["reason"] = (
                f"大包内同作品存在更优版本，已被「{winner['name']}」（{winner_res} / {winner_pri}）替代，留在原大包"
            )

    counts = {"ADD": 0, "UPGRADE": 0, "KEEP_IN_PACKAGE": 0}
    keep_sub = {
        "MISSING_NO_RULE": 0,
        "INTRA_PACKAGE_DUP": 0,
        "UNRECOGNIZED_OR_ISO": 0,
        "NOT_BETTER_THAN_LIB": 0,
    }
    for row in results:
        dec = row.get("decision")
        if dec in counts:
            counts[dec] += 1
        if dec == "KEEP_IN_PACKAGE":
            code = row.get("keep_reason_code") or "NOT_BETTER_THAN_LIB"
            if code in keep_sub:
                keep_sub[code] += 1

    return {
        "schema": "core-screening:v1",
        "rule_group": config.priority_rule_group,
        "real_115_writes": 0,
        "summary": {
            "total": len(results),
            "add": counts["ADD"],
            "upgrade": counts["UPGRADE"],
            "keep_in_package": counts["KEEP_IN_PACKAGE"],
            "keep_missing_no_rule": keep_sub["MISSING_NO_RULE"],
            "keep_intra_dup": keep_sub["INTRA_PACKAGE_DUP"],
            "keep_unrecognized_or_iso": keep_sub["UNRECOGNIZED_OR_ISO"],
            "keep_not_better": keep_sub["NOT_BETTER_THAN_LIB"],
        },
        "items": results,
    }
