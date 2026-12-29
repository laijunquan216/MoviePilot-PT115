"""115 资源库账本与大包扫描三态筛选引擎（新增入库 / 洗版替换 / 留在原大包）。"""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path, PurePosixPath
import re
import sys
from threading import Lock
from time import sleep, time
from typing import Callable

from .cloud_provider import configured_storages
from .core_config import CoreLoopConfig
from .core_mp_adapter import (
    MPNativeAdapter,
    has_tv_show_poster,
    inspect_tv_show_metadata,
    load_mp_transfer_history_index,
    normalize_lower_ext,
    resolve_tv_scrape_dirs,
)
from .package_groups import _VIDEOS

_VIDEO_EXTS = _VIDEOS | {"ts", "m2ts", "flv", "wmv", "rmvb", "iso"}
DEFAULT_SCAN_THROTTLE_SECONDS = 0.35
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
DEFAULT_MAX_RETRIES = 3
MAX_LIVE_SCAN_DIRS = 50000
MAX_LIVE_SCAN_FILES = 200000

_CHINESE_LANGS = frozenset({"zh", "cn", "zh-cn", "zh-tw", "zh-hk", "yue", "wuu", "cmn"})
_CHINESE_CATEGORY_HINTS = ("华语", "国产", "大陆", "港台", "中国", "国漫", "综艺")
_DOLBY_VISION_RE = re.compile(
    r"(?<![a-z0-9])(?:dv|dovi|dolby[ ._-]?vision)(?![a-z0-9])|杜比视界",
    re.IGNORECASE,
)
_HDR_TAG_RE = re.compile(
    r"(?<![a-z0-9])(?:hdr10\+|hdr10plus|hdr10|hdr|hlg)(?![a-z0-9])",
    re.IGNORECASE,
)
_COMPOUND_PURE_DV_RE = re.compile(
    r"(?:!\s*(?:DOLBY|DV|DOVI)\b\s*\|\s*(?:HDR\w*|HLG)\b|\b(?:HDR\w*|HLG)\s*\|\s*!\s*(?:DOLBY|DV|DOVI)\b)",
    re.IGNORECASE,
)
_BLURAY_DISC_RE = re.compile(
    r"(?<![a-z0-9])(?:bdmv|bd25|bd50|bd66|bd100|minibd)(?![a-z0-9])|蓝光原盘",
    re.IGNORECASE,
)


def detect_rule_group_exclusions(adapter: MPNativeAdapter, rule_group_name: str) -> set[str]:
    """检测所选 MP 优先级规则组是否包含 !DOLBY、(!DOLBY | HDR) 纯杜比排除或 !BLU 排除项。"""
    exclusions: set[str] = set()
    target_name = str(rule_group_name or "").strip()
    if not target_name:
        return exclusions
    try:
        groups = adapter.list_rule_groups() or []
    except Exception:
        groups = []
    for grp in groups:
        if not isinstance(grp, dict) or str(grp.get("name") or "").strip() != target_name:
            continue
        rule_str = str(grp.get("rule_string") or "")
        excl_list = grp.get("exclude") or []
        excl_joined = " ".join(str(x) for x in excl_list) if isinstance(excl_list, (list, tuple)) else str(excl_list)
        if _COMPOUND_PURE_DV_RE.search(rule_str):
            exclusions.add("dolby_pure")
        stripped_rule = _COMPOUND_PURE_DV_RE.sub(" ", rule_str)
        if (
            re.search(r"!\s*(?:DOLBY|DV|DOVI)\b", stripped_rule, re.IGNORECASE)
            or re.search(r"dolby|dovi|\bdv\b|杜比", excl_joined, re.IGNORECASE)
        ):
            exclusions.add("dolby")
        if (
            re.search(r"!\s*(?:BLU|BLURAY|ISO)\b", rule_str, re.IGNORECASE)
            or re.search(r"bdmv|bd25|bd50|iso|原盘", excl_joined, re.IGNORECASE)
        ):
            exclusions.add("blu")
        break
    return exclusions
_RES_PATTERNS = (
    (4320, re.compile(r"(?<![0-9])(?:4320p|8k|(?:bd|hd|uhd|web)?4320)(?![a-z0-9])", re.IGNORECASE)),
    (2160, re.compile(r"(?<![0-9])(?:2160p|4k|uhd|(?:bd|hd|uhd|web)?2160)(?![a-z0-9])", re.IGNORECASE)),
    (1080, re.compile(r"(?<![0-9])(?:1080p|1080i|fhd|(?:bd|hd|web|bluray)?1080)(?![a-z0-9])", re.IGNORECASE)),
    (720, re.compile(r"(?<![0-9])(?:720p|(?:bd|hd|web)?720)(?![a-z0-9])", re.IGNORECASE)),
    (576, re.compile(r"(?<![0-9])(?:576p|576i|(?:bd|hd)?576)(?![a-z0-9])", re.IGNORECASE)),
    (480, re.compile(r"(?<![0-9])(?:480p|480i|(?:bd|hd)?480)(?![a-z0-9])", re.IGNORECASE)),
)
_VDI_RES_MAP = {
    1: 480,
    2: 720,
    3: 1080,
    4: 2160,
    5: 2160,
    480: 480,
    576: 576,
    720: 720,
    1080: 1080,
    2160: 2160,
    4320: 4320,
}
_SINGLE_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".m4v", ".avi", ".wmv", ".flv", ".rmvb", ".ts", ".m2ts"})
_DISC_MARKER_RE = re.compile(r"\b(?:bdmv|bd25|bd50|bd66|bd100|minibd|complete|full\s*blu)\b", re.IGNORECASE)


def extract_resolution(path_or_name: str) -> int:
    """从文件名或完整路径中提取分辨率等级（兼容 BD1080/HD1080/UHD/2160 等漏写 p 的非标写法）。"""
    text = str(path_or_name or "")
    for level, pattern in _RES_PATTERNS:
        if pattern.search(text):
            return level
    return 0


def vdi_to_resolution(vdi) -> int:
    """将 115 列表接口自带的视频画质字段 vdi 映射为分辨率等级（零额外请求）。"""
    try:
        val = int(vdi)
    except (TypeError, ValueError):
        return 0
    return _VDI_RES_MAP.get(val, 0)


def resolve_file_resolution(path_or_name: str, vdi=None) -> int:
    """第一层文件名容错 + 第二层 115 列表 vdi 画质字段兜底。"""
    return extract_resolution(path_or_name) or vdi_to_resolution(vdi)


def normalize_release_name_for_priority(name: str, *, resolved_res: int = 0) -> str:
    """为 MP 原生优先级求值补齐非标分辨率标准写法并防止单视频 HEVC 文件被 BLU 原盘规则误排除。"""
    text = str(name or "").strip()
    if not text:
        return text
    tokens: list[str] = []
    if resolved_res == 2160 and not re.search(r"2160p|4k", text, re.IGNORECASE):
        tokens.append("2160p")
    elif resolved_res == 1080 and not re.search(r"1080[pi]", text, re.IGNORECASE):
        tokens.append("1080p")
    elif resolved_res == 720 and not re.search(r"720p", text, re.IGNORECASE):
        tokens.append("720p")
    elif resolved_res == 4320 and not re.search(r"4320p|8k", text, re.IGNORECASE):
        tokens.append("4320p")

    # MP 内置 BLU 规则会把同时含 4K/2160p 与 HEVC 且无 x265/WEB-DL/REMUX 的单文件（如「李茶的姑妈 2018 4K.HEVC.mp4」）误判为蓝光原盘；
    # 对非 .iso 单视频文件补充 x265 标记即可让 BLU.exclude 正确放行，同时不改变编码语义。
    suffix = PurePosixPath(text).suffix.lower()
    if (
        suffix in _SINGLE_VIDEO_EXTS
        and not _DISC_MARKER_RE.search(text)
        and re.search(r"(?<![a-z0-9])hevc(?![a-z0-9])", text, re.IGNORECASE)
        and not re.search(r"(?<![a-z0-9])(?:[xh]\.?265|web-?dl|web-?rip|remux|encode|bdrip|brrip)(?![a-z0-9])", text, re.IGNORECASE)
    ):
        tokens.append("x265")
    return f"{text} {' '.join(tokens)}".strip() if tokens else text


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
    hay = " ".join(
        str(recognition.get(k) or "")
        for k in ("category", "top_category", "cloud_path")
    )
    return any(hint in hay for hint in _CHINESE_CATEGORY_HINTS)


