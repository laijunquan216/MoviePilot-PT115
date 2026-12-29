"""MoviePilot V3 原生能力薄适配层（识别 / 优先级规则组 / 分类重命名 / 二次刮削）。

严格遵循最大复用原则：
- 宿主运行时直接调用 MP 原生 MediaChain / FilterModule / TransferChain / RuleHelper / classify_media；
- 离线测试通过构造参数注入轻量替身，确保零网络、零外部依赖即可完整验证核心逻辑。
"""
from __future__ import annotations

import inspect
import logging
import os
from pathlib import Path, PurePosixPath
import re
from threading import Lock
from time import monotonic, sleep
from typing import Callable
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

_logger = logging.getLogger(__name__)


def _log_info(msg: str, *args) -> None:
    _logger.info(msg, *args)
    try:
        from app.log import logger as mp_logger
        mp_logger.info(msg % args if args else msg)
    except Exception:
        pass


def _log_warn(msg: str, *args) -> None:
    _logger.warning(msg, *args)
    try:
        from app.log import logger as mp_logger
        mp_logger.warning(msg % args if args else msg)
    except Exception:
        pass


_TV_SEASON_DIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,3}|specials?|sps?|第\s*[0-9一二三四五六七八九十百]+\s*季)$",
    re.IGNORECASE,
)
_TV_EPISODE_FILE_RE = re.compile(r"(?<![a-z0-9])S\d{1,2}E\d{1,3}(?![a-z0-9])", re.IGNORECASE)
_SHOW_POSTER_NAMES = frozenset({"poster.jpg", "poster.jpeg", "poster.png", "poster.webp", "folder.jpg", "folder.png"})
_SHOW_BACKDROP_NAMES = frozenset({"backdrop.jpg", "backdrop.jpeg", "backdrop.png", "backdrop.webp", "fanart.jpg", "fanart.png"})
_SHOW_LOGO_NAMES = frozenset({"clearlogo.png", "clearlogo.jpg", "clearlogo.webp", "logo.png", "logo.jpg", "logo.webp"})
_SEASON_POSTER_RE = re.compile(r"^season(?:\d{1,3}|-specials)-poster\.(?:jpe?g|png|webp)$", re.IGNORECASE)

# 按 work 维度复用识别阶段已拿到的 MediaInfo 与剧集/季元数据去重状态（避免重复请求 TMDB 详情与重复刮目录）
_SCRAPE_CACHE_LOCK = Lock()
_TV_MEDIAINFO_CACHE: dict[str, tuple[float, object]] = {}
_SHOW_METADATA_DONE: dict[tuple[str, str], float] = {}
_SEASON_METADATA_DONE: dict[tuple[str, str], float] = {}
_TV_MEDIAINFO_CACHE_MAX = 500
_TV_MEDIAINFO_TTL_SECONDS = 3600.0
_SHOW_METADATA_DONE_MAX = 2000
_SHOW_METADATA_DONE_TTL_SECONDS = 3600.0
_OVERVIEW_FALLBACK_CACHE: dict[tuple[str, str, str, str], tuple[float, dict]] = {}
_OVERVIEW_FALLBACK_CACHE_MAX = 1000
_OVERVIEW_FALLBACK_TTL_SECONDS = 3600.0
_DOUBAN_RATE_LOCK = Lock()
_DOUBAN_LAST_CALL_MONO = 0.0
_DOUBAN_COOLDOWN_UNTIL_MONO = 0.0
_DOUBAN_MIN_INTERVAL_SECONDS = 1.2
_DOUBAN_ERROR_COOLDOWN_SECONDS = 60.0


def clear_tv_scrape_caches() -> None:
    """清空剧集轻量刮削与简介回退进程内缓存（供测试或重载调用）。"""
    global _DOUBAN_LAST_CALL_MONO, _DOUBAN_COOLDOWN_UNTIL_MONO
    with _SCRAPE_CACHE_LOCK:
        _TV_MEDIAINFO_CACHE.clear()
        _SHOW_METADATA_DONE.clear()
        _SEASON_METADATA_DONE.clear()
        _OVERVIEW_FALLBACK_CACHE.clear()
    with _DOUBAN_RATE_LOCK:
        _DOUBAN_LAST_CALL_MONO = 0.0
        _DOUBAN_COOLDOWN_UNTIL_MONO = 0.0


def _cache_tv_mediainfo(tmdb_id: str, mediainfo: object) -> None:
    tid = str(tmdb_id or "").strip()
    if not tid or mediainfo is None:
        return
    with _SCRAPE_CACHE_LOCK:
        if len(_TV_MEDIAINFO_CACHE) >= _TV_MEDIAINFO_CACHE_MAX:
            _TV_MEDIAINFO_CACHE.clear()
        _TV_MEDIAINFO_CACHE[tid] = (monotonic(), mediainfo)


def _get_cached_tv_mediainfo(tmdb_id: str) -> object | None:
    tid = str(tmdb_id or "").strip()
    if not tid:
        return None
    now = monotonic()
    with _SCRAPE_CACHE_LOCK:
        entry = _TV_MEDIAINFO_CACHE.get(tid)
        if entry is None:
            return None
        if now - entry[0] > _TV_MEDIAINFO_TTL_SECONDS:
            _TV_MEDIAINFO_CACHE.pop(tid, None)
            return None
        return entry[1]

_LEADING_RATING_RE = re.compile(
    r"^\s*(?:豆瓣\s*)?(?:[\(\（\[\【]\s*\d+(?:\.\d+)?\s*(?:分)?\s*[\)\）\]\】]|\d+\.\d+\s*分)\s*"
)
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]|【[^】]*】")
_PAREN_NOISE_RE = re.compile(r"[\(\（](?!\s*(?:19|20)\d{2}\s*[\)\）])[^)\）]{1,40}[\)\）]")
_SITE_AD_TAIL_RE = re.compile(
    r"(?:[-_\s\.]*(?:www\.[A-Za-z0-9\-]+\.[A-Za-z]{2,}|[A-Za-z0-9\-]+\.(?:com|cn|net|tv|cc|org|me|xyz)|"
    r"电影天堂|阳光电影|高清电影天堂|飘花电影|迅雷电影|人人影视|字幕组|国粤双语|国英双语|国语中字|粤语中字|中英双字|中文字幕|"
    r"高清修复|蓝光修复|未删减版|完整版|加长版|导演剪辑版|国语版|粤语版|原盘压制|高码率|珍藏版|"
    r"(?:BD|HD|WEB|DVD|UHD|4K)?(?:2160p|1080p|720p|480p)|HDR10\+?|DV|DoVi|HEVC|H\.?265|H\.?264|x265|x264|AAC|DDP\d\.\d|Atmos|REMUX))\b",
    re.IGNORECASE,
)
_SIZE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?\s*(?:GB|MB|TB|GiB|MiB)(?![A-Za-z0-9])", re.IGNORECASE)
_EN_TITLE_YEAR_RE = re.compile(r"([A-Za-z][A-Za-z0-9'&\-\.\s]{1,80}?)[.\s_\-\(\（]+((?:19|20)\d{2})(?![0-9])")
_ANY_TITLE_YEAR_RE = re.compile(r"([^\[\]【】\(\)（）]{1,80}?)[.\s_\-\(\（]+((?:19|20)\d{2})(?![0-9])")
_PREFIX_YEAR_ZH_RE = re.compile(r"^\s*((?:19|20)\d{2})[\s._\-]*([\u4e00-\u9fff][^\s]{0,40})")
_SUFFIX_YEAR_ZH_RE = re.compile(r"([\u4e00-\u9fff][^\d]{0,40}?)[\s._\-]*((?:19|20)\d{2})(?![0-9])")

_RECOGNIZE_CACHE: dict[str, dict | None] = {}
_RECOGNIZE_CACHE_MAX = 5000


def _norm_compare_title(text: str) -> str:
    return re.sub(r"[\s·•・:：\-—_.,，。!！?？'\"《》<>()（）\[\]【】/\\]+", "", str(text or "")).lower()


def _clean_media_noise(text: str) -> str:
    cleaned = str(text or "").strip()
    while True:
        updated = _LEADING_RATING_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _BRACKET_TAG_RE.sub(" ", cleaned)
    cleaned = _PAREN_NOISE_RE.sub(" ", cleaned)
    cleaned = _SIZE_TOKEN_RE.sub(" ", cleaned)
    cleaned = _SITE_AD_TAIL_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[._]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.")
    return cleaned


def extract_clean_title_year(cloud_path: str) -> tuple[str, int | None]:
    """从中文/中英混合非标文件名提取清洗后的片名与年份（支持前缀/后缀年份粘连、括号演员名与广告尾巴清理）。"""
    p = PurePosixPath(str(cloud_path or ""))
    raw_stem = p.stem
    cleaned = _clean_media_noise(raw_stem)
    if not cleaned:
        return "", None

    # 1. 前缀年份粘连：如「1976少林木人巷」「1994 肖申克的救赎」
    m_pre = _PREFIX_YEAR_ZH_RE.match(cleaned)
    if m_pre:
        yr = int(m_pre.group(1))
        title = _clean_media_noise(m_pre.group(2))
        if len(title) >= 2:
            return title, yr

    # 2. 后缀年份粘连：如「唐山大兄1971」「精武门 1972」
    m_suf = _SUFFIX_YEAR_ZH_RE.search(cleaned)
    if m_suf:
        title = _clean_media_noise(m_suf.group(1))
        yr = int(m_suf.group(2))
        if len(title) >= 2:
            return title, yr

    # 3. 通用片名 + 年份
    m_any = _ANY_TITLE_YEAR_RE.search(cleaned)
    if m_any:
        title = _clean_media_noise(m_any.group(1))
        yr = int(m_any.group(2))
        if len(title) >= 2:
            return title, yr

    # 4. 无年份纯中文/混合片名
    pure = re.sub(r"[\(\（]\s*(?:19|20)\d{2}\s*[\)\）]", "", cleaned).strip(" -_.")
    return pure, None


def evaluate_recognition_confidence(
    expected_title: str,
    expected_year: int | None,
    recognized: dict | None,
) -> str:
    """严格置信度分级（宁可不认、不可认错）：
    - 'confirmed': 片名吻合且年份双吻合（±1 年内）；
    - 'suspected': 仅片名吻合但源文件名缺年份（或目标缺年份）无法双确认，绝不自动入库；
    - 'rejected': 片名不吻合或年份明确冲突（差 > 1 年），直接拒绝。
    """
    if not recognized or not recognized.get("tmdb_id"):
        return "rejected"
    exp_norm = _norm_compare_title(expected_title)
    if len(exp_norm) < 2:
        return "rejected"

    cand_titles = [str(recognized.get("title") or "")]
    mi = recognized.get("mediainfo")
    if mi is not None:
        for attr in ("title", "original_title", "en_title", "hk_title", "tw_title"):
            v = getattr(mi, attr, None)
            if v:
                cand_titles.append(str(v))
        names = getattr(mi, "names", None)
        if isinstance(names, (list, tuple, set)):
            cand_titles.extend(str(n) for n in names if n)

    # 严格精确相等（含别名表内精确相等），严禁子串包含匹配，防止「唐山大兄」误认成「唐山大兄续集」、「少林寺」误认成「少林寺传奇」
    title_matched = False
    for ct in cand_titles:
        cn = _norm_compare_title(ct)
        if cn and cn == exp_norm:
            title_matched = True
            break

    if not title_matched:
        return "rejected"

    rec_year = recognized.get("year")
    rec_year_int = int(rec_year) if str(rec_year or "").isdigit() else None
    if expected_year is not None and rec_year_int is not None:
        if abs(int(expected_year) - rec_year_int) <= 1:
            return "confirmed"
        return "rejected"
    return "suspected"