def _evaluate_priority_with_compat(
    adapter: MPNativeAdapter,
    name: str,
    *,
    rule_group: str,
    size: int,
    recognition: dict,
    parent_name: str,
    resolved_res: int = 0,
) -> tuple[dict | None, bool]:
    """调用 MP 原生优先级规则组求值；补齐非标分辨率/单视频 HEVC 兼容，并对华语原声影视自动补充中文字幕匹配能力。"""
    eff_res = int(resolved_res or 0) or extract_resolution(name)
    norm_name = normalize_release_name_for_priority(name, resolved_res=eff_res)
    prio = adapter.evaluate_priority(
        norm_name,
        rule_group=rule_group,
        size=size,
        mediainfo=recognition.get("mediainfo"),
        description=parent_name,
    )
    chinese_orig = is_chinese_original(recognition)
    if not chinese_orig:
        return prio, False

    augmented_desc = f"{parent_name} 中字 CHS".strip()
    augmented_name = f"{norm_name} 中字 CHS"
    prio_zh = adapter.evaluate_priority(
        norm_name,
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
    top_category TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    poster_url TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    replacement_verified_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
)
"""

_LEDGER_EXTRA_COLUMNS = (
    ("top_category", "TEXT NOT NULL DEFAULT ''"),
    ("category", "TEXT NOT NULL DEFAULT ''"),
    ("poster_url", "TEXT NOT NULL DEFAULT ''"),
    ("original_name", "TEXT NOT NULL DEFAULT ''"),
    ("replacement_verified_at", "INTEGER NOT NULL DEFAULT 0"),
)


def ensure_ledger_schema(db) -> None:
    """向后兼容增量迁移 core_library_ledger 新增列与高频查询索引。"""
    db.execute(_LEDGER_DDL)
    existing_cols = {row[1] for row in db.execute("PRAGMA table_info(core_library_ledger)").fetchall()}
    for col_name, col_def in _LEDGER_EXTRA_COLUMNS:
        if col_name not in existing_cols:
            db.execute(f"ALTER TABLE core_library_ledger ADD COLUMN {col_name} {col_def}")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_core_library_ledger_media_tmdb "
        "ON core_library_ledger(media_type, tmdb_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_core_library_ledger_updated "
        "ON core_library_ledger(updated_at DESC, work_key ASC)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_core_library_ledger_cloud_path "
        "ON core_library_ledger(cloud_path)"
    )


_KNOWN_TOP_CATEGORIES = ("电影", "电视剧", "动漫", "综艺", "纪录片", "儿童", "短剧", "演唱会")
_KNOWN_TOP_SET = frozenset(_KNOWN_TOP_CATEGORIES)
_SEASON_OR_DISC_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,3}|specials?|sp|extras?|featurettes?|bdmv|stream|第[0-9一二三四五六七八九十百]+季)$",
    re.IGNORECASE,
)
_WORK_YEAR_RE = re.compile(
    r"(?:[\(（\[]\s*(?:19|20)\d{2}\s*[\)）\]]|(?:^|[.\s_-])(?:19|20)\d{2}(?:$|[.\s_-]))"
)
_NORM_STRIP_RE = re.compile(r"[\s·•:：\-_,.，。!！?？()（）\[\]【】]+")


def looks_like_work_dir(segment: str, title: str = "") -> bool:
    """判断路径目录段是否为具体作品目录或季目录（严禁误判为二级分类）。"""
    seg = str(segment or "").strip()
    if not seg:
        return True
    if _SEASON_OR_DISC_RE.fullmatch(seg):
        return True
    if _WORK_YEAR_RE.search(seg):
        return True
    low = seg.lower()
    if any(tok in low for tok in ("tmdbid=", "imdbid=", "{tmdb-", "{imdb-")):
        return True
    clean_title = str(title or "").strip()
    if clean_title:
        norm_seg = _NORM_STRIP_RE.sub("", seg).lower()
        norm_title = _NORM_STRIP_RE.sub("", clean_title).lower()
        if norm_seg and norm_title and (
            norm_seg == norm_title
            or (len(norm_title) >= 2 and norm_seg.startswith(norm_title))
        ):
            return True
    return False


def infer_directory_categories(
    cloud_path: str,
    library_roots: tuple[str, ...] | list[str] = (),
    *,
    title: str = "",
) -> tuple[str, str]:
    """严格按 115 资源库真实目录层级提取 (一级目录名, 二级分类名)。

    - 一级分类：动态取资源库根目录下的一级目录名（如 电影 / 电视剧 / 动漫 / 综艺 / 纪录片）。
    - 二级分类：仅取位于一级目录与具体作品目录之间的子分类目录（如 电影->华语电影，动漫->日番），
      严禁把带 (年份) 或等于作品名的目录（如 哈哈哈哈哈(2020)）当成二级分类。
    """
    cp = PurePosixPath(str(cloud_path or ""))
    sorted_roots = sorted(
        (str(r).strip() for r in (library_roots or ()) if str(r).strip()),
        key=len,
        reverse=True,
    )
    for root in sorted_roots:
        rp = PurePosixPath(root)
        if not cp.is_relative_to(rp):
            continue
        rel_dirs = [p for p in cp.relative_to(rp).parts[:-1] if p and p != "/"]
        while rel_dirs and _SEASON_OR_DISC_RE.fullmatch(rel_dirs[-1]):
            rel_dirs.pop()
        if rp.name in _KNOWN_TOP_SET and (not rel_dirs or rel_dirs[0] not in _KNOWN_TOP_SET):
            top_cat = rp.name
            sub_cat = (
                rel_dirs[0]
                if len(rel_dirs) >= 2 and not looks_like_work_dir(rel_dirs[0], title) and rel_dirs[0] != top_cat
                else ""
            )
            return top_cat, sub_cat
        if not rel_dirs:
            return (rp.name if rp.name in _KNOWN_TOP_SET else ""), ""
        top_cat = rel_dirs[0] if not looks_like_work_dir(rel_dirs[0], title) else ""
        sub_cat = (
            rel_dirs[1]
            if top_cat and len(rel_dirs) >= 3 and not looks_like_work_dir(rel_dirs[1], title) and rel_dirs[1] != top_cat
            else ""
        )
        return top_cat, sub_cat

    # 未传入 library_roots 时的路径兜底：定位首个已知一级目录名
    dir_parts = [p for p in cp.parts[:-1] if p and p != "/"]
    while dir_parts and _SEASON_OR_DISC_RE.fullmatch(dir_parts[-1]):
        dir_parts.pop()
    for idx, seg in enumerate(dir_parts):
        if seg in _KNOWN_TOP_SET:
            rem = dir_parts[idx:]
            sub_cat = (
                rem[1]
                if len(rem) >= 3 and not looks_like_work_dir(rem[1], title) and rem[1] != seg
                else ""
            )
            return seg, sub_cat
    return "", ""


def _prepare_root_specs(
    library_roots: tuple[str, ...] | list[str] = (),
) -> tuple[list[tuple[bool, tuple[str, ...], str]], tuple[str, ...]]:
    """预解析并按长度降序排好资源库根目录，供高频分类推断复用。"""
    sorted_roots = tuple(
        sorted(
            (str(r).strip() for r in (library_roots or ()) if str(r).strip()),
            key=len,
            reverse=True,
        )
    )
    specs: list[tuple[bool, tuple[str, ...], str]] = []
    for root in sorted_roots:
        is_abs = root.startswith("/")
        r_parts = tuple(p for p in root.split("/") if p and p != ".")
        r_name = r_parts[-1] if r_parts else ""
        specs.append((is_abs, r_parts, r_name))
    return specs, sorted_roots


def _infer_directory_categories_fast(
    cloud_path: str,
    root_specs: list[tuple[bool, tuple[str, ...], str]],
    sorted_roots: tuple[str, ...],
    *,
    title: str = "",
    dir_cache: dict[tuple[str, str], tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """与 infer_directory_categories 严格等价的轻量字符串路径推断（带父目录记忆化）。"""
    raw = str(cloud_path or "")
    if not raw:
        return "", ""
    # 计算父目录键以复用同目录多集（如同一季 40 集共享父目录）的推断结果
    slash_idx = raw.rfind("/")
    parent_key = raw[:slash_idx] if slash_idx >= 0 else ""
    cache_key = (parent_key, title)
    if dir_cache is not None:
        cached = dir_cache.get(cache_key)
        if cached is not None:
            return cached

    if "/./" in raw or "/../" in raw or raw.endswith("/.") or raw.endswith("/..") or raw in (".", ".."):
        res = infer_directory_categories(raw, sorted_roots, title=title)
        if dir_cache is not None:
            dir_cache[cache_key] = res
        return res

    is_abs = raw.startswith("/")
    parts = [p for p in raw.split("/") if p]
    if not parts:
        res = ("", "")
        if dir_cache is not None:
            dir_cache[cache_key] = res
        return res

    res: tuple[str, str] | None = None
    for r_is_abs, r_parts, r_name in root_specs:
        if is_abs != r_is_abs:
            continue
        r_len = len(r_parts)
        if len(parts) < r_len or tuple(parts[:r_len]) != r_parts:
            continue
        rel_dirs = parts[r_len:-1]
        while rel_dirs and _SEASON_OR_DISC_RE.fullmatch(rel_dirs[-1]):
            rel_dirs.pop()
        if r_name in _KNOWN_TOP_SET and (not rel_dirs or rel_dirs[0] not in _KNOWN_TOP_SET):
            top_cat = r_name
            sub_cat = (
                rel_dirs[0]
                if len(rel_dirs) >= 2 and not looks_like_work_dir(rel_dirs[0], title) and rel_dirs[0] != top_cat
                else ""
            )
            res = (top_cat, sub_cat)
            break
        if not rel_dirs:
            res = (r_name if r_name in _KNOWN_TOP_SET else "", "")
            break
        top_cat = rel_dirs[0] if not looks_like_work_dir(rel_dirs[0], title) else ""
        sub_cat = (
            rel_dirs[1]
            if top_cat and len(rel_dirs) >= 3 and not looks_like_work_dir(rel_dirs[1], title) and rel_dirs[1] != top_cat
            else ""
        )
        res = (top_cat, sub_cat)
        break

    if res is None:
        dir_parts = parts[:-1]
        while dir_parts and _SEASON_OR_DISC_RE.fullmatch(dir_parts[-1]):
            dir_parts.pop()
        res = ("", "")
        for idx, seg in enumerate(dir_parts):
            if seg in _KNOWN_TOP_SET:
                rem = dir_parts[idx:]
                sub_cat = (
                    rem[1]
                    if len(rem) >= 3 and not looks_like_work_dir(rem[1], title) and rem[1] != seg
                    else ""
                )
                res = (seg, sub_cat)
                break

    if dir_cache is not None:
        dir_cache[cache_key] = res
    return res


def infer_category_from_path(
    cloud_path: str,
    library_roots: tuple[str, ...] | list[str],
    *,
    title: str = "",
) -> str:
    """从 115 路径结构推断二级分类（如 /影视资源/电影/华语电影/片名(2023)/文件.mkv -> 华语电影）。"""
    return infer_directory_categories(cloud_path, library_roots, title=title)[1]


_KEEP_CODE_ALIASES = {
    "missing_unmatched": "missing_unmatched",
    "MISSING_NO_RULE": "missing_unmatched",
    "duplicate_in_package": "duplicate_in_package",
    "INTRA_PACKAGE_DUP": "duplicate_in_package",
    "unrecognized_or_excluded": "unrecognized_or_excluded",
    "UNRECOGNIZED_OR_ISO": "unrecognized_or_excluded",
    "not_better_than_library": "not_better_than_library",
    "NOT_BETTER_THAN_LIB": "not_better_than_library",
}


def normalize_keep_reason_code(item: dict) -> str:
    """归一化留在原大包 4 类原因码，并对旧缓存记录按 reason 文本做精准兜底归类。"""
    if not isinstance(item, dict) or item.get("decision") != "KEEP_IN_PACKAGE":
        return ""
    raw_code = str(item.get("keep_reason_code") or "").strip()
    if raw_code in _KEEP_CODE_ALIASES:
        return _KEEP_CODE_ALIASES[raw_code]

    reason = str(item.get("reason") or "")
    name = str(item.get("name") or "")
    if item.get("replaced_by") or "大包内同作品" in reason or ("已被" in reason and "替代" in reason):
        return "duplicate_in_package"
    if (
        "蓝光原盘" in reason
        or ".iso" in reason.lower()
        or name.lower().endswith(".iso")
        or "杜比视界" in reason
        or "!DOLBY" in reason
        or "!BLU" in reason
        or "触发规则组" in reason
        or "规则排除" in reason
        or "影视身份未确认" in reason
        or "未识别" in reason
        or (not item.get("work_key") and "完全重复" not in reason and "SHA1" not in reason)
    ):
        return "unrecognized_or_excluded"
    if "未命中优先级规则组" in reason or "未命中规则" in reason:
        return "missing_unmatched" if item.get("existing") is None else "not_better_than_library"
    return "not_better_than_library"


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
    # 剧集/电影均优先按 (tmdbid, media_type, season, episode) 精准匹配，不依赖 dest 路径前缀一致
    hit = by_work.get(work_key) or by_dest.get(clean_path) or (by_dest.get(fname) if fname else None) or {}
    series_hit = by_series.get(f"{media_type}:{tmdb_id}") or {}
    return {
        "original_name": str(hit.get("original_name") or ""),
        "category": str(hit.get("category") or series_hit.get("category") or ""),
        "poster_url": str(hit.get("poster_url") or series_hit.get("poster_url") or ""),
    }


def is_ghost_tv_entry(row: dict) -> bool:
    """判定是否为剧集 S00E00 / 缺失季集信息的幽灵脏记录。"""
    if str(row.get("media_type") or "").strip().lower() != "tv":
        return False
    season = row.get("season")
    episode = row.get("episode")
    if season is None or episode is None:
        return True
    try:
        s_val = int(season)
        e_val = int(episode)
    except (TypeError, ValueError):
        return True
    if e_val <= 0 or (s_val <= 0 and e_val <= 0):
        return True
    wk = str(row.get("work_key") or "").strip()
    if wk.endswith(":S00E00") or ":f" in wk:
        return True
    return False


def normalize_strm_status(status: str | None) -> str:
    """统一 STRM 状态：将 historical 'valid' 与 'present' 均归一化为 'present'。"""
    raw = str(status or "").strip().lower()
    if raw in ("present", "valid"):
        return "present"
    if raw == "partial":
        return "partial"
    return "missing"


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
        try:
            s_val = int(season)
            e_val = int(episode)
        except (TypeError, ValueError):
            return None
        if e_val <= 0 or (s_val <= 0 and e_val <= 0):
            return None
        return f"tv:{tmdb_id}:S{s_val:02d}E{e_val:02d}"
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


DEFAULT_CHECKPOINT_TTL_SECONDS = 86400

_SCAN_CHECKPOINT_DDL = """
CREATE TABLE IF NOT EXISTS core_scan_checkpoints (
    checkpoint_key TEXT PRIMARY KEY,
    storage TEXT NOT NULL DEFAULT '',
    roots_json TEXT NOT NULL DEFAULT '[]',
    pending_dirs_json TEXT NOT NULL DEFAULT '[]',
    seen_dirs_json TEXT NOT NULL DEFAULT '[]',
    videos_json TEXT NOT NULL DEFAULT '[]',
    stats_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'in_progress',
    updated_at INTEGER NOT NULL
)
"""


def load_scan_checkpoint(
    store,
    checkpoint_key: str,
    *,
    ttl_seconds: int = DEFAULT_CHECKPOINT_TTL_SECONDS,
    now: int | None = None,
) -> dict | None:
    if store is None or not str(checkpoint_key or "").strip():
        return None
    ckey = str(checkpoint_key).strip()
    stamp = int(time() * 1000) if now is None else int(now)
    try:
        with store.read() as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_scan_checkpoints'"
            ).fetchone()
            if not exists:
                return None
            row = db.execute(
                "SELECT * FROM core_scan_checkpoints WHERE checkpoint_key=? AND status='in_progress'",
                (ckey,),
            ).fetchone()
        if row is None:
            return None
        updated_at = int(row["updated_at"] or 0)
        if ttl_seconds > 0 and updated_at > 0 and (stamp - updated_at) > int(ttl_seconds) * 1000:
            clear_scan_checkpoint(store, ckey)
            return None
        roots = json.loads(row["roots_json"] or "[]")
        pending_dirs = json.loads(row["pending_dirs_json"] or "[]")
        seen_dirs = json.loads(row["seen_dirs_json"] or "[]")
        videos = json.loads(row["videos_json"] or "[]")
        stats = json.loads(row["stats_json"] or "{}")
        if not (
            isinstance(roots, list)
            and isinstance(pending_dirs, list)
            and isinstance(seen_dirs, list)
            and isinstance(videos, list)
            and isinstance(stats, dict)
        ):
            clear_scan_checkpoint(store, ckey)
            return None
        return {
            "checkpoint_key": str(row["checkpoint_key"]),
            "storage": str(row["storage"] or ""),
            "roots": roots,
            "pending_dirs": pending_dirs,
            "seen_dirs": seen_dirs,
            "videos": videos,
            "stats": stats,
            "updated_at": updated_at,
        }
    except Exception:
        # 损坏断点自动清理并降级全新重扫
        clear_scan_checkpoint(store, ckey)
        return None


def save_scan_checkpoint(
    store,
    checkpoint_key: str,
    *,
    storage: str,
    roots: list[str],
    pending_dirs: list[str],
    seen_dirs: set[str],
    videos: list[dict],
    stats: dict,
    status: str = "in_progress",
    now: int | None = None,
) -> None:
    if store is None or not str(checkpoint_key or "").strip():
        return
    stamp = int(time() * 1000) if now is None else int(now)
    try:
        with store.write() as db:
            db.execute(_SCAN_CHECKPOINT_DDL)
            db.execute(
                """
                INSERT INTO core_scan_checkpoints(
                    checkpoint_key, storage, roots_json, pending_dirs_json,
                    seen_dirs_json, videos_json, stats_json, status, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(checkpoint_key) DO UPDATE SET
                    storage=excluded.storage,
                    roots_json=excluded.roots_json,
                    pending_dirs_json=excluded.pending_dirs_json,
                    seen_dirs_json=excluded.seen_dirs_json,
                    videos_json=excluded.videos_json,
                    stats_json=excluded.stats_json,
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                (
                    str(checkpoint_key).strip(),
                    str(storage or ""),
                    json.dumps(list(roots), ensure_ascii=False),
                    json.dumps(list(dict.fromkeys(pending_dirs)), ensure_ascii=False),
                    json.dumps(sorted(seen_dirs), ensure_ascii=False),
                    json.dumps(videos, ensure_ascii=False),
                    json.dumps(stats, ensure_ascii=False),
                    status,
                    stamp,
                ),
            )
    except Exception:
        # 断点落盘异常不得中断主扫描流程
        return


def clear_scan_checkpoint(store, checkpoint_key: str) -> None:
    if store is None or not str(checkpoint_key or "").strip():
        return
    try:
        with store.write() as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_scan_checkpoints'"
            ).fetchone()
            if exists:
                db.execute("DELETE FROM core_scan_checkpoints WHERE checkpoint_key=?", (str(checkpoint_key).strip(),))
    except Exception:
        pass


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
    checkpoint_store=None,
    checkpoint_key: str = "",
    resume: bool = True,
    checkpoint_every: int = 10,
    checkpoint_ttl_seconds: int = DEFAULT_CHECKPOINT_TTL_SECONDS,
) -> tuple[list[dict], dict]:
    """通过 MP 原生 StorageChain 实时递归扫描 115 目录，带防风控节流、限流退避重试与明确诊断信息。"""
    clean_roots = [str(r).strip() for r in (roots or ()) if str(r).strip()]
    stats: dict[str, object] = {
        "storage": str(storage or "").strip(),
        "scanned_roots": clean_roots,
        "scanned_dirs": 0,
        "run_scanned_dirs": 0,
        "scanned_files": 0,
        "video_files": 0,
        "run_video_files": 0,
        "missing_roots": [],
        "failed_dirs": [],
        "retried_calls": 0,
        "errors": [],
        "truncated": False,
        "complete": False,
        "stop_reason": "",
        "root_status": {r: "pending" for r in clean_roots},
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
    stats["resumed"] = False
    pending_seed_paths: list[str] = list(clean_roots)

    # 断点续扫：resume=False（全量重扫/强制全新扫描）开头清理旧断点；否则按 TTL 恢复有效断点
    resumed_seed_paths: set[str] = set()
    if checkpoint_store is not None and checkpoint_key:
        if not resume:
            clear_scan_checkpoint(checkpoint_store, checkpoint_key)
        else:
            ckpt = load_scan_checkpoint(checkpoint_store, checkpoint_key, ttl_seconds=checkpoint_ttl_seconds)
            if ckpt and ckpt.get("storage") == resolved_storage and ckpt.get("roots") == clean_roots:
                pending_loaded = [str(p).strip() for p in (ckpt.get("pending_dirs") or []) if str(p).strip()]
                if pending_loaded:
                    pending_seed_paths = pending_loaded
                    resumed_seed_paths = {p.rstrip("/") or "/" for p in pending_loaded}
                    seen_dirs = set(str(x) for x in (ckpt.get("seen_dirs") or []))
                    videos = list(ckpt.get("videos") or [])
                    prev_stats = ckpt.get("stats") or {}
                    stats["scanned_dirs"] = int(prev_stats.get("scanned_dirs") or 0)
                    stats["scanned_files"] = int(prev_stats.get("scanned_files") or 0)
                    stats["video_files"] = len(videos)
                    if isinstance(prev_stats.get("root_status"), dict):
                        stats["root_status"] = {
                            r: str(prev_stats["root_status"].get(r) or "pending")
                            for r in clean_roots
                        }
                    stats["resumed"] = True

    def _flush_checkpoint(remaining_queue: deque, remaining_seeds: list[str]) -> None:
        if checkpoint_store is None or not checkpoint_key:
            return
        pending_paths = list(dict.fromkeys([
            *[str(getattr(item, "path", "") or "").rstrip("/") or "/" for item in remaining_queue],
            *[str(p).rstrip("/") or "/" for p in remaining_seeds if str(p).strip()],
            *[str(p).rstrip("/") or "/" for p in stats["failed_dirs"] if str(p).strip()],
        ]))
        save_scan_checkpoint(
            checkpoint_store,
            checkpoint_key,
            storage=resolved_storage,
            roots=clean_roots,
            pending_dirs=pending_paths,
            seen_dirs=seen_dirs,
            videos=videos,
            stats={
                "scanned_dirs": stats["scanned_dirs"],
                "scanned_files": stats["scanned_files"],
                "video_files": len(videos),
                "root_status": stats["root_status"],
            },
        )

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

    run_scanned_dirs = 0
    run_video_files = 0
    stop_early = False

    for seed_idx, root_path in enumerate(pending_seed_paths):
        remaining_seeds = pending_seed_paths[seed_idx + 1:]
        if cancel_event is not None and cancel_event.is_set():
            _flush_checkpoint(deque(), pending_seed_paths[seed_idx:])
            stats["stop_reason"] = "cancelled"
            stop_early = True
            break
        if run_scanned_dirs >= max_dirs or run_video_files >= max_files:
            stats["truncated"] = True
            stats["stop_reason"] = "quota_reached"
            _flush_checkpoint(deque(), pending_seed_paths[seed_idx:])
            stop_early = True
            break
        root_item, root_err = _call_with_retry(get_item_fn, resolved_storage, Path(root_path), require_list=False)
        if cancel_event is not None and cancel_event.is_set():
            _flush_checkpoint(deque(), pending_seed_paths[seed_idx:])
            stats["stop_reason"] = "cancelled"
            stop_early = True
            break
        if root_err is not None:
            stats["failed_dirs"].append(root_path)
            stats["errors"].append(f"读取目录 {root_path} 失败（已重试 {max_retries} 次）：{root_err}")
            if root_path in stats["root_status"]:
                stats["root_status"][root_path] = "failed"
            _flush_checkpoint(deque(), remaining_seeds)
            continue
        if root_item is None or getattr(root_item, "type", "") != "dir":
            stats["missing_roots"].append(root_path)
            if root_path in stats["root_status"]:
                stats["root_status"][root_path] = "missing"
            continue

        if root_path in stats["root_status"]:
            stats["root_status"][root_path] = "scanning"
        queue: deque = deque([root_item])
        root_completed = True
        while queue:
            if cancel_event is not None and cancel_event.is_set():
                # 单点保存完整队列（当前未扫子目录 + 剩余根），外层立即终止不二次覆盖
                _flush_checkpoint(queue, remaining_seeds)
                stats["stop_reason"] = "cancelled"
                root_completed = False
                stop_early = True
                break
            if run_scanned_dirs >= max_dirs or run_video_files >= max_files:
                stats["truncated"] = True
                stats["stop_reason"] = "quota_reached"
                _flush_checkpoint(queue, remaining_seeds)
                root_completed = False
                stop_early = True
                break
            current = queue.popleft()
            cur_path = str(getattr(current, "path", "") or "").rstrip("/") or "/"
            cur_key = f"{getattr(current, 'fileid', '')}:{cur_path}"
            is_resumed_seed = cur_path in resumed_seed_paths
            if cur_key in seen_dirs and not is_resumed_seed:
                continue

            rows, list_err = _call_with_retry(list_files_fn, current, require_list=True)
            if cancel_event is not None and cancel_event.is_set():
                queue.appendleft(current)
                _flush_checkpoint(queue, remaining_seeds)
                stats["stop_reason"] = "cancelled"
                root_completed = False
                stop_early = True
                break
            if list_err is not None or not isinstance(rows, list):
                stats["failed_dirs"].append(cur_path)
                stats["errors"].append(f"列举目录 {cur_path} 失败（已重试 {max_retries} 次）：{list_err}")
                root_completed = False
                _flush_checkpoint(queue, remaining_seeds)
                continue
            # 仅在列举成功后才加入 seen_dirs，彻底避免失败目录毒化 seen
            seen_dirs.add(cur_key)
            resumed_seed_paths.discard(cur_path)
            run_scanned_dirs += 1
            stats["run_scanned_dirs"] = run_scanned_dirs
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
                        extra_meta = getattr(row, "extra", None)
                        vdi_val = getattr(row, "vdi", None)
                        if vdi_val is None and isinstance(extra_meta, dict):
                            vdi_val = extra_meta.get("vdi")
                        videos.append({
                            "id": fid or clean_path,
                            "provider_id": fid,
                            "kind": "file",
                            "path": clean_path,
                            "name": row_name,
                            "size": int(getattr(row, "size", 0) or 0),
                            "sha1": str(sha1_val or "").lower(),
                            "pickcode": str(getattr(row, "pickcode", "") or ""),
                            "vdi": vdi_val,
                        })
                        run_video_files += 1
                        stats["run_video_files"] = run_video_files
                        stats["video_files"] = len(videos)
            if checkpoint_store is not None and checkpoint_key and checkpoint_every > 0 and (int(stats["scanned_dirs"]) % int(checkpoint_every) == 0):
                _flush_checkpoint(queue, remaining_seeds)
            if on_progress is not None:
                on_progress({
                    "scanned_dirs": stats["scanned_dirs"],
                    "run_scanned_dirs": run_scanned_dirs,
                    "scanned_files": stats["scanned_files"],
                    "video_files": stats["video_files"],
                    "current_path": cur_path,
                    "message": f"正在递归扫描 115 目录：{cur_path}（已扫 {stats['scanned_dirs']} 目录，发现 {stats['video_files']} 个视频）",
                })
        if stop_early:
            break
        if root_completed and root_path in stats["root_status"]:
            stats["root_status"][root_path] = "done"

    is_complete = (
        not stop_early
        and not stats["failed_dirs"]
        and not stats["missing_roots"]
        and not stats["truncated"]
        and not (cancel_event is not None and cancel_event.is_set())
    )
    stats["complete"] = is_complete
    if is_complete:
        for r in clean_roots:
            if stats["root_status"].get(r) in {"pending", "scanning"}:
                stats["root_status"][r] = "done"
    if checkpoint_store is not None and checkpoint_key and is_complete:
        clear_scan_checkpoint(checkpoint_store, checkpoint_key)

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
    incremental: bool = True,
    stats_out: dict | None = None,
) -> tuple[dict[str, dict], int]:
    """执行视频识别（默认增量跳过未变更文件）、关联 MP 整理历史还原原名/分类/海报、优先级求值与 STRM 检测，不持有数据库锁。"""
    stamp = int(time() * 1000) if now is None else int(now)
    best_by_work: dict[str, dict] = {}
    unrecognized = 0
    processed = 0
    skipped_unchanged = 0
    newly_recognized = 0
    total_candidates = len(library_files)
    t_index = transfer_index if transfer_index is not None else load_mp_transfer_history_index()
    prev_map = existing_ledger or {}
    prev_by_path: dict[str, dict] = {
        str(row.get("cloud_path") or ""): row
        for row in prev_map.values()
        if isinstance(row, dict) and row.get("cloud_path") and not is_ghost_tv_entry(row)
    }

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
        size = int(raw.get("size") or 0)
        sha1 = str(raw.get("sha1") or "").lower()
        prev_by_p = prev_by_path.get(cloud_path)

        # 增量同步模式：已入库且路径、大小、SHA1 未变且已有 TMDB ID 时跳过 TMDB 重识别，大幅提速
        if (
            incremental
            and prev_by_p is not None
            and str(prev_by_p.get("tmdb_id") or "").strip()
            and prev_by_p.get("media_type") in ("movie", "tv")
            and int(prev_by_p.get("size") or 0) == size
            and (not sha1 or not str(prev_by_p.get("sha1") or "") or str(prev_by_p.get("sha1") or "").lower() == sha1)
        ):
            work_key = str(prev_by_p["work_key"])
            title = str(prev_by_p.get("title") or name)
            top_cat, sub_cat = infer_directory_categories(
                cloud_path, config.u115_library_roots, title=title,
            )
            t_meta = _lookup_transfer_meta(
                t_index,
                cloud_path=cloud_path,
                work_key=work_key,
                media_type=prev_by_p["media_type"],
                tmdb_id=str(prev_by_p["tmdb_id"]),
            )
            original_name = str(prev_by_p.get("original_name") or t_meta.get("original_name") or "").strip()
            poster_url = str(prev_by_p.get("poster_url") or t_meta.get("poster_url") or "").strip()
            strm_path = compute_local_strm_path(cloud_path, config.u115_library_roots, config.local_strm_root)
            strm_status = "present" if (strm_path and Path(strm_path).is_file()) else "missing"

            pri_order = int(prev_by_p.get("pri_order") or 0)
            rank = int(prev_by_p.get("priority_rank") or 999)
            label = str(prev_by_p.get("priority_label") or "未命中")
            needs_recalc = (
                str(prev_by_p.get("rule_group") or "") != config.priority_rule_group
                or pri_order <= 0
                or label in ("", "未命中")
            )
            if needs_recalc:
                parent_name = PurePosixPath(cloud_path).parent.name
                rec_stub = {
                    "media_type": prev_by_p["media_type"],
                    "top_category": top_cat,
                    "category": sub_cat or top_cat,
                    "cloud_path": cloud_path,
                }
                prio, _ = _evaluate_priority_with_compat(
                    adapter, name, rule_group=config.priority_rule_group,
                    size=size, recognition=rec_stub, parent_name=parent_name,
                )
                if original_name and original_name != name:
                    prio_orig, _ = _evaluate_priority_with_compat(
                        adapter, original_name, rule_group=config.priority_rule_group,
                        size=size, recognition=rec_stub, parent_name=parent_name,
                    )
                    if prio_orig is not None and (
                        prio is None or int(prio_orig.get("pri_order") or 0) > int(prio.get("pri_order") or 0)
                    ):
                        prio = prio_orig
                pri_order = int(prio["pri_order"]) if prio else 0
                rank = int(prio["rank"]) if prio else 999
                label = str(prio["label"]) if prio else "未命中"

            entry = {
                "work_key": work_key,
                "media_type": prev_by_p["media_type"],
                "tmdb_id": str(prev_by_p["tmdb_id"]),
                "title": title,
                "year": prev_by_p.get("year"),
                "season": prev_by_p.get("season"),
                "episode": prev_by_p.get("episode"),
                "object_id": str(raw.get("id", raw.get("object_id", raw.get("provider_id", prev_by_p.get("object_id", ""))))),
                "provider_id": str(raw.get("provider_id") or raw.get("id", prev_by_p.get("provider_id", ""))),
                "pickcode": str(raw.get("pickcode") or prev_by_p.get("pickcode") or ""),
                "sha1": sha1 or str(prev_by_p.get("sha1") or "").lower(),
                "size": size,
                "cloud_path": cloud_path,
                "rule_group": config.priority_rule_group,
                "priority_rank": rank,
                "priority_label": label,
                "pri_order": pri_order,
                "strm_path": strm_path,
                "strm_status": strm_status,
                "top_category": top_cat,
                "category": sub_cat,
                "poster_url": poster_url,
                "original_name": original_name,
                "updated_at": int(prev_by_p.get("updated_at") or stamp),
            }
            prev = best_by_work.get(work_key)
            if prev is None or entry["pri_order"] > prev["pri_order"]:
                best_by_work[work_key] = entry
            skipped_unchanged += 1
            if on_progress is not None:
                on_progress({
                    "processed_files": processed,
                    "total_files": total_candidates,
                    "recognized": len(best_by_work),
                    "unrecognized": unrecognized,
                    "skipped_unchanged": skipped_unchanged,
                    "newly_recognized": newly_recognized,
                    "current_path": cloud_path,
                    "message": f"增量同步 ({processed}/{total_candidates}，已跳过未变更 {skipped_unchanged})：{title}",
                })
            continue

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
                    "skipped_unchanged": skipped_unchanged,
                    "newly_recognized": newly_recognized,
                    "current_path": cloud_path,
                    "message": f"正在识别入账本 ({processed}/{total_candidates})：{name}",
                })
            continue
        newly_recognized += 1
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
        title = str(rec.get("title") or name)
        # 严格按 115 资源库真实目录层级提取一级分类与二级分类，绝不把作品目录当二级分类
        top_cat, sub_cat = infer_directory_categories(
            cloud_path, config.u115_library_roots, title=title,
        )
        rec_with_dir = {
            **rec,
            "top_category": top_cat,
            "category": sub_cat or top_cat or str(rec.get("category") or ""),
            "cloud_path": cloud_path,
        }

        prio, _ = _evaluate_priority_with_compat(
            adapter,
            name,
            rule_group=config.priority_rule_group,
            size=size,
            recognition=rec_with_dir,
            parent_name=parent_name,
        )
        if original_name and original_name != name:
            prio_orig, _ = _evaluate_priority_with_compat(
                adapter,
                original_name,
                rule_group=config.priority_rule_group,
                size=size,
                recognition=rec_with_dir,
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

        if not sub_cat:
            # 仅当路径本身位于根目录浅层且无真实二级目录时，若未命中作品名才参考 TransferHistory / MP 分类
            for candidate_cat in (t_meta.get("category"),):
                c = str(candidate_cat or "").strip("/")
                if "/" in c:
                    c = c.split("/")[-1]
                if c and c != top_cat and not looks_like_work_dir(c, title):
                    sub_cat = c
                    break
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
            "title": title,
            "year": rec.get("year"),
            "season": rec.get("season"),
            "episode": rec.get("episode"),
            "object_id": str(raw.get("id", raw.get("object_id", raw.get("provider_id", "")))),
            "provider_id": str(raw.get("provider_id") or raw.get("id", "")),
            "pickcode": str(raw.get("pickcode") or ""),
            "sha1": sha1,
            "size": size,
            "cloud_path": cloud_path,
            "rule_group": config.priority_rule_group,
            "priority_rank": rank,
            "priority_label": label,
            "pri_order": pri_order,
            "strm_path": strm_path,
            "strm_status": strm_status,
            "top_category": top_cat,
            "category": sub_cat,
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
                "skipped_unchanged": skipped_unchanged,
                "newly_recognized": newly_recognized,
                "current_path": cloud_path,
                "message": f"正在识别入账本 ({processed}/{total_candidates})：{entry['title']}",
            })
    if isinstance(stats_out, dict):
        stats_out["incremental"] = bool(incremental)
        stats_out["skipped_unchanged"] = skipped_unchanged
        stats_out["newly_recognized"] = newly_recognized
    return best_by_work, unrecognized