def build_fallback_recognize_candidates(cloud_path: str) -> list[str]:
    """当 MP 原生首次识别失败时，清洗评分前缀/方括号/括号演员名/广告尾巴并拆分粘连年份作为二次兜底候选。"""
    p = PurePosixPath(str(cloud_path or ""))
    stem = p.stem
    suffix = p.suffix
    parent_name = p.parent.name if p.parent and p.parent.name not in ("", "/") else ""
    candidates: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in candidates:
            candidates.append(v)

    clean_title, clean_year = extract_clean_title_year(cloud_path)
    if clean_title:
        if clean_year:
            _add(f"{clean_title} ({clean_year}){suffix}" if suffix else f"{clean_title} ({clean_year})")
        elif clean_title != stem:
            _add(f"{clean_title}{suffix}" if suffix else clean_title)

    cleaned_stem = _clean_media_noise(stem)
    if cleaned_stem and cleaned_stem != stem:
        _add(f"{cleaned_stem}{suffix}" if suffix else cleaned_stem)

    for source in (cleaned_stem, _BRACKET_TAG_RE.sub(" ", stem)):
        en_match = _EN_TITLE_YEAR_RE.search(source)
        if en_match:
            en_title = re.sub(r"[._]+", " ", en_match.group(1)).strip(" -_.")
            en_year = en_match.group(2)
            if len(en_title) >= 2:
                _add(f"{en_title} ({en_year}){suffix}" if suffix else f"{en_title} ({en_year})")
        any_match = _ANY_TITLE_YEAR_RE.search(source)
        if any_match:
            title = re.sub(r"[._]+", " ", any_match.group(1)).strip(" -_.")
            year = any_match.group(2)
            if len(title) >= 2:
                _add(f"{title} ({year}){suffix}" if suffix else f"{title} ({year})")

    if parent_name:
        cleaned_parent = _clean_media_noise(parent_name)
        if cleaned_parent and cleaned_parent != cleaned_stem:
            en_p = _EN_TITLE_YEAR_RE.search(cleaned_parent)
            if en_p:
                en_title = re.sub(r"[._]+", " ", en_p.group(1)).strip(" -_.")
                if len(en_title) >= 2:
                    _add(f"{en_title} ({en_p.group(2)}){suffix}" if suffix else f"{en_title} ({en_p.group(2)})")
            any_p = _ANY_TITLE_YEAR_RE.search(cleaned_parent)
            if any_p:
                title = re.sub(r"[._]+", " ", any_p.group(1)).strip(" -_.")
                if len(title) >= 2:
                    _add(f"{title} ({any_p.group(2)}){suffix}" if suffix else f"{title} ({any_p.group(2)})")

    return candidates


def list_mp_rule_groups() -> list[dict]:
    """动态读取当前 MoviePilot 宿主中已配置的全部优先级规则组。"""
    try:
        from app.application.rules import RuleHelper

        groups = RuleHelper().get_rule_groups() or []
        result = []
        for group in groups:
            data = group.model_dump() if hasattr(group, "model_dump") else dict(vars(group))
            name = str(data.get("name") or "").strip()
            if name:
                result.append({
                    "name": name,
                    "media_type": str(data.get("media_type") or ""),
                    "category": str(data.get("category") or ""),
                    "rule_string": str(data.get("rule_string") or ""),
                })
        return result
    except Exception:
        return []