def cleanup_ghost_ledger_rows(db, *, valid_cloud_paths: set[str] | None = None) -> int:
    """清理账本中 S00E00 幽灵脏行、重复 cloud_path 旧脏行及（可选）已不存在云端文件的脏行。"""
    ensure_ledger_schema(db)
    rows = [dict(r) for r in db.execute("SELECT * FROM core_library_ledger ORDER BY updated_at DESC, work_key ASC").fetchall()]
    to_delete: set[str] = set()
    kept_by_path: dict[str, dict] = {}
    for row in rows:
        wk = str(row.get("work_key") or "")
        cpath = str(row.get("cloud_path") or "").strip()
        if is_ghost_tv_entry(row):
            to_delete.add(wk)
            continue
        if valid_cloud_paths is not None and cpath and cpath not in valid_cloud_paths:
            to_delete.add(wk)
            continue
        if cpath:
            prev = kept_by_path.get(cpath)
            if prev is None:
                kept_by_path[cpath] = row
            else:
                # 同一 cloud_path 仅保留合法且最新的一条，其余重复行直接清理
                to_delete.add(wk)
    for wk in to_delete:
        db.execute("DELETE FROM core_library_ledger WHERE work_key=?", (wk,))
    return len(to_delete)


def persist_library_ledger_entries(
    store,
    best_by_work: dict[str, dict],
    *,
    unrecognized: int,
    rule_group: str,
    prune_missing: bool = False,
    preserve_existing_metadata: bool = False,
) -> dict:
    # 严禁将剧集 S00E00 / 无季集幽灵脏记录写入账本
    sanitized_entries = {
        wk: {**entry, "strm_status": normalize_strm_status(entry.get("strm_status"))}
        for wk, entry in best_by_work.items()
        if not is_ghost_tv_entry(entry)
    }
    pruned = 0
    # 当存在未识别条目（例如 TMDB 临时失败/限流）时，保守跳过 prune_missing，防止误删已有正常账本记录
    effective_prune = bool(prune_missing) and int(unrecognized or 0) == 0
    with store.write() as db:
        ensure_ledger_schema(db)
        if effective_prune:
            existing_keys = {
                row[0] for row in db.execute("SELECT work_key FROM core_library_ledger").fetchall()
            }
            stale_keys = existing_keys - set(sanitized_entries.keys())
            for wk in stale_keys:
                db.execute("DELETE FROM core_library_ledger WHERE work_key=?", (wk,))
            pruned += len(stale_keys)
        for entry in sanitized_entries.values():
            cpath = str(entry.get("cloud_path") or "").strip()
            if cpath:
                # 清理指向同一 cloud_path 的旧 work_key（如历史 tv:id:f1 或 S00E00 幽灵行）
                dup_rows = db.execute(
                    "SELECT work_key FROM core_library_ledger WHERE cloud_path=? AND work_key<>?",
                    (cpath, entry["work_key"]),
                ).fetchall()
                for dr in dup_rows:
                    db.execute("DELETE FROM core_library_ledger WHERE work_key=?", (dr["work_key"],))
                    pruned += 1
            if preserve_existing_metadata:
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, season, episode,
                        object_id, provider_id, pickcode, sha1, size, cloud_path,
                        rule_group, priority_rank, priority_label, pri_order,
                        strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(work_key) DO UPDATE SET
                        title=CASE WHEN core_library_ledger.title<>'' THEN core_library_ledger.title ELSE excluded.title END,
                        year=CASE WHEN core_library_ledger.year IS NOT NULL AND CAST(core_library_ledger.year AS TEXT)<>'' THEN core_library_ledger.year ELSE excluded.year END,
                        season=CASE WHEN core_library_ledger.season IS NOT NULL THEN core_library_ledger.season ELSE excluded.season END,
                        episode=CASE WHEN core_library_ledger.episode IS NOT NULL THEN core_library_ledger.episode ELSE excluded.episode END,
                        object_id=CASE WHEN excluded.object_id<>'' THEN excluded.object_id ELSE core_library_ledger.object_id END,
                        provider_id=CASE WHEN excluded.provider_id<>'' THEN excluded.provider_id ELSE core_library_ledger.provider_id END,
                        pickcode=CASE WHEN excluded.pickcode<>'' THEN excluded.pickcode ELSE core_library_ledger.pickcode END,
                        sha1=CASE WHEN excluded.sha1<>'' THEN excluded.sha1 ELSE core_library_ledger.sha1 END,
                        size=CASE WHEN excluded.size>0 THEN excluded.size ELSE core_library_ledger.size END,
                        cloud_path=CASE WHEN excluded.cloud_path<>'' THEN excluded.cloud_path ELSE core_library_ledger.cloud_path END,
                        rule_group=CASE WHEN core_library_ledger.rule_group<>'' THEN core_library_ledger.rule_group ELSE excluded.rule_group END,
                        priority_rank=CASE WHEN core_library_ledger.pri_order>0 THEN core_library_ledger.priority_rank ELSE excluded.priority_rank END,
                        priority_label=CASE WHEN core_library_ledger.pri_order>0 THEN core_library_ledger.priority_label ELSE excluded.priority_label END,
                        pri_order=CASE WHEN core_library_ledger.pri_order>0 THEN core_library_ledger.pri_order ELSE excluded.pri_order END,
                        strm_path=CASE WHEN excluded.strm_path<>'' THEN excluded.strm_path ELSE core_library_ledger.strm_path END,
                        strm_status=CASE WHEN excluded.strm_status='present' THEN 'present' ELSE core_library_ledger.strm_status END,
                        top_category=CASE WHEN core_library_ledger.top_category<>'' THEN core_library_ledger.top_category ELSE excluded.top_category END,
                        category=CASE WHEN core_library_ledger.category<>'' THEN core_library_ledger.category ELSE excluded.category END,
                        poster_url=CASE WHEN core_library_ledger.poster_url<>'' THEN core_library_ledger.poster_url ELSE excluded.poster_url END,
                        original_name=CASE WHEN core_library_ledger.original_name<>'' THEN core_library_ledger.original_name ELSE excluded.original_name END,
                        updated_at=excluded.updated_at
                    """,
                    (
                        entry["work_key"], entry["media_type"], entry["tmdb_id"], entry["title"],
                        entry["year"], entry["season"], entry["episode"],
                        entry["object_id"], entry["provider_id"], entry["pickcode"], entry["sha1"],
                        entry["size"], entry["cloud_path"], entry["rule_group"],
                        entry["priority_rank"], entry["priority_label"], entry["pri_order"],
                        entry["strm_path"], entry["strm_status"],
                        entry.get("top_category", ""), entry.get("category", ""),
                        entry.get("poster_url", ""), entry.get("original_name", ""),
                        entry["updated_at"],
                    ),
                )
            else:
                db.execute(
                    """
                    INSERT INTO core_library_ledger(
                        work_key, media_type, tmdb_id, title, year, season, episode,
                        object_id, provider_id, pickcode, sha1, size, cloud_path,
                        rule_group, priority_rank, priority_label, pri_order,
                        strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(work_key) DO UPDATE SET
                        title=excluded.title, year=excluded.year,
                        season=excluded.season, episode=excluded.episode,
                        object_id=excluded.object_id, provider_id=excluded.provider_id,
                        pickcode=excluded.pickcode, sha1=excluded.sha1, size=excluded.size,
                        cloud_path=excluded.cloud_path, rule_group=excluded.rule_group,
                        priority_rank=excluded.priority_rank, priority_label=excluded.priority_label,
                        pri_order=excluded.pri_order, strm_path=excluded.strm_path,
                        strm_status=excluded.strm_status,
                        top_category=excluded.top_category,
                        category=excluded.category,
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
                        entry.get("top_category", ""), entry.get("category", ""),
                        entry.get("poster_url", ""), entry.get("original_name", ""),
                        entry["updated_at"],
                    ),
                )
        pruned += cleanup_ghost_ledger_rows(db)
    invalidate_library_ledger_cache()
    return {
        "indexed": len(sanitized_entries),
        "unrecognized": unrecognized,
        "pruned": pruned,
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
    incremental: bool = True,
    prune_missing: bool = False,
) -> dict:
    """将 115 资源库已索引文件同步至资源库账本，默认增量跳过未变更文件并可清理已删除记录。"""
    existing_by_work, _ = _load_ledger_maps(store)
    sync_stats: dict = {}
    best_by_work, unrecognized = collect_library_ledger_entries(
        library_files,
        config,
        adapter,
        now=now,
        on_progress=on_progress,
        cancel_event=cancel_event,
        transfer_index=transfer_index,
        existing_ledger=existing_by_work,
        incremental=incremental,
        stats_out=sync_stats,
    )
    res = persist_library_ledger_entries(
        store,
        best_by_work,
        unrecognized=unrecognized,
        rule_group=config.priority_rule_group,
        prune_missing=prune_missing,
    )
    res.update(sync_stats)
    return res


_LEDGER_VIEW_CACHE_LOCK = Lock()
_LEDGER_VIEW_CACHE: dict[tuple, dict] = {}
_LEDGER_WRITE_EPOCH = 0
_LEDGER_VIEW_CACHE_MAX = 4

_SQL_NOT_GHOST_TV = """
NOT (
    LOWER(TRIM(COALESCE(media_type, ''))) = 'tv'
    AND (
        season IS NULL OR episode IS NULL
        OR TYPEOF(season) NOT IN ('integer', 'real')
        OR TYPEOF(episode) NOT IN ('integer', 'real')
        OR CAST(episode AS INTEGER) <= 0
        OR TRIM(COALESCE(work_key, '')) LIKE '%:S00E00'
        OR INSTR(COALESCE(work_key, ''), ':f') > 0
    )
)
""".strip()

_SQL_DEDUP_CTE = f"""
WITH _dedup AS (
    SELECT
        *,
        ROW_NUMBER() OVER (
            PARTITION BY CASE WHEN TRIM(COALESCE(cloud_path, '')) = '' THEN work_key ELSE TRIM(cloud_path) END
            ORDER BY updated_at DESC, work_key ASC
        ) AS _rn
    FROM core_library_ledger
    WHERE {_SQL_NOT_GHOST_TV}
)
""".strip()


def invalidate_library_ledger_cache() -> None:
    """台账数据发生变更时递增写版本并清空资源库视图缓存。"""
    global _LEDGER_WRITE_EPOCH
    with _LEDGER_VIEW_CACHE_LOCK:
        _LEDGER_WRITE_EPOCH += 1
        _LEDGER_VIEW_CACHE.clear()


def _resolve_normalized_categories(
    cloud_path: str,
    raw_top: str,
    raw_cat: str,
    media_type: str,
    title: str,
    root_specs: list[tuple[bool, tuple[str, ...], str]],
    sorted_roots: tuple[str, ...],
    dir_cache: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str, str]:
    inferred_top, inferred_sub = _infer_directory_categories_fast(
        cloud_path,
        root_specs,
        sorted_roots,
        title=title,
        dir_cache=dir_cache,
    )
    top_val = str(inferred_top or raw_top or "").strip("/")
    if not top_val:
        top_val = "电影" if media_type == "movie" else "电视剧"
    raw_cat_clean = str(raw_cat or "").strip("/")
    if inferred_top:
        sub_val = inferred_sub
    elif raw_cat_clean and raw_cat_clean != top_val and not looks_like_work_dir(raw_cat_clean, title):
        sub_val = raw_cat_clean
    else:
        sub_val = ""
    return top_val, sub_val


def _ledger_db_fingerprint(db) -> tuple:
    row = db.execute(
        """
        SELECT
            COUNT(*),
            COALESCE(MAX(updated_at), 0),
            COALESCE(SUM(COALESCE(size, 0)), 0),
            COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(strm_status, ''))) IN ('present', 'valid') THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN COALESCE(poster_url, '') <> '' THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(COALESCE(pri_order, 0)), 0),
            COALESCE(SUM(
                LENGTH(COALESCE(cloud_path, ''))
                + LENGTH(COALESCE(top_category, ''))
                + LENGTH(COALESCE(category, ''))
                + LENGTH(COALESCE(title, ''))
                + LENGTH(COALESCE(original_name, ''))
            ), 0)
        FROM core_library_ledger
        """
    ).fetchone()
    return tuple(row) if row is not None else (0, 0, 0, 0, 0, 0, 0)


def _has_duplicate_cloud_paths(db) -> bool:
    row = db.execute(
        f"""
        SELECT EXISTS(
            SELECT 1 FROM core_library_ledger
            WHERE TRIM(COALESCE(cloud_path, '')) <> ''
              AND {_SQL_NOT_GHOST_TV}
            GROUP BY TRIM(cloud_path)
            HAVING COUNT(*) > 1
        )
        """
    ).fetchone()
    return bool(row and row[0])


def _get_or_build_ledger_snapshot(
    db,
    store,
    root_specs: list[tuple[bool, tuple[str, ...], str]],
    sorted_roots: tuple[str, ...],
) -> dict:
    """在 SQLite 侧完成幽灵过滤、重路径检查与按作品/分类的聚合，并按 DB 指纹安全缓存。"""
    fingerprint = _ledger_db_fingerprint(db)
    store_path = str(getattr(store, "path", ""))
    try:
        resolved_path = str(Path(store_path).resolve()) if store_path else ""
    except OSError:
        resolved_path = store_path
    with _LEDGER_VIEW_CACHE_LOCK:
        cache_key = (resolved_path, sorted_roots, _LEDGER_WRITE_EPOCH, fingerprint)
        cached = _LEDGER_VIEW_CACHE.get(cache_key)
        if cached is not None:
            return cached

    has_dups = _has_duplicate_cloud_paths(db)
    if has_dups:
        sql = f"""
            {_SQL_DEDUP_CTE}
            SELECT
                media_type,
                tmdb_id,
                CASE WHEN media_type = 'tv' THEN '' ELSE work_key END AS movie_wk,
                COALESCE(top_category, '') AS raw_top,
                COALESCE(category, '') AS raw_cat,
                MIN(work_key) AS sample_work_key,
                MIN(title) AS sample_title,
                MIN(year) AS sample_year,
                MIN(cloud_path) AS min_cloud_path,
                MAX(cloud_path) AS max_cloud_path,
                MAX(COALESCE(poster_url, '')) AS poster_url,
                MAX(COALESCE(original_name, '')) AS original_name,
                MIN(COALESCE(priority_label, '未命中')) AS priority_label,
                COUNT(*) AS episode_count,
                COALESCE(SUM(COALESCE(size, 0)), 0) AS total_size,
                MAX(COALESCE(updated_at, 0)) AS updated_at,
                COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(strm_status, ''))) IN ('present', 'valid') THEN 1 ELSE 0 END), 0) AS present_cnt
            FROM _dedup
            WHERE _rn = 1
            GROUP BY media_type, tmdb_id, CASE WHEN media_type = 'tv' THEN '' ELSE work_key END, COALESCE(top_category, ''), COALESCE(category, '')
        """
    else:
        sql = f"""
            SELECT
                media_type,
                tmdb_id,
                CASE WHEN media_type = 'tv' THEN '' ELSE work_key END AS movie_wk,
                COALESCE(top_category, '') AS raw_top,
                COALESCE(category, '') AS raw_cat,
                MIN(work_key) AS sample_work_key,
                MIN(title) AS sample_title,
                MIN(year) AS sample_year,
                MIN(cloud_path) AS min_cloud_path,
                MAX(cloud_path) AS max_cloud_path,
                MAX(COALESCE(poster_url, '')) AS poster_url,
                MAX(COALESCE(original_name, '')) AS original_name,
                MIN(COALESCE(priority_label, '未命中')) AS priority_label,
                COUNT(*) AS episode_count,
                COALESCE(SUM(COALESCE(size, 0)), 0) AS total_size,
                MAX(COALESCE(updated_at, 0)) AS updated_at,
                COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(strm_status, ''))) IN ('present', 'valid') THEN 1 ELSE 0 END), 0) AS present_cnt
            FROM core_library_ledger
            WHERE {_SQL_NOT_GHOST_TV}
            GROUP BY media_type, tmdb_id, CASE WHEN media_type = 'tv' THEN '' ELSE work_key END, COALESCE(top_category, ''), COALESCE(category, '')
        """
    sql_rows = db.execute(sql).fetchall()

    dir_cache: dict[tuple[str, str], tuple[str, str]] = {}
    buckets: list[dict] = []
    split_tv_ids: set[str] = set()
    provisional_tv_buckets: list[tuple] = []

    for r in sql_rows:
        mtype = str(r[0] or "")
        tid = str(r[1] or "")
        movie_wk = str(r[2] or "")
        raw_top = str(r[3] or "")
        raw_cat = str(r[4] or "")
        sample_wk = str(r[5] or "")
        sample_title = str(r[6] or "")
        sample_year = r[7]
        min_cp = str(r[8] or "")
        max_cp = str(r[9] or "")
        poster = str(r[10] or "")
        orig_name = str(r[11] or "")
        prio_label = str(r[12] or "未命中")
        ep_cnt = int(r[13] or 0)
        tot_size = int(r[14] or 0)
        upd_at = int(r[15] or 0)
        pres_cnt = int(r[16] or 0)

        top_val, sub_val = _resolve_normalized_categories(
            min_cp, raw_top, raw_cat, mtype, sample_title, root_specs, sorted_roots, dir_cache,
        )
        if mtype == "tv" and ep_cnt > 1 and min_cp != max_cp:
            top_max, sub_max = _resolve_normalized_categories(
                max_cp, raw_top, raw_cat, mtype, sample_title, root_specs, sorted_roots, dir_cache,
            )
            if (top_val, sub_val) != (top_max, sub_max):
                split_tv_ids.add(tid)
                continue

        if mtype == "tv":
            provisional_tv_buckets.append((
                tid, top_val, sub_val, sample_title, sample_year, min_cp,
                poster, orig_name, prio_label, ep_cnt, tot_size, upd_at, pres_cnt,
            ))
        else:
            buckets.append({
                "work_key": movie_wk or sample_wk,
                "media_type": mtype,
                "tmdb_id": tid,
                "title": sample_title,
                "year": sample_year,
                "top_category": top_val,
                "category": sub_val,
                "poster_url": poster,
                "original_name": orig_name,
                "priority_label": prio_label,
                "cloud_path": min_cp,
                "episode_count": ep_cnt,
                "total_size": tot_size,
                "updated_at": upd_at,
                "present_cnt": pres_cnt,
            })

    # 仅保留未被跨分类拆分的剧集桶，跨分类脏数据仅按 tmdb_id 走索引精确展开
    for rec in provisional_tv_buckets:
        if rec[0] in split_tv_ids:
            continue
        (
            tid, top_val, sub_val, sample_title, sample_year, min_cp,
            poster, orig_name, prio_label, ep_cnt, tot_size, upd_at, pres_cnt,
        ) = rec
        buckets.append({
            "work_key": f"tv:{tid}",
            "media_type": "tv",
            "tmdb_id": tid,
            "title": sample_title,
            "year": sample_year,
            "top_category": top_val,
            "category": sub_val,
            "poster_url": poster,
            "original_name": orig_name,
            "priority_label": prio_label,
            "cloud_path": min_cp,
            "episode_count": ep_cnt,
            "total_size": tot_size,
            "updated_at": upd_at,
            "present_cnt": pres_cnt,
        })

    if split_tv_ids:
        placeholders = ",".join("?" for _ in split_tv_ids)
        if has_dups:
            ep_sql = f"""
                {_SQL_DEDUP_CTE}
                SELECT work_key, tmdb_id, title, year, cloud_path, COALESCE(top_category, ''), COALESCE(category, ''),
                       COALESCE(poster_url, ''), COALESCE(original_name, ''), COALESCE(priority_label, '未命中'),
                       COALESCE(size, 0), COALESCE(updated_at, 0), COALESCE(strm_status, '')
                FROM _dedup
                WHERE _rn = 1 AND media_type = 'tv' AND tmdb_id IN ({placeholders})
            """
        else:
            ep_sql = f"""
                SELECT work_key, tmdb_id, title, year, cloud_path, COALESCE(top_category, ''), COALESCE(category, ''),
                       COALESCE(poster_url, ''), COALESCE(original_name, ''), COALESCE(priority_label, '未命中'),
                       COALESCE(size, 0), COALESCE(updated_at, 0), COALESCE(strm_status, '')
                FROM core_library_ledger
                WHERE media_type = 'tv' AND tmdb_id IN ({placeholders}) AND {_SQL_NOT_GHOST_TV}
            """
        split_agg: dict[tuple[str, str, str], dict] = {}
        for er in db.execute(ep_sql, tuple(split_tv_ids)).fetchall():
            tid = str(er[1] or "")
            etitle = str(er[2] or "")
            ecp = str(er[4] or "")
            top_val, sub_val = _resolve_normalized_categories(
                ecp, str(er[5] or ""), str(er[6] or ""), "tv", etitle, root_specs, sorted_roots, dir_cache,
            )
            bkey = (tid, top_val, sub_val)
            cur = split_agg.get(bkey)
            is_pres = 1 if normalize_strm_status(er[12]) == "present" else 0
            if cur is None:
                split_agg[bkey] = {
                    "work_key": f"tv:{tid}",
                    "media_type": "tv",
                    "tmdb_id": tid,
                    "title": etitle,
                    "year": er[3],
                    "top_category": top_val,
                    "category": sub_val,
                    "poster_url": str(er[7] or ""),
                    "original_name": str(er[8] or ""),
                    "priority_label": str(er[9] or "未命中"),
                    "cloud_path": ecp,
                    "episode_count": 1,
                    "total_size": int(er[10] or 0),
                    "updated_at": int(er[11] or 0),
                    "present_cnt": is_pres,
                }
            else:
                cur["episode_count"] += 1
                cur["total_size"] += int(er[10] or 0)
                cur["updated_at"] = max(cur["updated_at"], int(er[11] or 0))
                cur["present_cnt"] += is_pres
                if not cur["poster_url"] and er[7]:
                    cur["poster_url"] = str(er[7])
        buckets.extend(split_agg.values())

    top_cats_set: set[str] = set()
    cats_by_top_sets: dict[str, set[str]] = {}
    cats_movie: set[str] = set()
    cats_tv: set[str] = set()
    for b in buckets:
        tv = b["top_category"]
        sv = b["category"]
        top_cats_set.add(tv)
        cats_by_top_sets.setdefault(tv, set())
        if sv:
            cats_by_top_sets[tv].add(sv)
            if b["media_type"] == "movie":
                cats_movie.add(sv)
            elif b["media_type"] == "tv":
                cats_tv.add(sv)

    known_order = {name: idx for idx, name in enumerate(_KNOWN_TOP_CATEGORIES)}
    top_categories = sorted(top_cats_set, key=lambda name: (known_order.get(name, 999), name))
    categories_by_top = {k: sorted(cats_by_top_sets.get(k, set())) for k in top_categories}
    categories_by_type = {"movie": sorted(cats_movie), "tv": sorted(cats_tv)}

    snapshot = {
        "has_dups": has_dups,
        "buckets": buckets,
        "top_categories": top_categories,
        "categories_by_top": categories_by_top,
        "categories_by_type": categories_by_type,
    }
    with _LEDGER_VIEW_CACHE_LOCK:
        if len(_LEDGER_VIEW_CACHE) >= _LEDGER_VIEW_CACHE_MAX:
            _LEDGER_VIEW_CACHE.clear()
        _LEDGER_VIEW_CACHE[cache_key] = snapshot
    return snapshot


def _build_grouped_movie_item(row_or_bucket: dict) -> dict:
    """构造 grouped=True 的瘦身电影卡片字段（仅保留前端展示与既有契约所需字段）。"""
    size_val = int(row_or_bucket.get("total_size") if "total_size" in row_or_bucket else (row_or_bucket.get("size") or 0))
    if "present_cnt" in row_or_bucket:
        strm_status = "present" if int(row_or_bucket.get("present_cnt") or 0) > 0 else "missing"
    else:
        strm_status = normalize_strm_status(row_or_bucket.get("strm_status"))
    return {
        "work_key": row_or_bucket["work_key"],
        "media_type": row_or_bucket["media_type"],
        "tmdb_id": str(row_or_bucket.get("tmdb_id") or ""),
        "title": str(row_or_bucket.get("title") or ""),
        "year": row_or_bucket.get("year"),
        "top_category": str(row_or_bucket.get("top_category") or ""),
        "category": str(row_or_bucket.get("category") or ""),
        "poster_url": str(row_or_bucket.get("poster_url") or ""),
        "original_name": str(row_or_bucket.get("original_name") or ""),
        "is_series_group": False,
        "episode_count": 1,
        "size": size_val,
        "total_size": size_val,
        "priority_label": str(row_or_bucket.get("priority_label") or "未命中"),
        "strm_status": strm_status,
        "cloud_path": str(row_or_bucket.get("cloud_path") or ""),
        "updated_at": int(row_or_bucket.get("updated_at") or 0),
    }


def _build_grouped_tv_item(
    tid: str,
    eps_raw: list[dict],
    *,
    include_episodes: bool = True,
) -> dict:
    """按单部剧集分集列表汇总生成瘦身剧集卡片（与既有聚合口径严格一致）。"""
    eps = sorted(
        eps_raw,
        key=lambda e: (int(e.get("season") or 0), int(e.get("episode") or 0), e["work_key"]),
    )
    head = eps[0]
    seasons = sorted({int(e.get("season") or 0) for e in eps if e.get("season") is not None})
    present_cnt = sum(1 for e in eps if e.get("strm_status") == "present")
    missing_cnt = len(eps) - present_cnt
    strm_status = "present" if missing_cnt == 0 else ("missing" if present_cnt == 0 else "partial")
    matched_eps = [e for e in eps if int(e.get("pri_order") or 0) > 0]
    if not matched_eps:
        prio_summary = "未命中"
    else:
        best_ep = max(matched_eps, key=lambda e: (int(e.get("pri_order") or 0), -int(e.get("priority_rank") or 999)))
        prio_summary = str(best_ep.get("priority_label") or f"P{int(best_ep.get('priority_rank') or 999)}")
    series_size = sum(int(e.get("size") or 0) for e in eps)
    series_top = next((str(e.get("top_category") or "") for e in eps if e.get("top_category")), "")
    series_cat = next((str(e.get("category") or "") for e in eps if e.get("category")), "")
    series_poster = next((str(e.get("poster_url") or "") for e in eps if e.get("poster_url")), "")
    common_dir = head["cloud_path"]
    parent_parts_list: list[list[str]] = []
    for e in eps:
        cp = str(e.get("cloud_path") or "")
        if not cp:
            continue
        idx = cp.rfind("/")
        parent = cp[:idx] if idx > 0 else ("/" if cp.startswith("/") else "")
        if parent:
            segs = [p for p in parent.split("/") if p]
            if parent.startswith("/"):
                segs = ["/"] + segs
            parent_parts_list.append(segs)
    if parent_parts_list:
        min_len = min(len(p) for p in parent_parts_list)
        first = parent_parts_list[0]
        common: list[str] = []
        for idx in range(min_len):
            seg = first[idx]
            if all(p[idx] == seg for p in parent_parts_list):
                common.append(seg)
            else:
                break
        if len(common) >= 2:
            common_dir = "/" + "/".join(common[1:]) if common[0] == "/" else "/".join(common)
    item = {
        "work_key": f"tv:{tid}",
        "media_type": "tv",
        "tmdb_id": tid,
        "title": head["title"],
        "year": head["year"],
        "top_category": series_top,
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
    }
    if include_episodes:
        item["episodes"] = [
            {
                "work_key": e["work_key"],
                "season": e.get("season"),
                "episode": e.get("episode"),
                "size": int(e.get("size") or 0),
                "priority_label": e.get("priority_label", "未命中"),
                "strm_status": e.get("strm_status", "missing"),
                "cloud_path": e.get("cloud_path", ""),
            }
            for e in eps
        ]
    return item


def _apply_cached_posters(page_items: list[dict]) -> None:
    """仅从进程内缓存 O(1) 回填缺海报项，绝不发起阻塞网络请求。"""
    for item in page_items:
        if str(item.get("poster_url") or "").strip():
            continue
        tid = str(item.get("tmdb_id") or "").strip()
        mtype = "tv" if str(item.get("media_type") or "").lower() == "tv" else "movie"
        title = str(item.get("title") or "").strip()
        year = item.get("year")
        cache_key = f"{mtype}:{tid}" if tid else f"{mtype}:title:{title}:{year or ''}"
        cached = _POSTER_FALLBACK_CACHE.get(cache_key)
        if cached:
            item["poster_url"] = cached