def _normalize_poster_url(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("http://") or text.startswith("https://"):
        return text
    if text.startswith("/"):
        return f"https://image.tmdb.org/t/p/w500{text}"
    return text


def _expand_episode_numbers(episodes_txt: str) -> list[int]:
    """解析 MP TransferHistory.episodes 字段（支持 E01、E01-E03、E01,E02 等格式）。"""
    text = str(episodes_txt or "").strip()
    if not text:
        return []
    nums: list[int] = []
    for part in re.split(r"[,，\s]+", text):
        part = part.strip()
        if not part:
            continue
        rng = re.fullmatch(r"E?(\d+)\s*[-~]\s*E?(\d+)", part, re.IGNORECASE)
        if rng:
            start, end = int(rng.group(1)), int(rng.group(2))
            if 0 <= start <= end and (end - start) <= 200:
                nums.extend(range(start, end + 1))
            continue
        single = re.search(r"E?(\d+)", part, re.IGNORECASE)
        if single:
            nums.append(int(single.group(1)))
    return nums


def load_mp_transfer_history_index(*, max_records: int = 10000, oper=None) -> dict[str, dict]:
    """读取 MP 原生 TransferHistory 整理历史，按作品身份 (tmdbid,type,season,episode) 与目标路径建立原名/分类/海报索引。"""
    by_dest: dict[str, dict] = {}
    by_work: dict[str, dict] = {}
    by_series: dict[str, dict] = {}
    rows: list[object] = []
    try:
        if oper is None:
            from app.db.oper.transferhistory import TransferHistoryOper
            oper = TransferHistoryOper()

        if hasattr(oper, "query"):
            from app.schemas.query import QueryPageRequest, TransferHistoryFilter

            page = 1
            page_size = 200
            while len(rows) < max_records:
                batch, total = oper.query(
                    TransferHistoryFilter(status=True),
                    QueryPageRequest(page=page, count=page_size),
                )
                if not batch:
                    break
                rows.extend(batch)
                if len(batch) < page_size or len(rows) >= int(total or 0):
                    break
                page += 1
        elif hasattr(oper, "list_by_title"):
            page = 1
            page_size = 500
            while len(rows) < max_records:
                batch = oper.list_by_title("", page=page, count=page_size) or []
                if not batch:
                    break
                rows.extend(batch)
                if len(batch) < page_size:
                    break
                page += 1
    except Exception:
        rows = []

    for row in rows:
        if getattr(row, "status", True) is False:
            continue
        src = str(getattr(row, "src", "") or "").strip()
        dest = str(getattr(row, "dest", "") or "").strip()
        src_name = PurePosixPath(src).name if src else ""
        category = str(getattr(row, "category", "") or "").strip("/")
        image = _normalize_poster_url(getattr(row, "image", ""))
        raw_type = str(getattr(row, "type", "") or "").strip()
        mtype = "tv" if ("剧" in raw_type or raw_type.lower() == "tv") else ("movie" if raw_type else "")
        mid = str(getattr(row, "media_id", None) or getattr(row, "tmdbid", None) or "").strip()
        seasons_txt = str(getattr(row, "seasons", "") or "").strip()
        episodes_txt = str(getattr(row, "episodes", "") or "").strip()

        meta = {"original_name": src_name, "category": category, "poster_url": image}
        if dest:
            clean_dest = str(PurePosixPath(dest))
            by_dest.setdefault(clean_dest, meta)
            dest_name = PurePosixPath(clean_dest).name
            if dest_name:
                by_dest.setdefault(dest_name, meta)
        if mtype and mid:
            series_key = f"{mtype}:{mid}"
            existing_series = by_series.get(series_key)
            if existing_series is None:
                by_series[series_key] = {"category": category, "poster_url": image}
            else:
                if not existing_series["category"] and category:
                    existing_series["category"] = category
                if not existing_series["poster_url"] and image:
                    existing_series["poster_url"] = image
            if mtype == "movie":
                by_work.setdefault(series_key, meta)
            else:
                s_match = re.search(r"S?(\d+)", seasons_txt, re.IGNORECASE)
                ep_nums = _expand_episode_numbers(episodes_txt)
                if s_match and ep_nums:
                    s_num = int(s_match.group(1))
                    for e_num in ep_nums:
                        wk = f"tv:{mid}:S{s_num:02d}E{e_num:02d}"
                        by_work.setdefault(wk, meta)
    return {"by_dest": by_dest, "by_work": by_work, "by_series": by_series}


def _pack_recognition(meta, mediainfo) -> dict:
    raw_type = getattr(getattr(mediainfo, "type", None), "value", None) or str(getattr(mediainfo, "type", ""))
    media_type = "tv" if "剧" in raw_type or raw_type.lower() == "tv" else "movie"
    orig_lang = str(
        getattr(mediainfo, "original_language", None)
        or (getattr(mediainfo, "tmdb_info", None) or {}).get("original_language", "")
        or ""
    ).strip().lower()
    poster_url = _normalize_poster_url(
        getattr(mediainfo, "poster_path", None)
        or (getattr(mediainfo, "tmdb_info", None) or {}).get("poster_path", "")
    )
    if media_type == "tv" and getattr(mediainfo, "tmdb_id", None):
        _cache_tv_mediainfo(str(mediainfo.tmdb_id), mediainfo)
    return {
        "media_type": media_type,
        "tmdb_id": str(mediainfo.tmdb_id),
        "title": str(getattr(mediainfo, "title", "") or getattr(meta, "name", "")),
        "year": int(mediainfo.year) if str(getattr(mediainfo, "year", "")).isdigit() else None,
        "season": getattr(meta, "begin_season", None) if media_type == "tv" else None,
        "episode": getattr(meta, "begin_episode", None) if media_type == "tv" else None,
        "category": str(getattr(mediainfo, "category", "") or ""),
        "original_language": orig_lang,
        "poster_url": poster_url,
        "meta": meta,
        "mediainfo": mediainfo,
    }


def _douban_bridge_recognize(
    clean_title: str,
    clean_year: int | None,
    *,
    douban_searcher: Callable[[str], list] | None = None,
    imdb_resolver: Callable[[str, str], dict | None] | None = None,
) -> dict | None:
    """豆瓣兜底搜索 + IMDb 桥接 TMDB（宁可不认、不可认错：映射不到 TMDB ID 不自动入库，并做置信度分级）。"""
    if not clean_title or len(_norm_compare_title(clean_title)) < 2:
        return None
    try:
        if douban_searcher is not None:
            hits = douban_searcher(clean_title) or []
        else:
            from app.chain.media import MediaChain
            from app.sdk.media import MetaInfo

            meta = MetaInfo(title=f"{clean_title} {clean_year}" if clean_year else clean_title)
            _, hits = MediaChain().search(title=clean_title) if hasattr(MediaChain(), "search") else (None, [])
            if not hits:
                from app.chain.douban import DoubanChain
                dc = DoubanChain()
                if hasattr(dc, "search_medias"):
                    hits = dc.search_medias(meta=meta) or []
    except Exception:
        hits = []

    for hit in hits[:5]:
        if isinstance(hit, dict):
            h_title = str(hit.get("title") or "").strip()
            h_year = hit.get("year")
            h_tmdb = str(hit.get("tmdb_id") or "").strip()
            h_imdb = str(hit.get("imdb_id") or "").strip()
            h_type = str(hit.get("media_type") or hit.get("type") or "movie")
            h_poster = _normalize_poster_url(hit.get("poster_path") or hit.get("poster_url") or "")
        else:
            h_title = str(getattr(hit, "title", "") or "").strip()
            h_year = getattr(hit, "year", None)
            h_tmdb = str(getattr(hit, "tmdb_id", "") or "").strip()
            h_imdb = str(getattr(hit, "imdb_id", "") or "").strip()
            raw_t = getattr(getattr(hit, "type", None), "value", None) or str(getattr(hit, "type", "movie"))
            h_type = "tv" if "剧" in raw_t or raw_t.lower() == "tv" else "movie"
            h_poster = _normalize_poster_url(getattr(hit, "poster_path", "") or "")

        resolved_rec: dict | None = None
        if h_tmdb.isdigit():
            resolved_rec = {
                "media_type": "tv" if "tv" in h_type.lower() or "剧" in h_type else "movie",
                "tmdb_id": h_tmdb,
                "title": h_title,
                "year": int(h_year) if str(h_year or "").isdigit() else None,
                "season": None,
                "episode": None,
                "category": "",
                "original_language": "zh",
                "poster_url": h_poster,
                "recognition_source": "douban_bridge",
            }
        elif h_imdb:
            if imdb_resolver is not None:
                resolved_rec = imdb_resolver(h_imdb, h_type)
            else:
                try:
                    from app.chain.media import MediaChain
                    from app.sdk.media import MetaInfo

                    bridged = MediaChain().recognize_media(meta=MetaInfo(title=h_title), imdbid=h_imdb)
                    if bridged and getattr(bridged, "tmdb_id", None):
                        resolved_rec = _pack_recognition(MetaInfo(title=h_title), bridged)
                        resolved_rec["recognition_source"] = "douban_imdb_bridge"
                except Exception:
                    resolved_rec = None

        if not resolved_rec or not resolved_rec.get("tmdb_id"):
            continue
        conf = evaluate_recognition_confidence(clean_title, clean_year, resolved_rec)
        if conf in ("confirmed", "suspected"):
            return {**resolved_rec, "confidence": conf}
    return None


def _default_recognize(cloud_path: str) -> dict | None:
    cache_key = str(cloud_path or "").strip()
    if cache_key in _RECOGNIZE_CACHE:
        cached = _RECOGNIZE_CACHE[cache_key]
        return dict(cached) if isinstance(cached, dict) else None

    def _cache_return(val: dict | None) -> dict | None:
        if len(_RECOGNIZE_CACHE) >= _RECOGNIZE_CACHE_MAX:
            _RECOGNIZE_CACHE.clear()
        _RECOGNIZE_CACHE[cache_key] = dict(val) if isinstance(val, dict) else None
        return val

    try:
        from app.chain.media import MediaChain
        from app.sdk.media import MetaInfo, MetaInfoPath

        chain = MediaChain()
        meta = MetaInfoPath(Path(cloud_path))
        mediainfo = chain.recognize_media(meta=meta)
        if mediainfo and getattr(mediainfo, "tmdb_id", None):
            packed = _pack_recognition(meta, mediainfo)
            packed["confidence"] = "confirmed"
            return _cache_return(packed)

        # 二次兜底识别：清洗粘连年份/评分前缀/括号演员名/广告尾巴后二次调用 MediaChain.recognize_media，
        # 并执行严格置信度分级（片名+年份双吻合才 confirmed，仅片名吻合标 suspected 待人工确认，冲突直接拒绝）。
        clean_title, clean_year = extract_clean_title_year(cloud_path)
        for cand in build_fallback_recognize_candidates(cloud_path):
            fb_meta = MetaInfo(title=cand)
            if getattr(fb_meta, "begin_season", None) is None and getattr(meta, "begin_season", None) is not None:
                fb_meta.begin_season = meta.begin_season
            if getattr(fb_meta, "begin_episode", None) is None and getattr(meta, "begin_episode", None) is not None:
                fb_meta.begin_episode = meta.begin_episode
            fb_info = chain.recognize_media(meta=fb_meta)
            if fb_info and getattr(fb_info, "tmdb_id", None):
                packed = _pack_recognition(fb_meta, fb_info)
                conf = evaluate_recognition_confidence(clean_title or cand, clean_year, packed) if clean_title else "confirmed"
                if conf == "rejected":
                    continue
                packed["confidence"] = conf
                packed["recognition_source"] = "cleaned_fallback"
                return _cache_return(packed)

        # 三次兜底：豆瓣搜索 + IMDb 桥接 TMDB（同样遵守严格置信度分级，映射不到 TMDB 不入库）
        if clean_title:
            bridged = _douban_bridge_recognize(clean_title, clean_year)
            if bridged is not None:
                return _cache_return(bridged)
        return _cache_return(None)
    except Exception:
        return None


def _default_evaluate_priority(
    file_name: str,
    *,
    rule_group: str,
    size: int = 0,
    mediainfo=None,
    description: str = "",
) -> dict | None:
    if not rule_group:
        return None
    try:
        from app.chain.base import ChainBase
        from app.sdk.media import TorrentInfo

        desc = f"{description} {file_name}".strip() if description else file_name
        torrent = TorrentInfo(title=file_name, description=desc, size=int(size or 0))
        matched = ChainBase().filter_torrents(
            rule_groups=[rule_group],
            torrent_list=[torrent],
            mediainfo=mediainfo,
        )
        if not matched:
            return None
        pri_order = int(getattr(matched[0], "pri_order", 0) or 0)
        if pri_order <= 0:
            return None
        rank = max(1, 100 - pri_order + 1)
        return {
            "rule_group": rule_group,
            "pri_order": pri_order,
            "rank": rank,
            "label": f"P{rank}",
            "desc": f"{rule_group} · P{rank}",
        }
    except Exception:
        return None


def _detect_mp_library_dirs() -> list[dict]:
    """读取 MoviePilot「存储&目录」中已配置的媒体库目录规则。"""
    result: list[dict] = []
    try:
        from app.application.directory import DirectoryHelper

        for conf in DirectoryHelper().get_dirs() or []:
            lib_path = str(getattr(conf, "library_path", "") or "").strip()
            if not lib_path:
                continue
            result.append({
                "library_path": lib_path,
                "media_type": str(getattr(conf, "media_type", "") or "").strip(),
                "media_category": str(getattr(conf, "media_category", "") or "").strip(),
                "library_type_folder": bool(getattr(conf, "library_type_folder", False)),
                "library_category_folder": bool(getattr(conf, "library_category_folder", False)),
            })
    except Exception:
        pass
    return result


def _matches_media_type(conf_type: str, media_type: str) -> bool:
    ct = str(conf_type or "").strip().lower()
    if not ct or ct in ("all", "全部"):
        return False
    if media_type == "movie":
        return ct in ("movie", "电影")
    return ct in ("tv", "电视剧", "剧集")


_STANDALONE_TOP_FOLDERS = ("电影", "电视剧", "动漫", "综艺", "纪录片", "儿童", "短剧", "演唱会")


def _compute_common_mp_root(dirs: list[dict]) -> PurePosixPath | None:
    """计算 MP DirectoryHelper 多条 library_path 的公共根目录（如 /media/link）。"""
    paths: list[PurePosixPath] = []
    for conf in dirs:
        raw = str(conf.get("library_path") or "").strip()
        if raw.startswith("/"):
            paths.append(PurePosixPath(raw))
    if len(paths) < 2:
        return None
    split_parts = [p.parts for p in paths]
    min_len = min(len(parts) for parts in split_parts)
    common: list[str] = []
    for i in range(min_len):
        seg = split_parts[0][i]
        if all(parts[i] == seg for parts in split_parts):
            common.append(seg)
        else:
            break
    if len(common) >= 2:
        return PurePosixPath(*common)
    return None


def _extract_mp_dir_rel_parts(
    lib_path: str,
    root_path: PurePosixPath,
    common_mp_root: PurePosixPath | None,
) -> list[str]:
    lp = PurePosixPath(lib_path)
    if lp.is_relative_to(root_path):
        return [p for p in lp.relative_to(root_path).parts if p and p != "/"]
    if common_mp_root is not None and lp.is_relative_to(common_mp_root):
        rel = [p for p in lp.relative_to(common_mp_root).parts if p and p != "/"]
        if rel:
            return rel
    if lp.parent.name in _STANDALONE_TOP_FOLDERS and lp.name:
        return [lp.parent.name, lp.name]
    if lp.name in _STANDALONE_TOP_FOLDERS:
        return [lp.name]
    return []


def resolve_media_subpath(
    media_type: str,
    category: str,
    library_root: str,
    *,
    mp_dirs: list[dict] | None = None,
    existing_paths: list[str] | tuple[str, ...] | None = None,
) -> str:
    """对齐 MP「存储&目录」配置与 115 现库真实目录结构，精确匹配类别目标目录且绝不重复叠加或误前置 /电视剧/。"""
    root_path = PurePosixPath(library_root or "/")
    root_tail = root_path.name if root_path.name not in ("", "/") else ""
    clean_cat = str(category or "").strip("/")
    cat_parts = [p for p in PurePosixPath(clean_cat).parts if p and p != "/"] if clean_cat else []
    default_top = "电影" if media_type == "movie" else "电视剧"
    top_folders = _STANDALONE_TOP_FOLDERS

    dirs = mp_dirs if mp_dirs is not None else _detect_mp_library_dirs()
    common_mp_root = _compute_common_mp_root(dirs)

    best_prefix: list[str] = []
    exact_mp_matched = False

    # 1. 最高优先级：按 (media_type, media_category) 精确匹配 MP DirectoryHelper「存储&目录」配置
    #    例如 纪录片->/media/link/纪录片、综艺->/media/link/综艺、儿童->/media/link/儿童、动漫->/media/link/动漫/国漫
    if clean_cat and dirs:
        best_exact_score = -1
        for conf in dirs:
            lib_path = str(conf.get("library_path") or "").strip()
            if not lib_path:
                continue
            conf_cat = str(conf.get("media_category") or "").strip("/")
            if not conf_cat:
                continue
            cat_match = (conf_cat == clean_cat) or (conf_cat in cat_parts) or (cat_parts and cat_parts[-1] == conf_cat)
            if not cat_match:
                continue
            conf_type = str(conf.get("media_type") or "").strip()
            if _matches_media_type(conf_type, media_type):
                score = 4
            elif not conf_type or conf_type.lower() in ("all", "全部"):
                score = 3
            else:
                continue
            rel_parts = _extract_mp_dir_rel_parts(lib_path, root_path, common_mp_root)
            if rel_parts and score > best_exact_score:
                best_exact_score = score
                best_prefix = rel_parts
                exact_mp_matched = True

    # 2. 其次对齐 115 资源库根目录下已存在的精确分类目录结构（如 /影视资源/电影/华语电影 或 /影视资源/纪录片）
    if not best_prefix and existing_paths and root_tail not in top_folders and cat_parts:
        root_str = str(root_path).rstrip("/")
        root_prefix = "/" if not root_str else f"{root_str}/"
        target_leaf = cat_parts[-1]
        cat_first = cat_parts[0]
        seen_prefixes: set[tuple[str, str]] = set()
        matched_top_self = ""
        for raw_p in existing_paths:
            p_str = str(raw_p or "")
            if not p_str.startswith(root_prefix):
                continue
            rel_str = p_str[len(root_prefix):].lstrip("/")
            if not rel_str:
                continue
            # 仅提取前两级目录（O(1) 字符串切分，避免对数万条路径逐条构造 PurePosixPath）
            seg_parts = rel_str.split("/", 2)
            p0 = seg_parts[0]
            if not p0:
                continue
            p1 = seg_parts[1] if len(seg_parts) >= 2 else ""
            pair = (p0, p1)
            if pair in seen_prefixes:
                continue
            seen_prefixes.add(pair)
            # 2a. 精确匹配二级分类父目录（例如 /影视资源/电影/华语电影/... -> 一级目录 = 电影）
            if p1 and p1 == target_leaf and p0 in top_folders:
                best_prefix = [p0]
                break
            # 2b. 若一级目录与当前分类本身同名（例如 /影视资源/纪录片/... 且 category=纪录片 -> 一级目录 = 纪录片）
            if not matched_top_self and cat_first in top_folders and p0 == cat_first:
                matched_top_self = p0
        if not best_prefix and matched_top_self:
            best_prefix = [matched_top_self]

    # 3. 若分类本身是独立一级分类（如 纪录片 / 综艺 / 儿童 / 动漫），严禁强行前置 /电视剧/
    if not best_prefix and cat_parts and cat_parts[0] in top_folders:
        best_prefix = [cat_parts[0]]

    # 4. 其次匹配 MP DirectoryHelper 中仅按 media_type 配置的通用目录（未指定具体 media_category）
    if not best_prefix and dirs:
        best_score = -1
        for conf in dirs:
            lib_path = str(conf.get("library_path") or "").strip()
            if not lib_path:
                continue
            conf_cat = str(conf.get("media_category") or "").strip("/")
            if conf_cat:
                continue
            conf_type = str(conf.get("media_type") or "").strip()
            score = -1
            if _matches_media_type(conf_type, media_type):
                score = 2
            elif (not conf_type or conf_type.lower() in ("all", "全部")) and conf.get("library_type_folder"):
                score = 1
            if score < 0:
                continue
            rel_parts = _extract_mp_dir_rel_parts(lib_path, root_path, common_mp_root)
            if not rel_parts and conf.get("library_type_folder"):
                rel_parts = [default_top]
            if rel_parts and score > best_score:
                best_score = score
                best_prefix = rel_parts

    # 5. 仍无显式一级目录时，对齐 115 现库默认一级目录或默认 电影/、电视剧/
    if not best_prefix:
        if root_tail in top_folders:
            best_prefix = []
        else:
            best_prefix = [default_top]

    # 6. 合并一级目录与二级分类目录，严格去重（若精确 MP 目录已包含分类名则绝不重复拼接）
    combined: list[str] = []
    for seg in best_prefix:
        if seg and seg != root_tail and seg not in combined:
            combined.append(seg)
    if not (exact_mp_matched and cat_parts and cat_parts[-1] in combined):
        for seg in cat_parts:
            if seg and seg != root_tail and seg not in combined:
                combined.append(seg)
    return "/".join(combined)


_PIX_PATTERNS = (
    ("4320p", re.compile(r"(?<![0-9])(?:4320p|8k|(?:bd|hd|uhd|web)?4320)(?![a-z0-9])", re.IGNORECASE)),
    ("2160p", re.compile(r"(?<![0-9])(?:2160p|4k|uhd|(?:bd|hd|uhd|web)?2160)(?![a-z0-9])", re.IGNORECASE)),
    ("1080p", re.compile(r"(?<![0-9])(?:1080p|1080i|fhd|(?:bd|hd|web|bluray)?1080)(?![a-z0-9])", re.IGNORECASE)),
    ("720p", re.compile(r"(?<![0-9])(?:720p|(?:bd|hd|web)?720)(?![a-z0-9])", re.IGNORECASE)),
    ("576p", re.compile(r"(?<![0-9])(?:576p|576i|(?:bd|hd)?576)(?![a-z0-9])", re.IGNORECASE)),
    ("480p", re.compile(r"(?<![0-9])(?:480p|480i|(?:bd|hd)?480)(?![a-z0-9])", re.IGNORECASE)),
)
_VDI_PIX_MAP = {
    1: "480p", 2: "720p", 3: "1080p", 4: "2160p", 5: "2160p",
    480: "480p", 576: "576p", 720: "720p", 1080: "1080p", 2160: "2160p", 4320: "4320p",
}


def normalize_resource_pix(value: object) -> str:
    """将各种分辨率写法规范化为 MP 模板标准值（4K/UHD/2160 -> 2160p，BD1080 -> 1080p）。"""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return _VDI_PIX_MAP.get(int(value), "")
    text = str(value).strip()
    if not text:
        return ""
    if text.isdigit():
        return _VDI_PIX_MAP.get(int(text), "")
    for label, pattern in _PIX_PATTERNS:
        if pattern.search(text):
            return label
    return ""


def normalize_video_encode(value: object) -> str:
    """将各种视频编码写法规范化为 MP 模板标准值（HEVC/x265 -> H265，AVC/x264 -> H264）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    low = text.lower()
    if re.search(r"(?<![a-z0-9])(?:hevc|[hx]\.?265)(?![a-z0-9])", low):
        return "H265"
    if re.search(r"(?<![a-z0-9])(?:avc|[hx]\.?264)(?![a-z0-9])", low):
        return "H264"
    if re.search(r"(?<![a-z0-9])av1(?![a-z0-9])", low):
        return "AV1"
    if re.search(r"(?<![a-z0-9])vc-?1(?![a-z0-9])", low):
        return "VC1"
    if re.search(r"(?<![a-z0-9])mpeg-?2(?![a-z0-9])", low):
        return "MPEG2"
    return ""


def enrich_meta_media_fields(
    meta: object,
    cloud_path: str,
    *,
    probe_info: dict | None = None,
    vdi: object = None,
) -> tuple[str, str]:
    """将 ffprobe 探测及容错解析得到的真实分辨率与编码规范化后回填至 MP MetaInfo（resource_pix / video_encode）。"""
    probe = probe_info if isinstance(probe_info, dict) else {}
    existing_pix = getattr(meta, "resource_pix", None) if meta is not None else None
    existing_enc = getattr(meta, "video_encode", None) if meta is not None else None

    pix = (
        normalize_resource_pix(probe.get("resolution"))
        or normalize_resource_pix(probe.get("resolution_label"))
        or normalize_resource_pix(existing_pix)
        or normalize_resource_pix(cloud_path)
        or normalize_resource_pix(vdi)
    )
    encode = (
        normalize_video_encode(probe.get("codec"))
        or normalize_video_encode(probe.get("codec_tag"))
        or normalize_video_encode(existing_enc)
        or normalize_video_encode(cloud_path)
    )
    if meta is not None:
        if pix:
            try:
                setattr(meta, "resource_pix", pix)
            except Exception:
                pass
        if encode:
            try:
                setattr(meta, "video_encode", encode)
            except Exception:
                pass
    return pix, encode


def _hydrate_mp_meta_and_mediainfo(cloud_path: str, recognition: dict) -> tuple[object | None, object | None]:
    """当 recognition 来自 JSON 缓存（如探测后重算或手动强制迁移）缺少 meta/mediainfo 时，按 MP V3 实际签名自动补全。"""
    meta = recognition.get("meta")
    mediainfo = recognition.get("mediainfo")
    if meta is not None and mediainfo is not None:
        return meta, mediainfo
    try:
        from app.chain.media import MediaChain
        from app.schemas.types import MediaSource, MediaType
        from app.sdk.media import MetaInfoPath

        if meta is None:
            meta = MetaInfoPath(Path(cloud_path))
            if recognition.get("media_type") == "tv":
                if getattr(meta, "begin_season", None) is None and recognition.get("season") is not None:
                    meta.begin_season = int(recognition["season"])
                if getattr(meta, "begin_episode", None) is None and recognition.get("episode") is not None:
                    meta.begin_episode = int(recognition["episode"])
        if mediainfo is None:
            chain = MediaChain()
            tmdb_raw = str(recognition.get("tmdb_id") or "").strip()
            mtype = MediaType.TV if recognition.get("media_type") == "tv" else MediaType.MOVIE
            if tmdb_raw:
                try:
                    mediainfo = chain.recognize_media(
                        meta=meta,
                        mtype=mtype,
                        media_source=MediaSource.TMDB,
                        media_id=tmdb_raw,
                    )
                except TypeError:
                    # 兼容极少数自定义或旧版替身签名
                    mediainfo = None
                except Exception:
                    mediainfo = None
            if mediainfo is None:
                try:
                    mediainfo = chain.recognize_media(meta=meta)
                except Exception:
                    mediainfo = None
    except Exception:
        pass
    return meta, mediainfo


def normalize_lower_ext(path_str: str) -> str:
    """将目标路径或文件名的扩展名统一规范为小写（如 .MKV -> .mkv、.MP4 -> .mp4）。"""
    text = str(path_str or "")
    if not text:
        return text
    p = PurePosixPath(text)
    if p.suffix and p.suffix != p.suffix.lower():
        return str(p.with_suffix(p.suffix.lower()))
    return text


def _default_recommend_target(
    cloud_path: str,
    recognition: dict,
    *,
    library_root: str,
    existing_paths: list[str] | tuple[str, ...] | None = None,
    probe_info: dict | None = None,
    vdi: object = None,
) -> dict:
    ext = PurePosixPath(cloud_path).suffix.lower()
    title = str(recognition.get("title") or PurePosixPath(cloud_path).stem)
    year = recognition.get("year")
    media_type = recognition.get("media_type") or "movie"
    category = str(recognition.get("category") or "").strip("/")
    rel_name = ""

    meta, mediainfo = _hydrate_mp_meta_and_mediainfo(cloud_path, recognition)
    # 在识别与补全之后、调用 recommend_name 之前回填真实分辨率与编码，确保绝不被内部重新解析覆盖
    pix, encode = enrich_meta_media_fields(meta, cloud_path, probe_info=probe_info, vdi=vdi)

    if meta is not None and mediainfo is not None:
        try:
            from app.chain.transfer import TransferChain
            from app.sdk.classification import classify_media

            classified = classify_media(mediainfo)
            if getattr(classified, "category", None):
                category = str(classified.category).strip("/")
            # 二次确保最终传入 recommend_name 的 meta 带有规范化的 resource_pix 与 video_encode
            if pix:
                setattr(meta, "resource_pix", pix)
            if encode:
                setattr(meta, "video_encode", encode)
            recommended = TransferChain().recommend_name(meta=meta, mediainfo=classified)
            if recommended:
                rel_name = normalize_lower_ext(str(recommended).lstrip("/"))
        except Exception:
            rel_name = ""

    if not rel_name:
        base = f"{title} ({year})" if year else title
        tech_tag = ".".join(part for part in (pix, encode) if part)
        if media_type == "tv" and recognition.get("season") is not None and recognition.get("episode") is not None:
            s = int(recognition["season"])
            e = int(recognition["episode"])
            ep_stem = f"{title} - S{s:02d}E{e:02d}"
            rel_name = f"{base}/Season {s}/{ep_stem} - {tech_tag}{ext}" if tech_tag else f"{base}/Season {s}/{ep_stem}{ext}"
        else:
            rel_name = f"{base}/{base} - {tech_tag}{ext}" if tech_tag else f"{base}/{base}{ext}"
    else:
        rel_name = normalize_lower_ext(rel_name)

    subpath = resolve_media_subpath(
        media_type,
        category,
        library_root,
        existing_paths=existing_paths,
    )
    root = library_root.rstrip("/")
    target_path = f"{root}/{subpath}/{rel_name}" if subpath else f"{root}/{rel_name}"
    return {
        "category": subpath or category,
        "relative_path": f"{subpath}/{rel_name}" if subpath else rel_name,
        "target_path": target_path,
        "filename": PurePosixPath(rel_name).name,
        "resource_pix": pix,
        "video_encode": encode,
    }


def resolve_tv_scrape_dirs(local_strm_path: str | Path) -> tuple[Path, Path | None]:
    """从电视剧分集 .strm 路径定位 (剧集根目录, 季目录或 None)。"""
    path = Path(local_strm_path)
    parent = path.parent
    if _TV_SEASON_DIR_RE.fullmatch(parent.name) and parent.parent != parent and parent.parent.name:
        return parent.parent, parent
    return parent, None


def inspect_tv_show_metadata(show_dir: str | Path) -> dict[str, bool]:
    """检查剧集根目录已有元数据文件（不触发任何网络或写操作）。"""
    d = Path(show_dir)
    assets = {"poster": False, "backdrop": False, "logo": False, "tvshow_nfo": False, "season_poster": False}
    if not d.is_dir():
        return assets
    try:
        for entry in d.iterdir():
            if not entry.is_file():
                continue
            try:
                if entry.stat().st_size <= 0:
                    continue
            except OSError:
                continue
            low = entry.name.lower()
            if low in _SHOW_POSTER_NAMES:
                assets["poster"] = True
            elif low in _SHOW_BACKDROP_NAMES:
                assets["backdrop"] = True
            elif low in _SHOW_LOGO_NAMES:
                assets["logo"] = True
            elif low == "tvshow.nfo":
                assets["tvshow_nfo"] = True
            elif _SEASON_POSTER_RE.fullmatch(low):
                assets["season_poster"] = True
    except OSError:
        pass
    return assets


def _has_season_metadata(show_dir: Path, season_dir: Path, season_num: int | None = None) -> bool:
    """检查季目录 season.nfo 与对应 seasonXX-poster 是否已存在（避免重复刮季目录）。"""
    if not season_dir.is_dir():
        return False
    has_season_nfo = (season_dir / "season.nfo").is_file()
    if not has_season_nfo:
        return False
    if season_num is None:
        m = re.search(r"(\d+)", season_dir.name)
        if m:
            try:
                season_num = int(m.group(1))
            except ValueError:
                season_num = None
        elif season_dir.name.lower() in ("specials", "special", "sps", "sp"):
            season_num = 0
    if season_num is None:
        return inspect_tv_show_metadata(show_dir)["season_poster"]
    prefix = "season-specials-poster." if season_num == 0 else f"season{season_num:02d}-poster."
    for d in (show_dir, season_dir):
        if not d.is_dir():
            continue
        try:
            for entry in d.iterdir():
                if entry.is_file() and entry.name.lower().startswith(prefix):
                    return True
        except OSError:
            pass
    return False


def _scraper_supports_non_recursive_dir(scraper) -> bool:
    """严防退化为 recursive=True 全目录遍历（85s/部）：仅当 scrape_metadata 明确支持 recursive 参数时才允许对目录调用。"""
    fn = getattr(scraper, "scrape_metadata", None)
    if not callable(fn):
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if name == "recursive" or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _is_done_cached(cache: dict[tuple[str, str], float], key: tuple[str, str]) -> bool:
    now = monotonic()
    with _SCRAPE_CACHE_LOCK:
        ts = cache.get(key)
        if ts is None:
            return False
        if now - ts > _SHOW_METADATA_DONE_TTL_SECONDS:
            cache.pop(key, None)
            return False
        return True


def _mark_done_cached(cache: dict[tuple[str, str], float], key: tuple[str, str], max_size: int) -> None:
    with _SCRAPE_CACHE_LOCK:
        if len(cache) >= max_size:
            cache.clear()
        cache[key] = monotonic()


def _extract_year_int(val: object) -> int | None:
    s = str(val or "").strip()
    m = re.search(r"(19|20)\d{2}", s)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def _extract_person_names(items: object) -> list[str]:
    names: list[str] = []
    if not isinstance(items, (list, tuple)):
        return names
    for it in items:
        if isinstance(it, str):
            n = it.strip()
        elif isinstance(it, dict):
            n = str(it.get("name") or it.get("title") or "").strip()
        else:
            n = str(getattr(it, "name", "") or "").strip()
        if n and n not in names:
            names.append(n)
    return names


def _extract_actor_entries(items: object) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(items, (list, tuple)):
        return out
    seen: set[str] = set()
    for it in items:
        if isinstance(it, str):
            name, role = it.strip(), ""
        elif isinstance(it, dict):
            name = str(it.get("name") or "").strip()
            role = str(it.get("character") or it.get("role") or "").strip()
        else:
            name = str(getattr(it, "name", "") or "").strip()
            role = str(getattr(it, "character", "") or getattr(it, "role", "") or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append({"name": name, "role": role})
        if len(out) >= 20:
            break
    return out


def _read_nfo_context(nfo_path: Path) -> dict:
    """只读解析 NFO 现有简介与身份字段；解析失败时保守认为已有简介避免覆盖损坏文件。"""
    if not nfo_path.is_file():
        return {"exists": False, "has_plot": False, "title": "", "original_title": "", "year": None, "tmdb_id": "", "directors": []}
    try:
        tree = ET.parse(nfo_path)
        root = tree.getroot()
    except Exception:
        return {"exists": True, "has_plot": True, "title": "", "original_title": "", "year": None, "tmdb_id": "", "directors": []}

    plot_txt = (root.findtext("plot") or "").strip()
    outline_txt = (root.findtext("outline") or "").strip()
    title = (root.findtext("title") or "").strip()
    orig_title = (root.findtext("originaltitle") or "").strip()
    year = _extract_year_int(root.findtext("year") or root.findtext("premiered") or root.findtext("aired"))
    tmdb_id = (root.findtext("tmdbid") or "").strip()
    if not tmdb_id:
        for uid in root.findall("uniqueid"):
            if str(uid.attrib.get("type") or "").strip().lower() == "tmdb" and (uid.text or "").strip():
                tmdb_id = (uid.text or "").strip()
                break
    directors = [
        (d.text or "").strip()
        for d in root.findall("director")
        if (d.text or "").strip()
    ]
    return {
        "exists": True,
        "has_plot": bool(plot_txt or outline_txt),
        "title": title,
        "original_title": orig_title,
        "year": year,
        "tmdb_id": tmdb_id,
        "directors": directors,
    }


def _patch_nfo_empty_fields(nfo_path: Path, fallback: dict) -> list[str]:
    """仅补齐 NFO 中的空缺字段（plot/outline，及空缺时的 rating/director/actor），绝不覆盖已有内容。"""
    if not nfo_path.is_file():
        return []
    overview = str(fallback.get("overview") or "").strip()
    if not overview:
        return []
    try:
        tree = ET.parse(nfo_path)
        root = tree.getroot()
    except Exception:
        return []

    filled: list[str] = []

    plot_el = root.find("plot")
    if plot_el is None:
        plot_el = ET.SubElement(root, "plot")
        plot_el.text = overview
        filled.append("plot")
    elif not (plot_el.text or "").strip():
        plot_el.text = overview
        filled.append("plot")

    outline_el = root.find("outline")
    if outline_el is None:
        outline_el = ET.SubElement(root, "outline")
        outline_el.text = overview
        filled.append("outline")
    elif not (outline_el.text or "").strip():
        outline_el.text = overview
        filled.append("outline")

    # 评分仅在空缺或为 0 时补齐
    fb_rating = fallback.get("rating")
    try:
        fb_rating_val = float(fb_rating) if fb_rating is not None and str(fb_rating).strip() != "" else 0.0
    except (TypeError, ValueError):
        fb_rating_val = 0.0
    if fb_rating_val > 0:
        rating_el = root.find("rating")
        existing_rating_val = 0.0
        if rating_el is not None and (rating_el.text or "").strip():
            try:
                existing_rating_val = float((rating_el.text or "").strip())
            except ValueError:
                existing_rating_val = 1.0  # 非零非数字文本不覆盖
        if rating_el is None:
            rating_el = ET.SubElement(root, "rating")
            rating_el.text = f"{fb_rating_val:.1f}"
            filled.append("rating")
        elif existing_rating_val <= 0:
            rating_el.text = f"{fb_rating_val:.1f}"
            filled.append("rating")

    # 导演仅在 NFO 完全无非空 director 时补齐
    fb_directors = _extract_person_names(fallback.get("directors"))
    existing_directors = [d for d in root.findall("director") if (d.text or "").strip()]
    if fb_directors and not existing_directors:
        for d_name in fb_directors[:5]:
            d_el = ET.SubElement(root, "director")
            d_el.text = d_name
        filled.append("director")

    # 演员仅在 NFO 完全无非空 actor/name 时补齐
    fb_actors = _extract_actor_entries(fallback.get("actors"))
    existing_actors = [a for a in root.findall("actor") if (a.findtext("name") or "").strip()]
    if fb_actors and not existing_actors:
        for act in fb_actors[:15]:
            a_el = ET.SubElement(root, "actor")
            n_el = ET.SubElement(a_el, "name")
            n_el.text = act["name"]
            t_el = ET.SubElement(a_el, "type")
            t_el.text = "Actor"
            if act.get("role"):
                r_el = ET.SubElement(a_el, "role")
                r_el.text = act["role"]
        filled.append("actor")

    if not filled:
        return []

    tmp_path = nfo_path.parent / f".{nfo_path.name}.{os.getpid()}.tmp"
    try:
        try:
            ET.indent(tree, space="  ")
        except AttributeError:
            pass
        tree.write(tmp_path, encoding="utf-8", xml_declaration=True)
        os.replace(tmp_path, nfo_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return []
    return filled


def _director_lists_overlap(target_directors: list[str], cand_directors: list[str]) -> bool:
    t_norms = [_norm_compare_title(x) for x in target_directors if _norm_compare_title(x)]
    c_norms = [_norm_compare_title(x) for x in cand_directors if _norm_compare_title(x)]
    for tn in t_norms:
        for cn in c_norms:
            if tn == cn:
                return True
            if min(len(tn), len(cn)) >= 2 and (tn in cn or cn in tn):
                return True
    return False


def _verify_fallback_candidate(
    cand: dict,
    *,
    target_media_type: str,
    target_titles: list[str],
    target_year: int | None,
    target_directors: list[str],
) -> bool:
    """严格校验豆瓣/其他数据源候选作品：类型、规范片名、年份、导演必须吻合，对不上宁可留空绝不认错。"""
    cand_type = str(cand.get("media_type") or "").strip().lower()
    if cand_type in ("movie", "tv") and target_media_type in ("movie", "tv") and cand_type != target_media_type:
        return False

    t_norms = {_norm_compare_title(t) for t in target_titles if _norm_compare_title(t)}
    cand_titles_raw: list[str] = []
    for k in ("title", "original_title", "en_title"):
        v = str(cand.get(k) or "").strip()
        if v:
            cand_titles_raw.append(v)
    for alias in (cand.get("aka") or cand.get("names") or ()):
        if isinstance(alias, str) and alias.strip():
            cand_titles_raw.append(alias.strip())
    c_norms = {_norm_compare_title(t) for t in cand_titles_raw if _norm_compare_title(t)}
    if not t_norms or not c_norms or not (t_norms & c_norms):
        return False

    if target_year is not None:
        cand_year = _extract_year_int(cand.get("year"))
        if cand_year is None or abs(cand_year - target_year) > 1:
            return False

    cand_directors = _extract_person_names(cand.get("directors"))
    if target_directors and cand_directors:
        if not _director_lists_overlap(target_directors, cand_directors):
            return False

    return True


def _normalize_media_candidate(item: object, detail: dict | None = None) -> dict:
    """将 MP MediaInfo 或 dict 候选归一化为统一结构供校验与补空字段使用。"""
    d = detail if isinstance(detail, dict) else {}
    if isinstance(item, dict):
        raw_type = str(item.get("media_type") or item.get("type") or d.get("type") or "").strip().lower()
        mtype = "tv" if ("tv" in raw_type or "剧" in raw_type or raw_type == "tv") else ("movie" if ("movie" in raw_type or "电影" in raw_type) else "")
        rating_raw = d.get("rating", item.get("rating", item.get("vote_average")))
        if isinstance(rating_raw, dict):
            rating_raw = rating_raw.get("value")
        return {
            "media_type": mtype,
            "id": str(item.get("douban_id") or item.get("id") or d.get("id") or "").strip(),
            "title": str(d.get("title") or item.get("title") or "").strip(),
            "original_title": str(d.get("original_title") or item.get("original_title") or "").strip(),
            "aka": list(d.get("aka") or item.get("aka") or []),
            "year": d.get("year") or item.get("year"),
            "overview": str(d.get("intro") or d.get("overview") or item.get("overview") or item.get("intro") or "").strip(),
            "rating": rating_raw,
            "directors": _extract_person_names(d.get("directors") or item.get("directors")),
            "actors": _extract_actor_entries(d.get("actors") or item.get("actors")),
        }

    raw_type_obj = getattr(item, "type", None)
    raw_type = str(getattr(raw_type_obj, "value", raw_type_obj) or d.get("type") or "").strip().lower()
    mtype = "tv" if ("tv" in raw_type or "剧" in raw_type) else ("movie" if ("movie" in raw_type or "电影" in raw_type) else "")
    rating_raw = d.get("rating") if d.get("rating") is not None else getattr(item, "vote_average", None)
    if isinstance(rating_raw, dict):
        rating_raw = rating_raw.get("value")
    return {
        "media_type": mtype,
        "id": str(getattr(item, "douban_id", None) or getattr(item, "media_id", None) or d.get("id") or "").strip(),
        "title": str(d.get("title") or getattr(item, "title", "") or "").strip(),
        "original_title": str(d.get("original_title") or getattr(item, "original_title", "") or "").strip(),
        "aka": list(d.get("aka") or getattr(item, "names", None) or []),
        "year": d.get("year") or getattr(item, "year", None),
        "overview": str(d.get("intro") or d.get("overview") or getattr(item, "overview", "") or "").strip(),
        "rating": rating_raw,
        "directors": _extract_person_names(d.get("directors") or getattr(item, "directors", None)),
        "actors": _extract_actor_entries(d.get("actors") or getattr(item, "actors", None)),
    }


def _default_douban_overview_candidates(media_type: str, title: str, year: int | None) -> list[dict]:
    """通过 MP 原生 MediaChain(media_source=MediaSource.Douban) 查询豆瓣候选（带限流与失败冷却防风暴）。"""
    global _DOUBAN_LAST_CALL_MONO, _DOUBAN_COOLDOWN_UNTIL_MONO
    if not title:
        return []
    try:
        from app.chain.media import MediaChain
        from app.schemas.types import MediaSource, MediaType
        from app.sdk.media import MetaInfo
    except ImportError:
        return []

    now = monotonic()
    with _DOUBAN_RATE_LOCK:
        if now < _DOUBAN_COOLDOWN_UNTIL_MONO:
            return []
        wait_s = _DOUBAN_MIN_INTERVAL_SECONDS - (now - _DOUBAN_LAST_CALL_MONO)
        if wait_s > 0:
            sleep(wait_s)
        _DOUBAN_LAST_CALL_MONO = monotonic()

    try:
        chain = MediaChain()
        mp_mtype = MediaType.TV if media_type == "tv" else MediaType.MOVIE
        meta = MetaInfo(title=f"{title} {year}" if year else title)
        hits = chain.search_medias(meta=meta, media_source=MediaSource.Douban) or []
        results: list[dict] = []
        for hit in hits[:5]:
            norm = _normalize_media_candidate(hit)
            # 若搜索摘要缺完整简介或导演信息，且有 douban_id，仅对前几个强候选补查一次 douban_info
            if (not norm["overview"] or not norm["directors"]) and norm["id"]:
                try:
                    detail = chain.douban_info(doubanid=norm["id"], mtype=mp_mtype)
                    if isinstance(detail, dict):
                        norm = _normalize_media_candidate(hit, detail=detail)
                except Exception:
                    pass
            results.append(norm)
        return results
    except Exception as exc:
        with _DOUBAN_RATE_LOCK:
            _DOUBAN_COOLDOWN_UNTIL_MONO = monotonic() + _DOUBAN_ERROR_COOLDOWN_SECONDS
        _log_warn("PT115 豆瓣简介回退请求异常（进入 %.0fs 冷却避免重试风暴）: title=%s err=%s", _DOUBAN_ERROR_COOLDOWN_SECONDS, title, exc)
        return []


def _default_bangumi_overview_candidates(media_type: str, title: str, year: int | None) -> list[dict]:
    """通过 MP 原生 MediaChain(media_source=MediaSource.Bangumi) 查询补充中文简介候选。"""
    if not title or media_type != "tv":
        return []
    try:
        from app.chain.media import MediaChain
        from app.schemas.types import MediaSource
        from app.sdk.media import MetaInfo

        chain = MediaChain()
        meta = MetaInfo(title=f"{title} {year}" if year else title)
        hits = chain.search_medias(meta=meta, media_source=MediaSource.Bangumi) or []
        return [_normalize_media_candidate(h) for h in hits[:3]]
    except Exception:
        return []


def _default_tmdb_en_overview(media_type: str, tmdb_id: str) -> dict | None:
    """通过 MP 原生 TmdbApi(language='en-US').get_info 读取 TMDB 英文简介（不强制翻译）。"""
    tid = str(tmdb_id or "").strip()
    if not tid.isdigit():
        return None
    try:
        from app.modules.themoviedb.tmdbapi import TmdbApi
        from app.schemas.types import MediaType

        api = TmdbApi(language="en-US")
        mp_mtype = MediaType.TV if media_type == "tv" else MediaType.MOVIE
        info = api.get_info(mtype=mp_mtype, tmdbid=int(tid))
        if not isinstance(info, dict):
            return None
        overview = str(info.get("overview") or "").strip()
        if not overview:
            return None
        credits = info.get("credits") if isinstance(info.get("credits"), dict) else {}
        directors = [
            c.get("name")
            for c in (credits.get("crew") or [])
            if isinstance(c, dict) and str(c.get("job") or "").lower() == "director" and c.get("name")
        ]
        actors = [
            {"name": c.get("name"), "role": c.get("character") or ""}
            for c in (credits.get("cast") or [])
            if isinstance(c, dict) and c.get("name")
        ]
        return {
            "overview": overview,
            "rating": info.get("vote_average"),
            "directors": directors,
            "actors": actors,
        }
    except Exception:
        return None


def _resolve_overview_fallback(
    *,
    media_type: str,
    tmdb_id: str,
    titles: list[str],
    year: int | None,
    directors: list[str],
    douban_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    other_source_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    tmdb_en_fetcher: Callable[[str, str], dict | None] | None = None,
) -> dict:
    """简介回退链：优先豆瓣（严格校验片名/年份/导演）→ MP 其他来源（如 Bangumi）→ TMDB 英文原文。"""
    primary_title = next((t.strip() for t in titles if str(t or "").strip()), "")
    cache_key = (
        media_type,
        str(tmdb_id or "").strip(),
        _norm_compare_title(primary_title),
        str(year or ""),
    )
    use_cache = douban_fetcher is None and other_source_fetcher is None and tmdb_en_fetcher is None
    if use_cache:
        now = monotonic()
        with _SCRAPE_CACHE_LOCK:
            cached = _OVERVIEW_FALLBACK_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) <= _OVERVIEW_FALLBACK_TTL_SECONDS:
                return dict(cached[1])

    def _finish(result: dict) -> dict:
        if use_cache:
            with _SCRAPE_CACHE_LOCK:
                if len(_OVERVIEW_FALLBACK_CACHE) >= _OVERVIEW_FALLBACK_CACHE_MAX:
                    _OVERVIEW_FALLBACK_CACHE.clear()
                _OVERVIEW_FALLBACK_CACHE[cache_key] = (monotonic(), dict(result))
        return result

    # 1. 豆瓣回退（严格校验片名/年份/导演，不匹配绝不选用）
    if primary_title:
        db_fn = douban_fetcher or _default_douban_overview_candidates
        try:
            db_candidates = db_fn(media_type, primary_title, year) or []
        except Exception:
            db_candidates = []
        for raw_cand in db_candidates:
            cand = _normalize_media_candidate(raw_cand) if not isinstance(raw_cand, dict) else _normalize_media_candidate(raw_cand)
            if not cand["overview"]:
                continue
            if _verify_fallback_candidate(
                cand,
                target_media_type=media_type,
                target_titles=titles,
                target_year=year,
                target_directors=directors,
            ):
                return _finish({
                    "source": "douban",
                    "overview": cand["overview"],
                    "rating": cand.get("rating"),
                    "directors": cand.get("directors") or [],
                    "actors": cand.get("actors") or [],
                })

    # 2. 其他 MP 已支持来源（如 Bangumi，同样严格校验）
    if primary_title:
        other_fn = other_source_fetcher or _default_bangumi_overview_candidates
        try:
            other_candidates = other_fn(media_type, primary_title, year) or []
        except Exception:
            other_candidates = []
        for raw_cand in other_candidates:
            cand = _normalize_media_candidate(raw_cand)
            if not cand["overview"]:
                continue
            if _verify_fallback_candidate(
                cand,
                target_media_type=media_type,
                target_titles=titles,
                target_year=year,
                target_directors=directors,
            ):
                return _finish({
                    "source": "bangumi",
                    "overview": cand["overview"],
                    "rating": cand.get("rating"),
                    "directors": cand.get("directors") or [],
                    "actors": cand.get("actors") or [],
                })

    # 3. TMDB 英文简介兜底（原文直接写入，不强制翻译）
    if str(tmdb_id or "").strip().isdigit():
        en_fn = tmdb_en_fetcher or _default_tmdb_en_overview
        try:
            en_info = en_fn(media_type, str(tmdb_id).strip())
        except Exception:
            en_info = None
        if isinstance(en_info, dict) and str(en_info.get("overview") or "").strip():
            return _finish({
                "source": "tmdb_en",
                "overview": str(en_info["overview"]).strip(),
                "rating": en_info.get("rating"),
                "directors": _extract_person_names(en_info.get("directors")),
                "actors": _extract_actor_entries(en_info.get("actors")),
            })

    return _finish({"source": "none", "overview": ""})


def _ensure_nfo_overview_with_fallback(
    nfo_path: Path,
    *,
    media_type: str,
    rec: dict,
    mediainfo: object | None,
    had_plot_before: bool,
    douban_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    other_source_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    tmdb_en_fetcher: Callable[[str, str], dict | None] | None = None,
) -> tuple[str, list[str]]:
    """检查 NFO 简介并在中文简介为空时执行回退链补空；绝不覆盖已有中文内容。"""
    if had_plot_before:
        return "existing_nfo", []
    nfo_ctx = _read_nfo_context(nfo_path)
    if not nfo_ctx["exists"]:
        return "none", []
    if nfo_ctx["has_plot"]:
        return "tmdb_zh", []

    # 仅在 NFO 存在且 <plot>/<outline> 均为空时触发回退链
    titles: list[str] = []
    for cand_t in (
        rec.get("title"),
        getattr(mediainfo, "title", None) if mediainfo is not None else None,
        nfo_ctx.get("title"),
        getattr(mediainfo, "original_title", None) if mediainfo is not None else None,
        nfo_ctx.get("original_title"),
        getattr(mediainfo, "en_title", None) if mediainfo is not None else None,
    ):
        s = str(cand_t or "").strip()
        if s and s not in titles:
            titles.append(s)

    target_year = (
        _extract_year_int(rec.get("year"))
        or _extract_year_int(getattr(mediainfo, "year", None) if mediainfo is not None else None)
        or nfo_ctx.get("year")
    )
    target_tid = (
        str(rec.get("tmdb_id") or "").strip()
        or str(getattr(mediainfo, "tmdb_id", "") or "").strip()
        or str(nfo_ctx.get("tmdb_id") or "").strip()
    )
    target_directors = (
        _extract_person_names(rec.get("directors"))
        or _extract_person_names(getattr(mediainfo, "directors", None) if mediainfo is not None else None)
        or list(nfo_ctx.get("directors") or [])
    )

    fb = _resolve_overview_fallback(
        media_type=media_type,
        tmdb_id=target_tid,
        titles=titles,
        year=target_year,
        directors=target_directors,
        douban_fetcher=douban_fetcher,
        other_source_fetcher=other_source_fetcher,
        tmdb_en_fetcher=tmdb_en_fetcher,
    )
    source = str(fb.get("source") or "none")
    if source == "none" or not str(fb.get("overview") or "").strip():
        _log_info("PT115 简介回退链未命中可用来源（保持留空）: path=%s source=none", nfo_path)
        return "none", []

    filled = _patch_nfo_empty_fields(nfo_path, fb)
    if filled:
        _log_info(
            "PT115 简介回退补齐完成: path=%s source=%s fields=%s",
            nfo_path,
            source,
            ",".join(filled),
        )
        return source, filled
    return "existing_nfo", []


def has_tv_show_poster(show_dir: str | Path) -> bool:
    return inspect_tv_show_metadata(show_dir)["poster"]


def _download_poster_bytes(url: str, *, timeout: float = 15.0) -> bytes:
    clean = str(url or "").strip()
    if not clean or not (clean.startswith("http://") or clean.startswith("https://")):
        return b""
    req = Request(clean, headers={"User-Agent": "MoviePilot-PT115/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        data = resp.read(16 * 1024 * 1024)
    return data if isinstance(data, (bytes, bytearray)) and len(data) >= 64 else b""


def _save_show_poster_fallback(
    show_dir: Path,
    poster_url: str,
    *,
    poster_downloader: Callable[[str], bytes] | None = None,
) -> tuple[bool, str]:
    """仅在剧集根目录缺失 poster 时按 poster_url 原子落盘 poster.jpg，绝不覆盖已有文件。"""
    if not show_dir.is_dir():
        return False, "剧集根目录不存在"
    if has_tv_show_poster(show_dir):
        return True, ""
    clean_url = str(poster_url or "").strip()
    if not clean_url:
        return False, "无可用 poster_url 兜底"
    target = show_dir / "poster.jpg"
    if target.exists():
        return True, ""
    downloader = poster_downloader or _download_poster_bytes
    try:
        raw = downloader(clean_url)
    except Exception as exc:
        return False, f"兜底下载海报失败: {exc}"
    if not raw or len(raw) < 64:
        return False, "兜底下载海报为空或无效"
    tmp_path = show_dir / f".poster.{os.getpid()}.tmp"
    try:
        tmp_path.write_bytes(bytes(raw))
        # 二次防并发覆盖：目标已存在则放弃替换
        if target.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
            return True, ""
        os.replace(tmp_path, target)
        return True, ""
    except Exception as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return False, f"兜底写入海报失败: {exc}"


def _make_local_fileitem(
    target_path: Path,
    *,
    is_dir: bool,
    storage_chain=None,
    file_item_cls=None,
):
    if storage_chain is not None:
        try:
            found = storage_chain.get_file_item(storage="local", path=target_path)
            if found is not None:
                return found
        except Exception:
            pass
    if file_item_cls is None:
        from app.schemas import FileItem as file_item_cls
    raw_path = str(target_path)
    if is_dir and not raw_path.endswith("/"):
        raw_path = f"{raw_path}/"
    return file_item_cls(
        storage="local",
        type="dir" if is_dir else "file",
        path=raw_path,
        name=target_path.name,
        basename=target_path.name if is_dir else target_path.stem,
        extension="" if is_dir else target_path.suffix.lstrip("."),
    )


def _call_scrape_metadata(scraper, **kwargs) -> tuple[bool, str]:
    """兼容 MP V3 ScrapingChain 与旧版 MediaChain 的 scrape_metadata 签名。"""
    try:
        res = scraper.scrape_metadata(**kwargs)
    except TypeError:
        slim = {k: v for k, v in kwargs.items() if k in ("fileitem", "meta", "mediainfo", "init_folder", "parent", "overwrite")}
        try:
            res = scraper.scrape_metadata(**slim)
        except TypeError:
            slim2 = {k: v for k, v in slim.items() if k in ("fileitem", "meta", "mediainfo", "overwrite")}
            res = scraper.scrape_metadata(**slim2)
    if isinstance(res, tuple) and res:
        ok = bool(res[0])
        msg = str(res[1] if len(res) > 1 else "")
        return ok, "" if ok else (msg or "scrape_returned_false")
    if res is False:
        return False, "scrape_returned_false"
    return True, ""


def _scrape_strm_with_scraper(
    local_strm_path: str,
    recognition: dict | None,
    *,
    scraper,
    media_chain=None,
    storage_chain=None,
    file_item_cls=None,
    meta_info_cls=None,
    poster_downloader: Callable[[str], bytes] | None = None,
    scrape_episode_file: bool = True,
    douban_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    other_source_fetcher: Callable[[str, str, int | None], list[dict]] | None = None,
    tmdb_en_fetcher: Callable[[str, str], dict | None] | None = None,
) -> dict:
    """统一轻量刮削入口：电影走原文件刮削，剧集按 work 去重仅做非递归（recursive=False）根目录/季元数据补齐，并执行简介回退链。"""
    rec = dict(recognition or {})
    path = Path(local_strm_path)
    mtype = str(rec.get("media_type") or "").strip().lower()
    mediainfo = rec.get("mediainfo")
    meta = rec.get("meta")
    if "scrape_episode_file" in rec and rec["scrape_episode_file"] is not None:
        scrape_episode_file = bool(rec["scrape_episode_file"])

    if not mtype:
        mi_type = getattr(mediainfo, "type", None)
        mi_type_val = str(getattr(mi_type, "value", mi_type) or "").strip().lower()
        if "tv" in mi_type_val or "电视剧" in mi_type_val or _TV_EPISODE_FILE_RE.search(path.name):
            mtype = "tv"
        else:
            mtype = "movie"

    # 电影：MP V3 _handle_movie_scraping(type="file", init_folder=True) 已原生生成电影 NFO 与 poster/backdrop
    if mtype != "tv":
        movie_nfo = path.with_suffix(".nfo")
        had_movie_plot_before = _read_nfo_context(movie_nfo)["has_plot"]
        item = _make_local_fileitem(path, is_dir=False, storage_chain=storage_chain, file_item_cls=file_item_cls)
        ok, err = _call_scrape_metadata(
            scraper,
            fileitem=item,
            meta=meta,
            mediainfo=mediainfo,
            init_folder=True,
            overwrite=False,
        )
        if not ok:
            return {"scraped": False, "engine": "mp_native", "path": str(path), "error": err or "scrape_returned_false"}
        ov_source, ov_fields = _ensure_nfo_overview_with_fallback(
            movie_nfo,
            media_type="movie",
            rec=rec,
            mediainfo=mediainfo,
            had_plot_before=had_movie_plot_before,
            douban_fetcher=douban_fetcher,
            other_source_fetcher=other_source_fetcher,
            tmdb_en_fetcher=tmdb_en_fetcher,
        )
        return {
            "scraped": True,
            "engine": "mp_native",
            "path": str(path),
            "overview_source": ov_source,
            "overview_filled_fields": ov_fields,
        }

    # 剧集：严格按 work 复用识别阶段已拿到的 MediaInfo（不重复请求 TMDB 详情），且目录刮削强制 recursive=False
    tid_str = str(rec.get("tmdb_id") or "").strip()
    if mediainfo is not None and tid_str:
        _cache_tv_mediainfo(tid_str, mediainfo)
    elif mediainfo is None and tid_str:
        mediainfo = _get_cached_tv_mediainfo(tid_str)
        if mediainfo is None and media_chain is not None and tid_str.isdigit():
            try:
                from app.schemas.types import MediaType as _MT
                mp_tv_type = _MT.TV
            except Exception:
                mp_tv_type = "tv"
            try:
                mediainfo = media_chain.recognize_media(mtype=mp_tv_type, tmdbid=int(tid_str))
            except Exception:
                mediainfo = None
            if mediainfo is not None:
                _cache_tv_mediainfo(tid_str, mediainfo)

    show_dir, season_dir = resolve_tv_scrape_dirs(path)
    show_dir_item = _make_local_fileitem(show_dir, is_dir=True, storage_chain=storage_chain, file_item_cls=file_item_cls)
    season_dir_item = (
        _make_local_fileitem(season_dir, is_dir=True, storage_chain=storage_chain, file_item_cls=file_item_cls)
        if season_dir is not None
        else None
    )
    ep_file_item = _make_local_fileitem(path, is_dir=False, storage_chain=storage_chain, file_item_cls=file_item_cls)

    errors: list[str] = []
    before_assets = inspect_tv_show_metadata(show_dir)
    tvshow_nfo = show_dir / "tvshow.nfo"
    had_tv_plot_before = _read_nfo_context(tvshow_nfo)["has_plot"]
    supports_non_recursive = _scraper_supports_non_recursive_dir(scraper)
    show_done_key = (str(show_dir), tid_str)
    season_done_key = (str(season_dir), tid_str) if season_dir is not None else ("", "")

    # 1. 剧集根目录轻量元数据（tvshow.nfo / poster.jpg / backdrop.jpg / clearlogo.png），按 work 去重只做一次，绝不 recursive=True
    show_ok = True
    show_already_done = (
        (before_assets["poster"] and _is_done_cached(_SHOW_METADATA_DONE, show_done_key))
        or (before_assets["poster"] and before_assets["tvshow_nfo"] and before_assets["backdrop"])
    )
    if not show_already_done:
        if supports_non_recursive:
            show_meta = None
            if meta_info_cls is not None:
                try:
                    show_meta = meta_info_cls(show_dir.name)
                except Exception:
                    show_meta = None
            show_ok, show_err = _call_scrape_metadata(
                scraper,
                fileitem=show_dir_item,
                meta=show_meta,
                mediainfo=mediainfo,
                init_folder=True,
                recursive=False,
                overwrite=False,
            )
            if not show_ok:
                errors.append(f"剧集根目录刮削失败: {show_err}")
        else:
            # 旧版 scraper 不支持 recursive=False 时严禁对其传目录（避免 85s/部全集遍历），仅用轻量 NFO+poster 兜底
            if show_dir.is_dir() and not before_assets["tvshow_nfo"] and mediainfo is not None:
                nfo_fn = getattr(scraper, "metadata_nfo", None)
                if callable(nfo_fn):
                    try:
                        nfo_txt = nfo_fn(meta=meta, mediainfo=mediainfo)
                        if isinstance(nfo_txt, str) and nfo_txt.strip() and not (show_dir / "tvshow.nfo").exists():
                            (show_dir / "tvshow.nfo").write_text(nfo_txt, encoding="utf-8")
                    except Exception as exc:
                        errors.append(f"轻量生成 tvshow.nfo 失败: {exc}")

    # 2. 季目录轻量元数据（season.nfo / seasonXX-poster.jpg），按季去重只做一次，强制 recursive=False
    season_ok = True
    if season_dir_item is not None and season_dir is not None and supports_non_recursive:
        season_num = rec.get("season")
        try:
            season_num_int = int(season_num) if season_num is not None else None
        except (TypeError, ValueError):
            season_num_int = None
        season_already_done = _is_done_cached(_SEASON_METADATA_DONE, season_done_key) or _has_season_metadata(
            show_dir, season_dir, season_num_int,
        )
        if not season_already_done:
            season_meta = None
            if meta_info_cls is not None:
                try:
                    season_meta = meta_info_cls(season_dir.name)
                except Exception:
                    season_meta = None
            season_ok, season_err = _call_scrape_metadata(
                scraper,
                fileitem=season_dir_item,
                meta=season_meta,
                mediainfo=mediainfo,
                init_folder=True,
                parent=show_dir_item,
                recursive=False,
                overwrite=False,
            )
            if season_ok:
                _mark_done_cached(_SEASON_METADATA_DONE, season_done_key, _SHOW_METADATA_DONE_MAX * 2)
            else:
                errors.append(f"季目录刮削失败: {season_err}")

    # 3. 单集文件元数据（episode .nfo / -thumb.jpg）：维持异步单集刮削，同时支持轻量模式（scrape_episode_file=False）跳过
    ep_ok = True
    if scrape_episode_file:
        ep_ok, ep_err = _call_scrape_metadata(
            scraper,
            fileitem=ep_file_item,
            meta=meta,
            mediainfo=mediainfo,
            init_folder=False,
            parent=season_dir_item or show_dir_item,
            overwrite=False,
        )
        if not ep_ok:
            errors.append(f"分集刮削失败: {ep_err}")

    # 4. 校验剧集根目录 poster.jpg 是否存在；若 MP 图片下载静默失败或旧 scraper 跳过目录，则按 poster_url 原子兜底（绝不覆盖已有文件）
    after_assets = inspect_tv_show_metadata(show_dir)
    if show_dir.is_dir() and not after_assets["poster"]:
        fallback_url = str(rec.get("poster_url") or "").strip()
        if not fallback_url and mediainfo is not None:
            raw_p = str(
                getattr(mediainfo, "poster_path", "")
                or (getattr(mediainfo, "tmdb_info", None) or {}).get("poster_path", "")
                or ""
            ).strip()
            if raw_p:
                fallback_url = f"https://image.tmdb.org/t/p/original{raw_p}" if raw_p.startswith("/") else raw_p
        if fallback_url:
            fb_ok, fb_err = _save_show_poster_fallback(
                show_dir, fallback_url, poster_downloader=poster_downloader,
            )
            if not fb_ok and fb_err:
                errors.append(fb_err)
            after_assets = inspect_tv_show_metadata(show_dir)

    # 5. 剧集根目录 tvshow.nfo 简介回退链：仅在中文简介为空时依次查豆瓣（严校验）→ 其他来源 → TMDB 英文，不覆盖已有中文
    tv_ov_source, tv_ov_fields = _ensure_nfo_overview_with_fallback(
        tvshow_nfo,
        media_type="tv",
        rec=rec,
        mediainfo=mediainfo,
        had_plot_before=had_tv_plot_before,
        douban_fetcher=douban_fetcher,
        other_source_fetcher=other_source_fetcher,
        tmdb_en_fetcher=tmdb_en_fetcher,
    )

    if show_ok and (not show_dir.is_dir() or after_assets["poster"]):
        _mark_done_cached(_SHOW_METADATA_DONE, show_done_key, _SHOW_METADATA_DONE_MAX)

    missing_show_assets = [k for k, v in after_assets.items() if not v]
    if show_dir.is_dir() and not after_assets["poster"]:
        if not any("poster" in e.lower() or "海报" in e for e in errors):
            errors.append(f"剧集根目录缺少海报 poster.jpg: {show_dir}")
        err_text = "; ".join(errors)
        _log_warn("PT115 剧集刮削缺少根目录海报: path=%s show_dir=%s err=%s", path, show_dir, err_text)
        return {
            "scraped": False,
            "engine": "mp_native",
            "path": str(path),
            "show_dir": str(show_dir),
            "show_assets": after_assets,
            "missing_show_assets": missing_show_assets,
            "overview_source": tv_ov_source,
            "overview_filled_fields": tv_ov_fields,
            "error": err_text,
        }

    if not show_ok or not ep_ok:
        err_text = "; ".join(errors) or "tv_scrape_failed"
        _log_warn("PT115 剧集刮削未完全成功: path=%s show_dir=%s err=%s", path, show_dir, err_text)
        return {
            "scraped": False,
            "engine": "mp_native",
            "path": str(path),
            "show_dir": str(show_dir),
            "show_assets": after_assets,
            "missing_show_assets": missing_show_assets,
            "overview_source": tv_ov_source,
            "overview_filled_fields": tv_ov_fields,
            "error": err_text,
        }

    return {
        "scraped": True,
        "engine": "mp_native",
        "path": str(path),
        "show_dir": str(show_dir),
        "show_assets": after_assets,
        "missing_show_assets": missing_show_assets,
        "overview_source": tv_ov_source,
        "overview_filled_fields": tv_ov_fields,
        "season_warning": "" if season_ok else "; ".join(errors),
    }


def _default_scrape_strm(local_strm_path: str, recognition: dict) -> dict:
    try:
        from app.schemas import FileItem

        try:
            from app.chain.scraping import ScrapingChain

            scraper = ScrapingChain()
        except ImportError:
            from app.chain.media import MediaChain

            scraper = MediaChain()

        media_chain = None
        try:
            from app.chain.media import MediaChain as _MC

            media_chain = _MC()
        except Exception:
            media_chain = None

        storage_chain = None
        try:
            from app.chain.storage import StorageChain as _SC

            storage_chain = _SC()
        except Exception:
            storage_chain = None

        meta_info_cls = None
        try:
            from app.sdk.media import MetaInfo as _MetaInfo

            meta_info_cls = _MetaInfo
        except Exception:
            try:
                from app.core.metainfo import MetaInfo as _MetaInfo

                meta_info_cls = _MetaInfo
            except Exception:
                meta_info_cls = None

        return _scrape_strm_with_scraper(
            local_strm_path,
            recognition,
            scraper=scraper,
            media_chain=media_chain,
            storage_chain=storage_chain,
            file_item_cls=FileItem,
            meta_info_cls=meta_info_cls,
        )
    except Exception as exc:
        return {"scraped": False, "engine": "mp_native", "path": str(local_strm_path), "error": str(exc)}


class MPNativeAdapter:
    """可注入替身的 MP 原生适配层，供账本同步、三态筛选与执行闭环统一复用。"""

    def __init__(
        self,
        *,
        rule_groups_fn: Callable[[], list[dict]] | None = None,
        recognize_fn: Callable[[str], dict | None] | None = None,
        priority_fn: Callable[..., dict | None] | None = None,
        target_fn: Callable[..., dict] | None = None,
        scrape_fn: Callable[[str, dict], dict] | None = None,
    ):
        self._rule_groups_fn = rule_groups_fn or list_mp_rule_groups
        self._recognize_fn = recognize_fn or _default_recognize
        self._priority_fn = priority_fn or _default_evaluate_priority
        self._target_fn = target_fn or _default_recommend_target
        self._scrape_fn = scrape_fn or _default_scrape_strm

    def list_rule_groups(self) -> list[dict]:
        return list(self._rule_groups_fn())

    def recognize(self, cloud_path: str) -> dict | None:
        res = self._recognize_fn(cloud_path)
        if res is not None:
            return res
        if self._recognize_fn is not _default_recognize:
            for cand in build_fallback_recognize_candidates(cloud_path):
                fb = self._recognize_fn(cand)
                if fb is not None:
                    return fb
        return None

    def evaluate_priority(
        self,
        file_name: str,
        *,
        rule_group: str,
        size: int = 0,
        mediainfo=None,
        description: str = "",
    ) -> dict | None:
        try:
            return self._priority_fn(
                file_name, rule_group=rule_group, size=size, mediainfo=mediainfo, description=description,
            )
        except TypeError:
            return self._priority_fn(file_name, rule_group=rule_group, size=size, mediainfo=mediainfo)

    def recommend_target(
        self,
        cloud_path: str,
        recognition: dict,
        *,
        library_root: str,
        existing_paths: list[str] | tuple[str, ...] | None = None,
        probe_info: dict | None = None,
        vdi: object = None,
    ) -> dict:
        try:
            return self._target_fn(
                cloud_path,
                recognition,
                library_root=library_root,
                existing_paths=existing_paths,
                probe_info=probe_info,
                vdi=vdi,
            )
        except TypeError:
            try:
                return self._target_fn(
                    cloud_path, recognition, library_root=library_root, existing_paths=existing_paths,
                )
            except TypeError:
                return self._target_fn(cloud_path, recognition, library_root=library_root)

    def scrape_strm(self, local_strm_path: str, recognition: dict) -> dict:
        return self._scrape_fn(local_strm_path, recognition)