def list_library_ledger(
    store,
    *,
    media_type: str = "",
    top_category: str = "",
    category: str = "",
    query: str = "",
    strm_filter: str = "",
    page: int = 1,
    page_size: int = 50,
    grouped: bool = False,
    library_roots: tuple[str, ...] | list[str] = (),
    include_episodes: bool = True,
    backfill_posters: bool = False,
) -> dict:
    root_specs, sorted_roots = _prepare_root_specs(library_roots)
    q_raw = str(query or "").strip()
    q_lower = q_raw.lower()
    top_filter = str(top_category or "").strip("/")
    cat_filter = str(category or "").strip("/")
    sf = str(strm_filter or "").strip().lower()

    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {
                "total": 0, "total_works": 0, "total_movies": 0, "total_tv_works": 0, "total_episodes": 0,
                "total_missing_strm": 0,
                "page": page, "page_size": page_size, "total_pages": 0, "grouped": grouped,
                "top_categories": [], "categories_by_top": {},
                "categories_by_type": {"movie": [], "tv": []}, "items": [],
            }

        # 快速路径：grouped=True 且无搜索关键字时，直接复用 SQL 聚合+指纹缓存，仅对当前页剧集按索引查分集
        if grouped and not q_lower:
            snapshot = _get_or_build_ledger_snapshot(db, store, root_specs, sorted_roots)
            top_categories = snapshot["top_categories"]
            categories_by_top = snapshot["categories_by_top"]
            categories_by_type = snapshot["categories_by_type"]
            has_dups = snapshot["has_dups"]

            total_movies = 0
            total_episodes = 0
            tv_merged: dict[str, dict] = {}
            movie_buckets: list[dict] = []
            distinct_works_set: set[tuple[str, str]] = set()
            for b in snapshot["buckets"]:
                mtype = b["media_type"]
                if media_type in ("movie", "tv") and mtype != media_type:
                    continue
                if top_filter and b["top_category"] != top_filter:
                    continue
                if cat_filter and b["category"] != cat_filter:
                    continue
                distinct_works_set.add((mtype, b["tmdb_id"]))
                if mtype == "movie":
                    total_movies += int(b["episode_count"])
                    movie_buckets.append(b)
                elif mtype == "tv":
                    ep_cnt = int(b["episode_count"])
                    total_episodes += ep_cnt
                    tid = b["tmdb_id"]
                    cur = tv_merged.get(tid)
                    if cur is None:
                        tv_merged[tid] = {
                            "work_key": f"tv:{tid}",
                            "media_type": "tv",
                            "tmdb_id": tid,
                            "episode_count": ep_cnt,
                            "present_cnt": int(b["present_cnt"]),
                            "updated_at": int(b["updated_at"]),
                            "total_size": int(b["total_size"]),
                        }
                    else:
                        cur["episode_count"] += ep_cnt
                        cur["present_cnt"] += int(b["present_cnt"])
                        cur["total_size"] += int(b["total_size"])
                        if int(b["updated_at"]) > cur["updated_at"]:
                            cur["updated_at"] = int(b["updated_at"])
                else:
                    movie_buckets.append(b)

            total_tv_works = len(tv_merged)
            distinct_works = len(distinct_works_set)

            # 统一汇总作品顺序并计算缺 STRM 作品数
            work_stubs: list[tuple[int, str, bool, dict]] = []
            total_missing_strm = 0
            for mb in movie_buckets:
                is_missing = int(mb["present_cnt"]) <= 0
                if is_missing:
                    total_missing_strm += 1
                if sf == "missing" and not is_missing:
                    continue
                work_stubs.append((-int(mb["updated_at"]), str(mb["work_key"]), False, mb))
            for tid, tb in tv_merged.items():
                is_missing = int(tb["present_cnt"]) < int(tb["episode_count"])
                if is_missing:
                    total_missing_strm += 1
                if sf == "missing" and not is_missing:
                    continue
                work_stubs.append((-int(tb["updated_at"]), str(tb["work_key"]), True, tb))

            work_stubs.sort(key=lambda x: (x[0], x[1]))
            total = len(work_stubs)
            total_pages = (total + page_size - 1) // page_size if total > 0 else 0
            start = (page - 1) * page_size
            page_stubs = work_stubs[start:start + page_size]

            # 仅对当前页内的剧集作品按索引 (media_type, tmdb_id) 一次性查出分集
            page_tv_ids = [stub[3]["tmdb_id"] for stub in page_stubs if stub[2]]
            tv_eps_by_tid: dict[str, list[dict]] = {}
            if page_tv_ids:
                placeholders = ",".join("?" for _ in page_tv_ids)
                if has_dups:
                    ep_sql = f"""
                        {_SQL_DEDUP_CTE}
                        SELECT work_key, media_type, tmdb_id, title, year, season, episode, size,
                               priority_rank, priority_label, pri_order, strm_status, cloud_path,
                               top_category, category, poster_url, original_name, updated_at
                        FROM _dedup
                        WHERE _rn = 1 AND media_type = 'tv' AND tmdb_id IN ({placeholders})
                    """
                else:
                    ep_sql = f"""
                        SELECT work_key, media_type, tmdb_id, title, year, season, episode, size,
                               priority_rank, priority_label, pri_order, strm_status, cloud_path,
                               top_category, category, poster_url, original_name, updated_at
                        FROM core_library_ledger
                        WHERE media_type = 'tv' AND tmdb_id IN ({placeholders}) AND {_SQL_NOT_GHOST_TV}
                    """
                ep_dir_cache: dict[tuple[str, str], tuple[str, str]] = {}
                for row_raw in db.execute(ep_sql, tuple(page_tv_ids)).fetchall():
                    er = dict(row_raw)
                    er["strm_status"] = normalize_strm_status(er.get("strm_status"))
                    tv_top, tv_sub = _resolve_normalized_categories(
                        str(er.get("cloud_path") or ""),
                        str(er.get("top_category") or ""),
                        str(er.get("category") or ""),
                        "tv",
                        str(er.get("title") or ""),
                        root_specs,
                        sorted_roots,
                        ep_dir_cache,
                    )
                    er["top_category"] = tv_top
                    er["category"] = tv_sub
                    if top_filter and tv_top != top_filter:
                        continue
                    if cat_filter and tv_sub != cat_filter:
                        continue
                    tv_eps_by_tid.setdefault(str(er["tmdb_id"]), []).append(er)

            page_items: list[dict] = []
            for _neg_upd, _wk, is_tv, stub_data in page_stubs:
                if is_tv:
                    eps_list = tv_eps_by_tid.get(stub_data["tmdb_id"]) or []
                    if eps_list:
                        page_items.append(
                            _build_grouped_tv_item(
                                stub_data["tmdb_id"], eps_list, include_episodes=include_episodes,
                            )
                        )
                else:
                    page_items.append(_build_grouped_movie_item(stub_data))

            _apply_cached_posters(page_items)
            if backfill_posters:
                _backfill_page_posters(store, page_items)
            return {
                "total": total,
                "total_works": distinct_works,
                "total_movies": total_movies,
                "total_tv_works": total_tv_works,
                "total_episodes": total_episodes,
                "total_missing_strm": total_missing_strm,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "grouped": True,
                "top_categories": top_categories,
                "categories_by_top": categories_by_top,
                "categories_by_type": categories_by_type,
                "items": page_items,
            }

        # 搜索路径（grouped=True 且带 query）：分类列表直接复用 snapshot，明细行走 SQL 条件预过滤
        if grouped and q_lower:
            snapshot = _get_or_build_ledger_snapshot(db, store, root_specs, sorted_roots)
            top_categories = snapshot["top_categories"]
            categories_by_top = snapshot["categories_by_top"]
            categories_by_type = snapshot["categories_by_type"]
            has_dups = snapshot["has_dups"]
            can_sql_like = all(ch.isascii() or ch.lower() == ch.upper() for ch in q_raw)
            cols_sql = (
                "work_key, media_type, tmdb_id, title, year, season, episode, size, "
                "priority_rank, priority_label, pri_order, strm_status, cloud_path, "
                "top_category, category, poster_url, original_name, updated_at"
            )
            params: list = []
            extra_where: list[str] = []
            if media_type in ("movie", "tv"):
                extra_where.append("media_type = ?")
                params.append(media_type)
            if can_sql_like:
                escaped = q_lower.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like_pat = f"%{escaped}%"
                extra_where.append(
                    "(LOWER(COALESCE(title, '')) LIKE ? ESCAPE '\\' "
                    "OR LOWER(COALESCE(cloud_path, '')) LIKE ? ESCAPE '\\' "
                    "OR LOWER(COALESCE(original_name, '')) LIKE ? ESCAPE '\\' "
                    "OR CAST(COALESCE(tmdb_id, '') AS TEXT) = ?)"
                )
                params.extend([like_pat, like_pat, like_pat, q_raw])
            where_tail = (" AND " + " AND ".join(extra_where)) if extra_where else ""
            if has_dups:
                sql = (
                    f"{_SQL_DEDUP_CTE} SELECT {cols_sql} FROM _dedup "
                    f"WHERE _rn = 1{where_tail} ORDER BY updated_at DESC, work_key ASC"
                )
            else:
                sql = (
                    f"SELECT {cols_sql} FROM core_library_ledger "
                    f"WHERE {_SQL_NOT_GHOST_TV}{where_tail} ORDER BY updated_at DESC, work_key ASC"
                )
            raw_matched = [dict(r) for r in db.execute(sql, tuple(params)).fetchall()]

            dir_cache: dict[tuple[str, str], tuple[str, str]] = {}
            all_rows: list[dict] = []
            for row in raw_matched:
                row["strm_status"] = normalize_strm_status(row.get("strm_status"))
                top_val, sub_val = _resolve_normalized_categories(
                    str(row.get("cloud_path") or ""),
                    str(row.get("top_category") or ""),
                    str(row.get("category") or ""),
                    str(row.get("media_type") or ""),
                    str(row.get("title") or ""),
                    root_specs,
                    sorted_roots,
                    dir_cache,
                )
                row["top_category"] = top_val
                row["category"] = sub_val
                if top_filter and top_val != top_filter:
                    continue
                if cat_filter and sub_val != cat_filter:
                    continue
                hay_title = str(row.get("title") or "").lower()
                hay_path = str(row.get("cloud_path") or "").lower()
                hay_orig = str(row.get("original_name") or "").lower()
                if q_lower not in hay_title and q_lower not in hay_path and q_lower not in hay_orig and str(row.get("tmdb_id") or "") != q_raw:
                    continue
                all_rows.append(row)

            total_movies = sum(1 for r in all_rows if r["media_type"] == "movie")
            total_tv_works = len({str(r["tmdb_id"]) for r in all_rows if r["media_type"] == "tv"})
            total_episodes = sum(1 for r in all_rows if r["media_type"] == "tv")
            distinct_works = len({(r["media_type"], r["tmdb_id"]) for r in all_rows})

            tv_groups: dict[str, list[dict]] = {}
            grouped_stubs: list[tuple[int, str, bool, dict | str]] = []
            total_missing_strm = 0
            for row in all_rows:
                if row["media_type"] == "tv":
                    tv_groups.setdefault(str(row["tmdb_id"]), []).append(row)
                else:
                    is_missing = row["strm_status"] != "present"
                    if is_missing:
                        total_missing_strm += 1
                    if sf == "missing" and not is_missing:
                        continue
                    grouped_stubs.append((-int(row.get("updated_at") or 0), str(row["work_key"]), False, row))
            for tid, eps in tv_groups.items():
                pres = sum(1 for e in eps if e["strm_status"] == "present")
                is_missing = pres < len(eps)
                if is_missing:
                    total_missing_strm += 1
                if sf == "missing" and not is_missing:
                    continue
                max_upd = max(int(e.get("updated_at") or 0) for e in eps)
                grouped_stubs.append((-max_upd, f"tv:{tid}", True, tid))

            grouped_stubs.sort(key=lambda x: (x[0], x[1]))
            total = len(grouped_stubs)
            total_pages = (total + page_size - 1) // page_size if total > 0 else 0
            start = (page - 1) * page_size
            page_items = []
            for _neg_upd, _wk, is_tv, payload in grouped_stubs[start:start + page_size]:
                if is_tv:
                    page_items.append(
                        _build_grouped_tv_item(str(payload), tv_groups[str(payload)], include_episodes=include_episodes)
                    )
                else:
                    page_items.append(_build_grouped_movie_item(payload))  # type: ignore[arg-type]

            _apply_cached_posters(page_items)
            if backfill_posters:
                _backfill_page_posters(store, page_items)
            return {
                "total": total,
                "total_works": distinct_works,
                "total_movies": total_movies,
                "total_tv_works": total_tv_works,
                "total_episodes": total_episodes,
                "total_missing_strm": total_missing_strm,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "grouped": True,
                "top_categories": top_categories,
                "categories_by_top": categories_by_top,
                "categories_by_type": categories_by_type,
                "items": page_items,
            }

        # 非分组模式（grouped=False）：保留完整行字段兼容内部调用与测试，复用快速目录推断
        raw_rows = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM core_library_ledger ORDER BY updated_at DESC, work_key ASC"
            ).fetchall()
        ]

    all_unfiltered: list[dict] = []
    seen_paths: set[str] = set()
    for row in raw_rows:
        if is_ghost_tv_entry(row):
            continue
        cpath = str(row.get("cloud_path") or "").strip()
        if cpath and cpath in seen_paths:
            continue
        if cpath:
            seen_paths.add(cpath)
        row["strm_status"] = normalize_strm_status(row.get("strm_status"))
        all_unfiltered.append(row)

    top_cats_set: set[str] = set()
    cats_by_top_sets: dict[str, set[str]] = {}
    cats_movie: set[str] = set()
    cats_tv: set[str] = set()
    dir_cache: dict[tuple[str, str], tuple[str, str]] = {}
    for row in all_unfiltered:
        row.setdefault("top_category", "")
        row.setdefault("category", "")
        row.setdefault("poster_url", "")
        row.setdefault("original_name", "")
        top_val, sub_val = _resolve_normalized_categories(
            str(row.get("cloud_path") or ""),
            str(row.get("top_category") or ""),
            str(row.get("category") or ""),
            str(row.get("media_type") or ""),
            str(row.get("title") or ""),
            root_specs,
            sorted_roots,
            dir_cache,
        )
        row["top_category"] = top_val
        row["category"] = sub_val

        top_cats_set.add(top_val)
        cats_by_top_sets.setdefault(top_val, set())
        if sub_val:
            cats_by_top_sets[top_val].add(sub_val)
            if row["media_type"] == "movie":
                cats_movie.add(sub_val)
            elif row["media_type"] == "tv":
                cats_tv.add(sub_val)

    known_order = {name: idx for idx, name in enumerate(_KNOWN_TOP_CATEGORIES)}
    top_categories = sorted(top_cats_set, key=lambda name: (known_order.get(name, 999), name))
    categories_by_top = {k: sorted(cats_by_top_sets.get(k, set())) for k in top_categories}
    categories_by_type = {"movie": sorted(cats_movie), "tv": sorted(cats_tv)}

    all_rows = []
    for row in all_unfiltered:
        if media_type in ("movie", "tv") and row["media_type"] != media_type:
            continue
        if top_filter and str(row.get("top_category") or "").strip("/") != top_filter:
            continue
        if cat_filter and str(row.get("category") or "").strip("/") != cat_filter:
            continue
        if q_lower:
            hay_title = str(row.get("title") or "").lower()
            hay_path = str(row.get("cloud_path") or "").lower()
            hay_orig = str(row.get("original_name") or "").lower()
            if q_lower not in hay_title and q_lower not in hay_path and q_lower not in hay_orig and str(row.get("tmdb_id") or "") != q_raw:
                continue
        all_rows.append(row)

    total_movies = sum(1 for r in all_rows if r["media_type"] == "movie")
    total_tv_works = len({str(r["tmdb_id"]) for r in all_rows if r["media_type"] == "tv"})
    total_episodes = sum(1 for r in all_rows if r["media_type"] == "tv")
    distinct_works = len({(r["media_type"], r["tmdb_id"]) for r in all_rows})
    total_missing_strm = sum(1 for r in all_rows if normalize_strm_status(r.get("strm_status")) != "present")
    if sf == "missing":
        all_rows = [r for r in all_rows if normalize_strm_status(r.get("strm_status")) != "present"]
    total = len(all_rows)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "total_works": distinct_works,
        "total_movies": total_movies,
        "total_tv_works": total_tv_works,
        "total_episodes": total_episodes,
        "total_missing_strm": total_missing_strm,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "grouped": False,
        "top_categories": top_categories,
        "categories_by_top": categories_by_top,
        "categories_by_type": categories_by_type,
        "items": [{**r, "total_size": int(r.get("size") or 0)} for r in all_rows[start:start + page_size]],
    }


_POSTER_FALLBACK_CACHE: dict[str, str] = {}


def _resolve_missing_poster_url(
    media_type: str,
    tmdb_id: str,
    title: str = "",
    year: int | None = None,
    *,
    poster_fetcher=None,
) -> str:
    """当账本条目缺少海报时，优先回退 TMDB、其次豆瓣补齐海报（带进程内缓存）。"""
    tid = str(tmdb_id or "").strip()
    mtype = "tv" if str(media_type or "").lower() == "tv" else "movie"
    cache_key = f"{mtype}:{tid}" if tid else f"{mtype}:title:{title}:{year or ''}"
    if cache_key in _POSTER_FALLBACK_CACHE:
        return _POSTER_FALLBACK_CACHE[cache_key]

    url = ""
    try:
        if poster_fetcher is not None:
            url = str(poster_fetcher(mtype, tid, title, year) or "").strip()
        else:
            from app.chain.media import MediaChain
            from app.schemas.types import MediaType

            mp_mtype = MediaType.TV if mtype == "tv" else MediaType.MOVIE
            info = None
            if tid.isdigit():
                try:
                    info = MediaChain().recognize_media(mtype=mp_mtype, tmdbid=int(tid))
                except Exception:
                    info = None
            if info is not None:
                raw_p = str(
                    getattr(info, "poster_path", "")
                    or (getattr(info, "tmdb_info", None) or {}).get("poster_path", "")
                    or ""
                ).strip()
                if raw_p:
                    url = f"https://image.tmdb.org/t/p/w500{raw_p}" if raw_p.startswith("/") else raw_p
            if not url and title:
                try:
                    from app.chain.douban import DoubanChain
                    from app.sdk.media import MetaInfo

                    hits = DoubanChain().search_medias(meta=MetaInfo(title=f"{title} {year}" if year else title)) or []
                    for h in hits[:3]:
                        h_poster = str(getattr(h, "poster_path", "") or "").strip()
                        if h_poster:
                            url = h_poster
                            break
                except Exception:
                    pass
    except Exception:
        url = ""

    if len(_POSTER_FALLBACK_CACHE) >= 4000:
        _POSTER_FALLBACK_CACHE.clear()
    _POSTER_FALLBACK_CACHE[cache_key] = url
    return url


def _backfill_page_posters(store, page_items: list[dict], *, max_lookups: int = 12, poster_fetcher=None) -> int:
    """对当前页缺少海报的在库作品回退补齐 TMDB/豆瓣海报并持久化回写 core_library_ledger（仅补空不覆盖）。"""
    filled = 0
    updates: list[tuple[str, str, str]] = []
    lookups = 0
    for item in page_items:
        if str(item.get("poster_url") or "").strip():
            continue
        tid = str(item.get("tmdb_id") or "").strip()
        mtype = str(item.get("media_type") or "movie")
        title = str(item.get("title") or "").strip()
        year = item.get("year")
        if not tid and not title:
            continue
        if lookups >= max_lookups:
            break
        lookups += 1
        found = _resolve_missing_poster_url(mtype, tid, title, year, poster_fetcher=poster_fetcher)
        if found:
            item["poster_url"] = found
            filled += 1
            if tid:
                updates.append((found, mtype, tid))
    if updates:
        try:
            with store.write() as db:
                for p_url, mtype, tid in updates:
                    db.execute(
                        "UPDATE core_library_ledger SET poster_url=? WHERE media_type=? AND tmdb_id=? AND poster_url=''",
                        (p_url, mtype, tid),
                    )
            invalidate_library_ledger_cache()
        except Exception:
            pass
    return filled


def _resolve_missing_pickcode(store, cloud_path: str, storage: str = "") -> str:
    """当账本记录缺少 pickcode 时，尝试从本地云端索引或 MP StorageChain 只读补查。"""
    cpath = str(cloud_path or "").strip()
    if not cpath:
        return ""
    try:
        with store.read() as db:
            has_paths = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_paths'"
            ).fetchone()
            has_revs = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_revisions'"
            ).fetchone()
            if has_paths and has_revs:
                row = db.execute(
                    """
                    SELECT r.pickcode
                    FROM cloud_paths p
                    JOIN cloud_revisions r ON r.id = p.revision_id
                    JOIN cloud_objects o ON o.id = p.object_id
                    WHERE p.path=? AND p.until IS NULL
                      AND r.pickcode IS NOT NULL AND r.pickcode<>''
                    ORDER BY r.observed_at DESC, r.id DESC
                    LIMIT 1
                    """,
                    (cpath,),
                ).fetchone()
                if row and row["pickcode"]:
                    return str(row["pickcode"])
    except Exception:
        pass
    try:
        sid = _resolve_u115_storage_id(storage) if storage else "u115"
        from app.chain.storage import StorageChain  # type: ignore
        sc = StorageChain()
        item = sc.get_file_item(sid, Path(cpath)) if hasattr(sc, "get_file_item") else None
        if item is not None and getattr(item, "pickcode", ""):
            return str(getattr(item, "pickcode"))
    except Exception:
        pass
    return ""


_SEASON_DIR_NAME_RE = re.compile(r"^(?:Season\s*\d+|S\d{1,2}|第\s*\d+\s*季|Specials)$", re.IGNORECASE)


def validate_targeted_library_dir(target_dir: str, library_roots: list[str]) -> str:
    """校验定点重扫目录必须在已配置的 115 资源库根目录之内（严禁空路径、相对路径、.. 越界、根目录本身或库外目录）。"""
    raw = str(target_dir or "").strip().replace("\\", "/")
    if not raw or not raw.startswith("/"):
        raise ValueError("定点重扫目录必须为以 / 开头的 115 云端绝对路径")
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("定点重扫目录不允许包含 . 或 .. 路径段")
    norm_target = "/" + "/".join(parts)
    if norm_target == "/":
        raise ValueError("定点重扫目录不能为根目录 /")
    t_posix = PurePosixPath(norm_target)
    matched_root = False
    for r in library_roots or []:
        r_parts = [p for p in str(r or "").strip().replace("\\", "/").split("/") if p]
        if not r_parts:
            continue
        r_clean = "/" + "/".join(r_parts)
        r_posix = PurePosixPath(r_clean)
        if t_posix == r_posix:
            raise ValueError("定点重扫目录须为资源库根目录下的具体作品或季目录，全库扫描请使用「全量重扫」")
        if t_posix.is_relative_to(r_posix):
            matched_root = True
            break
    if not matched_root:
        raise ValueError(f"定点重扫目录越界：「{norm_target}」不在已配置的 115 资源库根目录范围内")
    return norm_target


def derive_work_dir_from_cloud_path(cloud_path: str, library_roots: list[str]) -> str:
    """从作品某集云端文件路径推导其作品目录（若父目录为 Season N 则自动上溯一层到作品目录），并执行越界校验。"""
    raw = str(cloud_path or "").strip().replace("\\", "/")
    if not raw or not raw.startswith("/"):
        raise ValueError("作品路径必须为以 / 开头的 115 云端绝对路径")
    p = PurePosixPath("/" + "/".join(seg for seg in raw.split("/") if seg))
    # 若传入的是带常见视频后缀的文件路径，先取父目录
    cand = p.parent if p.suffix.lstrip(".").lower() in _VIDEO_EXTS else p
    if _SEASON_DIR_NAME_RE.match(cand.name) and str(cand.parent) != "/":
        parent_cand = cand.parent
        try:
            return validate_targeted_library_dir(str(parent_cand), library_roots)
        except ValueError:
            pass
    return validate_targeted_library_dir(str(cand), library_roots)


def repair_missing_strm_and_scrape(
    store,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    work_keys: list[str] | None = None,
    build_strm_url: Callable[..., str] | None = None,
    write_strm: Callable[..., Path] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    now: int | None = None,
    ensure_tv_show_metadata: bool = False,
) -> dict:
    """对 115 资源库账本中缺失本地 .strm 的作品生成兼容 P115StrmHelper 的 .strm 并触发 MP 原生刮削。"""
    if build_strm_url is None or write_strm is None:
        exec_mod = (
            sys.modules.get(f"{__package__}.core_executor")
            or sys.modules.get("app.plugins.pt115orchestrator.core_executor")
        )
        if exec_mod is None:
            from . import core_executor as exec_mod
        if build_strm_url is None:
            build_strm_url = exec_mod.build_p115_strm_url
        if write_strm is None:
            write_strm = exec_mod.write_local_strm

    if not str(config.local_strm_root or "").strip():
        raise ValueError("请先在「通用配置」中配置本地 STRM 根目录并保存")
    if not str(config.strm_helper_origin or "").strip():
        raise ValueError("请先在「通用配置」中配置 115网盘STRM助手 地址并保存")

    stamp = int(time() * 1000) if now is None else int(now)
    requested_keys = [str(k).strip() for k in (work_keys or []) if str(k).strip()]

    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {
                "total_targets": 0, "repaired": 0, "scraped": 0, "failed": 0,
                "items": [], "real_115_writes": 0,
            }
        all_rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM core_library_ledger ORDER BY updated_at DESC, work_key ASC"
            ).fetchall()
        ]

    targets: list[dict] = []
    seen_wk: set[str] = set()
    for row in all_rows:
        if is_ghost_tv_entry(row):
            continue
        wk = str(row.get("work_key") or "")
        if wk in seen_wk:
            continue
        if requested_keys:
            matched = False
            for rk in requested_keys:
                if wk == rk:
                    matched = True
                    break
                # 兼容折叠剧集 work_key（tv:{tmdb_id}）批量补齐该剧下所有缺 STRM 分集
                if rk.startswith("tv:") and rk.count(":") == 1 and row.get("media_type") == "tv" and f"tv:{row.get('tmdb_id')}" == rk:
                    matched = True
                    break
            if not matched:
                continue
        cpath = str(row.get("cloud_path") or "").strip()
        if not cpath:
            continue
        existing_strm = str(row.get("strm_path") or "").strip() or compute_local_strm_path(
            cpath, config.u115_library_roots, config.local_strm_root,
        )
        strm_exists = bool(existing_strm and Path(existing_strm).is_file())
        if not requested_keys and normalize_strm_status(row.get("strm_status")) == "present" and strm_exists:
            continue
        if requested_keys and strm_exists and normalize_strm_status(row.get("strm_status")) == "present":
            continue
        seen_wk.add(wk)
        targets.append({**row, "_target_strm_path": existing_strm})

    # 若启用 ensure_tv_show_metadata（如定点重扫单部剧集），且该剧 STRM 已齐全但剧集根目录缺 poster/tvshow.nfo，
    # 选取 1 条已有 .strm 作为代表补触发剧集根目录元数据刮削（不重写已有 .strm，不覆盖已有海报/NFO）。
    metadata_only_targets: list[dict] = []
    if ensure_tv_show_metadata and requested_keys:
        repaired_tv_tids = {
            str(t.get("tmdb_id") or "")
            for t in targets
            if t.get("media_type") == "tv" and t.get("tmdb_id")
        }
        seen_meta_tids: set[str] = set()
        for row in all_rows:
            if is_ghost_tv_entry(row) or row.get("media_type") != "tv":
                continue
            wk = str(row.get("work_key") or "")
            tid = str(row.get("tmdb_id") or "")
            if not tid or tid in repaired_tv_tids or tid in seen_meta_tids:
                continue
            matched = False
            for rk in requested_keys:
                if wk == rk or (rk.startswith("tv:") and rk.count(":") == 1 and f"tv:{tid}" == rk):
                    matched = True
                    break
            if not matched:
                continue
            cpath = str(row.get("cloud_path") or "").strip()
            if not cpath:
                continue
            existing_strm = str(row.get("strm_path") or "").strip() or compute_local_strm_path(
                cpath, config.u115_library_roots, config.local_strm_root,
            )
            if not existing_strm or not Path(existing_strm).is_file():
                continue
            show_dir, _ = resolve_tv_scrape_dirs(existing_strm)
            assets = inspect_tv_show_metadata(show_dir)
            if assets["poster"] and assets["tvshow_nfo"]:
                seen_meta_tids.add(tid)
                continue
            seen_meta_tids.add(tid)
            metadata_only_targets.append({**row, "_target_strm_path": existing_strm})

    repaired = 0
    scraped = 0
    failed = 0
    outcomes: list[dict] = []
    total_targets = len(targets)

    for idx, row in enumerate(targets, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        wk = str(row["work_key"])
        cpath = str(row["cloud_path"])
        strm_path = str(row["_target_strm_path"])
        title = str(row.get("title") or PurePosixPath(cpath).stem)
        if on_progress is not None:
            on_progress({
                "processed_files": idx - 1,
                "total_files": total_targets,
                "repaired": repaired,
                "scraped": scraped,
                "failed": failed,
                "current_path": cpath,
                "message": f"正在补齐 STRM 并刮削 ({idx}/{total_targets})：{title}",
            })
        pickcode = str(row.get("pickcode") or "").strip() or _resolve_missing_pickcode(store, cpath, config.u115_storage)
        if not pickcode:
            failed += 1
            outcomes.append({
                "work_key": wk, "title": title, "cloud_path": cpath, "strm_path": strm_path,
                "repaired": False, "scraped": False, "error": "缺少 115 pickcode，请先执行一次增量同步",
            })
            continue
        try:
            strm_url = build_strm_url(
                config.strm_helper_origin,
                pickcode,
                PurePosixPath(cpath).name,
                url_format=config.strm_url_format,
            )
            write_strm(strm_path, config.local_strm_root, strm_url)
            repaired += 1
        except Exception as exc:
            failed += 1
            outcomes.append({
                "work_key": wk, "title": title, "cloud_path": cpath, "strm_path": strm_path,
                "repaired": False, "scraped": False, "error": f"生成 STRM 失败：{exc}",
            })
            continue

        scrape_ok = False
        scrape_err = ""
        try:
            scrape_res = adapter.scrape_strm(strm_path, {
                "media_type": row.get("media_type"),
                "tmdb_id": row.get("tmdb_id"),
                "title": title,
                "year": row.get("year"),
                "season": row.get("season"),
                "episode": row.get("episode"),
                "poster_url": str(row.get("poster_url") or ""),
            })
            scrape_ok = bool((scrape_res or {}).get("scraped", False))
            ov_source = str((scrape_res or {}).get("overview_source") or "")
            if scrape_ok:
                scraped += 1
            else:
                scrape_err = str((scrape_res or {}).get("error") or "刮削未返回成功")
        except Exception as exc:
            ov_source = ""
            scrape_err = str(exc)

        with store.write() as db:
            db.execute(
                """
                UPDATE core_library_ledger
                SET pickcode=CASE WHEN ?<>'' THEN ? ELSE pickcode END,
                    strm_path=?, strm_status='present', updated_at=?
                WHERE work_key=?
                """,
                (pickcode, pickcode, strm_path, stamp, wk),
            )
        invalidate_library_ledger_cache()
        outcomes.append({
            "work_key": wk, "title": title, "cloud_path": cpath, "strm_path": strm_path,
            "repaired": True, "scraped": scrape_ok, "overview_source": ov_source, "error": scrape_err,
        })

    for row in metadata_only_targets:
        if cancel_event is not None and cancel_event.is_set():
            break
        wk = str(row["work_key"])
        cpath = str(row["cloud_path"])
        strm_path = str(row["_target_strm_path"])
        title = str(row.get("title") or PurePosixPath(cpath).stem)
        scrape_ok = False
        scrape_err = ""
        try:
            scrape_res = adapter.scrape_strm(strm_path, {
                "media_type": row.get("media_type"),
                "tmdb_id": row.get("tmdb_id"),
                "title": title,
                "year": row.get("year"),
                "season": row.get("season"),
                "episode": row.get("episode"),
                "poster_url": str(row.get("poster_url") or ""),
                "scrape_episode_file": False,
            })
            scrape_ok = bool((scrape_res or {}).get("scraped", False))
            ov_source = str((scrape_res or {}).get("overview_source") or "")
            if scrape_ok:
                scraped += 1
            else:
                failed += 1
                scrape_err = str((scrape_res or {}).get("error") or "剧集根目录元数据刮削未返回成功")
        except Exception as exc:
            ov_source = ""
            failed += 1
            scrape_err = str(exc)
        outcomes.append({
            "work_key": wk, "title": title, "cloud_path": cpath, "strm_path": strm_path,
            "repaired": False, "metadata_healed": scrape_ok, "scraped": scrape_ok,
            "overview_source": ov_source, "error": scrape_err,
        })

    return {
        "total_targets": total_targets + len(metadata_only_targets),
        "repaired": repaired,
        "scraped": scraped,
        "failed": failed,
        "items": outcomes,
        "real_115_writes": 0,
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


def _load_ledger_map_for_works(store, work_keys: list[str] | set[str]) -> dict[str, dict]:
    """仅按本批次涉及的 work_key 集合分块查台账（O(batch_size)），避免执行主循环每 100 项全表扫描数万行。"""
    clean_keys = sorted({str(k).strip() for k in (work_keys or []) if str(k).strip()})
    if not clean_keys:
        return {}
    by_work: dict[str, dict] = {}
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {}
        for i in range(0, len(clean_keys), 400):
            chunk = clean_keys[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"SELECT * FROM core_library_ledger WHERE work_key IN ({ph})",
                chunk,
            ).fetchall()
            for r in rows:
                d = dict(r)
                wk = str(d.get("work_key") or "")
                if wk:
                    by_work[wk] = d
    return by_work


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
    existing_norm_paths = {
        normalize_lower_ext(str(r.get("cloud_path") or ""))
        for r in ledger_by_work.values()
        if r.get("cloud_path")
    }
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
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
                "keep_reason_code": "not_better_than_library",
                "manual_eligible": False,
                "reason": "与资源库现有文件完全重复（SHA1 与大小一致），留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        # 1b. 蓝光原盘（.iso 或 BDMV/STREAM/*.m2ts 流文件）直接按原盘规则排除，不再逐文件报「影视身份未确认」
        lower_ext = PurePosixPath(name).suffix.lower()
        upper_parts = {part.upper() for part in PurePosixPath(cloud_path).parts}
        is_bdmv_m2ts = lower_ext == ".m2ts" and (
            "BDMV" in upper_parts
            or "STREAM" in upper_parts
            or bool(re.fullmatch(r"\d{4,6}", PurePosixPath(name).stem))
        )
        if lower_ext == ".iso" or is_bdmv_m2ts:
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
                "keep_reason_code": "unrecognized_or_excluded",
                "manual_eligible": False,
                "reason": "蓝光原盘已排除（.iso / BDMV .m2ts / !BLU 规则排除），留在原大包",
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

        # 2. MP 原生识别（含严格置信度分级：疑似识别绝不自动入库）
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
                "keep_reason_code": "unrecognized_or_excluded",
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
        if str(rec.get("confidence") or "confirmed") == "suspected":
            unrecognized += 1
            counts["KEEP_IN_PACKAGE"] += 1
            sus_title = str(rec.get("title") or name)
            sus_year = f"({rec['year']})" if rec.get("year") else ""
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
                "tmdb_id": rec["tmdb_id"],
                "title": sus_title,
                "year": rec.get("year"),
                "confidence": "suspected",
                "resolution": extract_resolution(cloud_path),
                "resolution_label": resolution_label(extract_resolution(cloud_path)),
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "keep_reason_code": "unrecognized_or_excluded",
                "manual_eligible": True,
                "reason": f"疑似识别：《{sus_title}》{sus_year} [TMDB {rec['tmdb_id']}]（仅片名吻合缺年份双确认，不自动入库，请人工确认）",
                "priority": None,
                "existing": ledger_by_work.get(work_key),
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue
        recognized += 1

        # 3. MP 原生优先级规则组求值（第一层非标文件名容错 + 第二层 115 列表 vdi 画质兜底 + 华语原声中文字幕兼容）
        parent_name = PurePosixPath(cloud_path).parent.name
        new_res = resolve_file_resolution(cloud_path, raw.get("vdi"))
        lib_root = _pick_library_root(rec["media_type"], config.u115_library_roots)
        existing_cloud_paths = [str(r.get("cloud_path") or "") for r in ledger_by_work.values() if r.get("cloud_path")]
        target_info = adapter.recommend_target(
            cloud_path, rec, library_root=lib_root, existing_paths=existing_cloud_paths, vdi=raw.get("vdi"),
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
            resolved_res=new_res,
        )
        if not prio:
            counts["KEEP_IN_PACKAGE"] += 1
            has_dv_tag = bool(_DOLBY_VISION_RE.search(cloud_path))
            has_hdr_tag = bool(_HDR_TAG_RE.search(cloud_path))
            is_dv_excluded = (
                ("dolby" in rule_exclusions and has_dv_tag)
                or ("dolby_pure" in rule_exclusions and has_dv_tag and not has_hdr_tag)
            )
            is_blu_excluded = "blu" in rule_exclusions and bool(_BLURAY_DISC_RE.search(cloud_path))
            if is_dv_excluded:
                keep_code = "unrecognized_or_excluded"
                if "dolby" in rule_exclusions:
                    keep_reason_text = f"触发规则组「{config.priority_rule_group}」排除项（!DOLBY：杜比视界已排除），留在原大包"
                else:
                    keep_reason_text = f"触发规则组「{config.priority_rule_group}」排除项（!DOLBY | HDR：纯杜比视界无 HDR 已排除），留在原大包"
                manual_ok = False
            elif is_blu_excluded:
                keep_code = "unrecognized_or_excluded"
                keep_reason_text = "蓝光原盘已排除（.iso / !BLU 规则排除），留在原大包"
                manual_ok = False
            else:
                compat_note = (
                    "（已为华语原声自动补充中文字幕匹配，仍未命中可能因分辨率/编码未达标或触发排除规则）"
                    if chinese_compat
                    else "（可能因缺少中文字幕标签、分辨率/编码未达标或触发排除规则）"
                )
                keep_code = "missing_unmatched" if existing is None else "not_better_than_library"
                keep_reason_text = (
                    f"未命中优先级规则组「{config.priority_rule_group}」{compat_note}，留在原大包（可手动勾选强行迁移）"
                    if existing is None
                    else f"库内已有该作品（现库：{existing.get('priority_label') or '未命中'}），且本文件未命中优先级规则组「{config.priority_rule_group}」{compat_note}，留在原大包（可手动勾选强行洗版）"
                )
                manual_ok = True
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
                "manual_eligible": manual_ok,
                "reason": keep_reason_text,
                "priority": None,
                "existing": existing,
                "target": None,
                "manual_target": target_info,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        norm_target = normalize_lower_ext(str((target_info or {}).get("target_path") or ""))
        if existing is None and norm_target and norm_target in existing_norm_paths:
            counts["KEEP_IN_PACKAGE"] += 1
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
                "keep_reason_code": "not_better_than_library",
                "manual_eligible": False,
                "reason": f"目标路径已在 115 资源库账本中存在（{norm_target}），视为已入库无需重复迁移",
                "priority": prio,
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
            "keep_reason_code": "not_better_than_library" if decision == "KEEP_IN_PACKAGE" else "",
            "manual_eligible": decision == "KEEP_IN_PACKAGE",
            "reason": reason,
            "priority": prio,
            "existing": existing,
            "upgrade_compare": upgrade_compare,
            "target": target_info if decision in ("ADD", "UPGRADE") else None,
            "manual_target": target_info if decision == "KEEP_IN_PACKAGE" else None,
            "staging_path": staging_path,
            "probe_verified": False,
            "probe_verify_status": "pending" if decision in ("ADD", "UPGRADE") else "",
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
            member["keep_reason_code"] = "duplicate_in_package"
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
        "missing_unmatched": 0,
        "duplicate_in_package": 0,
        "unrecognized_or_excluded": 0,
        "not_better_than_library": 0,
    }
    for row in results:
        dec = row.get("decision")
        if dec in counts:
            counts[dec] += 1
        if dec == "KEEP_IN_PACKAGE":
            code = normalize_keep_reason_code(row)
            row["keep_reason_code"] = code
            if code in keep_sub:
                keep_sub[code] += 1

    return {
        "schema": "core-screening:v1",
        "rule_group": config.priority_rule_group,
        "real_115_writes": 0,
        "summary": compute_screening_summary(results),
        "items": results,
    }


def _screening_work_identity(row: dict) -> str | None:
    """与资源库清单账本保持同一口径的识别作品去重键 (media_type:tmdb_id)；未识别返回 None（不计入部数）。"""
    tmdb = str(row.get("tmdb_id") or "").strip()
    mtype = str(row.get("media_type") or "").strip().lower()
    if tmdb:
        return f"{mtype or 'movie'}:{tmdb}"
    wk = str(row.get("work_key") or "").strip()
    if not wk:
        return None
    parts = wk.split(":")
    if len(parts) >= 2 and parts[0] and parts[1]:
        return f"{parts[0]}:{parts[1]}"
    return wk


def compute_screening_summary(items: list[dict]) -> dict:
    """单趟 O(N) 计算大包筛选各视图的文件（集）数与按识别作品去重的部数，避免前端对 6 万+ 项反复全量遍历。"""
    total = len(items)
    add_cnt = 0
    upgrade_cnt = 0
    executed_cnt = 0
    keep_cnt = 0
    pending_verify = 0
    unrecognized_files = 0
    keep_sub = {
        "missing_unmatched": 0,
        "duplicate_in_package": 0,
        "unrecognized_or_excluded": 0,
        "not_better_than_library": 0,
    }
    works_total: set[str] = set()
    works_add: set[str] = set()
    works_upgrade: set[str] = set()
    works_executed: set[str] = set()
    works_keep: set[str] = set()

    for row in items:
        wid = _screening_work_identity(row)
        if wid is not None:
            works_total.add(wid)
        else:
            unrecognized_files += 1

        if row.get("executed"):
            executed_cnt += 1
            if wid is not None:
                works_executed.add(wid)
            continue

        dec = row.get("decision")
        if dec == "ADD":
            add_cnt += 1
            if wid is not None:
                works_add.add(wid)
            if row.get("probe_verified") is not True:
                pending_verify += 1
        elif dec == "UPGRADE":
            upgrade_cnt += 1
            if wid is not None:
                works_upgrade.add(wid)
            if row.get("probe_verified") is not True:
                pending_verify += 1
        else:
            keep_cnt += 1
            if wid is not None:
                works_keep.add(wid)
            code = normalize_keep_reason_code(row)
            if code in keep_sub:
                keep_sub[code] += 1

    return {
        "total": total,
        "add": add_cnt,
        "upgrade": upgrade_cnt,
        "executed": executed_cnt,
        "keep_in_package": keep_cnt,
        "keep_missing_no_rule": keep_sub["missing_unmatched"],
        "keep_intra_dup": keep_sub["duplicate_in_package"],
        "keep_unrecognized_or_iso": keep_sub["unrecognized_or_excluded"],
        "keep_not_better": keep_sub["not_better_than_library"],
        "pending_verify": pending_verify,
        "total_works": len(works_total),
        "pending_works": len(works_add | works_upgrade),
        "add_works": len(works_add),
        "upgrade_works": len(works_upgrade),
        "executed_works": len(works_executed),
        "keep_works": len(works_keep),
        "unrecognized_files": unrecognized_files,
    }
