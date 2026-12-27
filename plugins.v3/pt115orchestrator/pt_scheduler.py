"""PT 自动化 Phase P4：豆瓣/高分片单池、去重与磁盘/并发/队列/PT预算背压调度器。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import threading
from time import time
from typing import Any, Callable
import uuid

from . import core_config, pt_pipeline
from .store import Store


INFLIGHT_ACTIVE_STATES = ("SUBSCRIBED", "DOWNLOADING", "UPLOADING", "VERIFYING")
TERMINAL_OR_CLEANED_STATES = ("VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED", "DISMISSED", "ARCHIVED")

CHART_SOURCES: tuple[dict[str, Any], ...] = (
    {"key": "douban_top250", "label": "豆瓣电影 Top250", "media_type": "movie", "default_count": 250},
    {"key": "douban_tv_hot", "label": "豆瓣最近热门剧集（综合含外语）", "media_type": "tv", "default_count": 100},
    {"key": "douban_tv_weekly_global", "label": "豆瓣一周全球口碑剧集榜", "media_type": "tv", "default_count": 50},
    {"key": "douban_tv_weekly_chinese", "label": "豆瓣一周华语口碑剧集榜", "media_type": "tv", "default_count": 50},
    {"key": "douban_show_hot", "label": "豆瓣最近热门综艺", "media_type": "tv", "default_count": 100},
    {"key": "douban_movie_hot", "label": "豆瓣最近热门电影", "media_type": "movie", "default_count": 100},
)
VALID_CHART_SOURCE_KEYS = frozenset(c["key"] for c in CHART_SOURCES)

_TMDB_MOVIE_GENRE_IDS: dict[str, str] = {
    "剧情": "18", "喜剧": "35", "动作": "28", "科幻": "878", "悬疑": "9648",
    "犯罪": "80", "爱情": "10749", "动画": "16", "惊悚": "53", "纪录片": "99", "家庭": "10751",
}
_TMDB_TV_GENRE_IDS: dict[str, str] = {
    "剧情": "18", "喜剧": "35", "动作": "10759", "科幻": "10765", "悬疑": "9648",
    "犯罪": "80", "爱情": "10749", "动画": "16", "惊悚": "9648", "纪录片": "99", "家庭": "10751",
}
_TMDB_REGION_LANGS: dict[str, str] = {
    "中国大陆": "zh", "中国香港": "zh", "中国台湾": "zh", "港台": "zh", "华语": "zh",
    "美国": "en", "英国": "en", "欧美": "en",
    "日本": "ja", "韩国": "ko", "法国": "fr", "德国": "de",
}


class SubscriptionCheckUnavailable(RuntimeError):
    """MoviePilot 订阅去重查询不可用，必须阻断提交而不能按未订阅处理。"""


def _parse_media_identity(raw_tmdb_id: str, douban_id: str = "") -> tuple[str, str] | None:
    """解析并规范化受支持的 TMDB/Douban 媒体身份。"""
    raw = str(raw_tmdb_id or "").strip()
    if raw:
        match = re.fullmatch(r"(?:tmdb:)?(\d+)", raw, flags=re.IGNORECASE)
        if match:
            return "themoviedb", str(int(match.group(1)))
        match = re.fullmatch(r"douban:(\d+)", raw, flags=re.IGNORECASE)
        if match:
            return "douban", str(int(match.group(1)))
        return None
    raw_douban = str(douban_id or "").strip()
    match = re.fullmatch(r"(?:douban:)?(\d+)", raw_douban, flags=re.IGNORECASE)
    if match:
        return "douban", str(int(match.group(1)))
    return None


def _canonical_media_id(raw_tmdb_id: str, douban_id: str = "") -> str | None:
    parsed = _parse_media_identity(raw_tmdb_id, douban_id)
    if parsed is None:
        return None
    source, media_id = parsed
    return media_id if source == "themoviedb" else f"douban:{media_id}"


def _normalize_media_type(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if val in ("tv", "series", "电视剧", "剧集", "动漫", "综艺"):
        return "tv"
    return "movie"


def _ledger_has_work(db, media_type: str, tmdb_id: str) -> bool:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
    ).fetchone()
    if not exists:
        return False
    row = db.execute(
        "SELECT 1 FROM core_library_ledger WHERE media_type=? AND tmdb_id=? LIMIT 1",
        (media_type, str(tmdb_id)),
    ).fetchone()
    return row is not None


def _default_subscribe_checker(media_type: str, tmdb_id: str) -> bool:
    """兼容 MP 3.3.0/3.3.2 V3 SubscribeOper(media_source, media_id) 与历史签名。"""
    parsed = _parse_media_identity(tmdb_id)
    if parsed is None:
        raise ValueError("无法解析媒体 ID，拒绝调用 MoviePilot 订阅查询")
    source, ident = parsed
    try:
        from app.db.oper.subscribe import SubscribeOper  # type: ignore
        oper = SubscribeOper()
        mtype = "电视剧" if media_type == "tv" else "电影"
        if hasattr(oper, "exists"):
            try:
                return bool(oper.exists(media_source=source, media_id=ident, mtype=mtype))
            except TypeError:
                pass
        if hasattr(oper, "list_by_media_identity"):
            try:
                return bool(oper.list_by_media_identity(media_source=source, media_id=ident))
            except TypeError:
                pass
        # 严格 fail-closed：未成功调用到任何订阅去重接口时不得返回 False 放行重复订阅
        raise SubscriptionCheckUnavailable("MoviePilot SubscribeOper 去重接口签名不兼容或不可用")
    except (ValueError, SubscriptionCheckUnavailable):
        raise
    except Exception as exc:
        raise SubscriptionCheckUnavailable(str(exc) or exc.__class__.__name__) from exc


def _resolve_whitelist_site_ids(site_whitelist: list[str] | tuple[str, ...]) -> list[int]:
    """将配置中的站点白名单（名称或整数 ID）解析为 MoviePilot 站点 ID 列表。"""
    raw_list = [str(s or "").strip() for s in (site_whitelist or ()) if str(s or "").strip()]
    if not raw_list:
        return []
    wanted_lower = {s.lower() for s in raw_list}
    wanted_ids = {int(s) for s in raw_list if s.isdigit()}
    resolved: list[int] = []
    try:
        from app.db.site_oper import SiteOper  # type: ignore
        for site in SiteOper().list() or []:
            sid = getattr(site, "id", None)
            if sid is None:
                continue
            sid_int = int(sid)
            name = str(getattr(site, "name", "") or "").strip().lower()
            domain = str(getattr(site, "domain", "") or "").strip().lower()
            if sid_int in wanted_ids or (name and name in wanted_lower) or (domain and domain in wanted_lower):
                if sid_int not in resolved:
                    resolved.append(sid_int)
    except Exception:
        # 无法访问 MP SiteOper 时，保留显式整数 ID
        resolved = sorted(wanted_ids)
    return resolved


def _default_subscribe_adder(item: dict[str, Any]) -> tuple[int | None, str]:
    """兼容 MP 3.3.0/3.3.2 V3 SubscribeChain.add(media_source, media_id) 真实签名，提交前强制执行站点白名单。"""
    try:
        from app.chain.subscribe import SubscribeChain  # type: ignore
        from app.schemas.types import MediaSource, MediaType  # type: ignore

        mtype = MediaType.TV if item.get("media_type") == "tv" else MediaType.MOVIE
        raw_id = str(item.get("tmdb_id") or "").strip()
        douban_id = str(item.get("douban_id") or "").strip()
        parsed = _parse_media_identity(raw_id, douban_id)
        if parsed is None:
            return None, "无法解析媒体 ID，已阻止提交 MoviePilot 订阅"
        source, media_id = parsed
        if source == "douban":
            media_source = MediaSource.Douban
        else:
            # MoviePilot V3 MediaSource 枚举成员为 TMDB（非 TheMovieDb）
            media_source = getattr(MediaSource, "TMDB", None) or getattr(MediaSource, "TheMovieDb", None)

        extra_kwargs: dict[str, Any] = {}
        whitelist = item.get("site_whitelist") or []
        if isinstance(whitelist, (list, tuple)) and whitelist:
            site_ids = _resolve_whitelist_site_ids(list(whitelist))
            if not site_ids:
                return None, f"站点白名单 {list(whitelist)} 在 MoviePilot 中未匹配到任何有效站点，已阻止全站订阅"
            extra_kwargs["sites"] = site_ids

        sub_id, msg = SubscribeChain().add(
            title=str(item.get("title") or ""),
            year=str(item.get("year") or ""),
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            exist_ok=True,
            **extra_kwargs,
        )
        return (int(sub_id) if sub_id else None), str(msg or "")
    except Exception as exc:
        return None, f"调用 MoviePilot SubscribeChain 失败: {exc}"


def _default_douban_fetcher(source: str, page: int = 1, count: int = 25) -> list[dict[str, Any]]:
    """复用 MoviePilot 原生 RecommendChain / DoubanChain / DoubanApi 拉取各豆瓣榜单（含限流与异常降级）。"""
    raw_items: list[Any] = []
    # 豆瓣接口通常单页最多返回 25 条。按页拉取并合并，避免依赖接口是否接受大 count。
    page_size = 25
    requested = max(1, min(250, int(count or page_size)))
    pages = max(1, (requested + page_size - 1) // page_size)
    is_tv_source = source in ("douban_tv_hot", "douban_tv_weekly_chinese", "douban_tv_weekly_global", "douban_show_hot")
    for current_page in range(max(1, int(page or 1)), max(1, int(page or 1)) + pages):
        page_items: list[Any] = []
        if source == "douban_show_hot":
            try:
                from app.modules.douban.apiv2 import DoubanApi  # type: ignore

                resp = DoubanApi().show_hot(start=(current_page - 1) * page_size, count=page_size)
                if isinstance(resp, dict):
                    page_items = resp.get("subject_collection_items") or []
            except Exception:
                page_items = []
            if not page_items:
                try:
                    from app.chain.recommend import RecommendChain  # type: ignore

                    rc = RecommendChain()
                    if hasattr(rc, "douban_tvs"):
                        page_items = rc.douban_tvs(sort="U", tags="综艺", page=current_page, count=page_size) or []
                except Exception:
                    page_items = []
        else:
            try:
                from app.chain.recommend import RecommendChain  # type: ignore

                rc = RecommendChain()
                if source == "douban_top250" and hasattr(rc, "douban_movie_top250"):
                    page_items = rc.douban_movie_top250(page=current_page, count=page_size) or []
                elif source == "douban_tv_hot" and hasattr(rc, "douban_tv_hot"):
                    page_items = rc.douban_tv_hot(page=current_page, count=page_size) or []
                elif source == "douban_tv_weekly_chinese" and hasattr(rc, "douban_tv_weekly_chinese"):
                    page_items = rc.douban_tv_weekly_chinese(page=current_page, count=page_size) or []
                elif source == "douban_tv_weekly_global" and hasattr(rc, "douban_tv_weekly_global"):
                    page_items = rc.douban_tv_weekly_global(page=current_page, count=page_size) or []
                elif source == "douban_movie_hot" and hasattr(rc, "douban_movie_hot"):
                    page_items = rc.douban_movie_hot(page=current_page, count=page_size) or []
            except Exception:
                page_items = []

            if not page_items:
                try:
                    from app.chain.douban import DoubanChain  # type: ignore

                    dc = DoubanChain()
                    if source == "douban_top250" and hasattr(dc, "movie_top250"):
                        page_items = dc.movie_top250(page=current_page, count=page_size) or []
                    elif source == "douban_tv_hot" and hasattr(dc, "tv_hot"):
                        page_items = dc.tv_hot(page=current_page, count=page_size) or []
                    elif source == "douban_tv_weekly_chinese" and hasattr(dc, "tv_weekly_chinese"):
                        page_items = dc.tv_weekly_chinese(page=current_page, count=page_size) or []
                    elif source == "douban_tv_weekly_global" and hasattr(dc, "tv_weekly_global"):
                        page_items = dc.tv_weekly_global(page=current_page, count=page_size) or []
                    elif source == "douban_movie_hot" and hasattr(dc, "movie_hot"):
                        page_items = dc.movie_hot(page=current_page, count=page_size) or []
                except Exception:
                    page_items = []
        if not page_items:
            break
        raw_items.extend(page_items)
        if len(raw_items) >= requested:
            break

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    default_mtype = "tv" if is_tv_source else "movie"
    for entry in raw_items[:requested]:
        if isinstance(entry, dict):
            msrc = str(entry.get("media_source") or entry.get("source") or "").lower()
            mid = str(entry.get("media_id") or "").strip()
            tmdb = str(entry.get("tmdb_id") or entry.get("tmdbid") or (mid if "tmdb" in msrc or "themoviedb" in msrc else "")).strip()
            douban = str(entry.get("douban_id") or entry.get("doubanid") or (mid if "douban" in msrc else "") or entry.get("id") or "").strip()
            title = str(entry.get("title") or entry.get("name") or "").strip()
            year = entry.get("year")
            raw_rating = entry.get("vote_average") if entry.get("vote_average") is not None else entry.get("rating")
            if isinstance(raw_rating, dict):
                raw_rating = raw_rating.get("value")
            mtype = _normalize_media_type(str(entry.get("type") or entry.get("media_type") or default_mtype))
            genres = entry.get("genres") or []
            genre_ids = entry.get("genre_ids") or []
            category = str(entry.get("category") or "").strip()
            card_subtitle = str(entry.get("card_subtitle") or "").strip()
            tags = entry.get("tags") or ""
            overview = str(entry.get("overview") or entry.get("summary") or "").strip()
            region = str(entry.get("region") or entry.get("countries") or "").strip()
        else:
            tmdb = str(getattr(entry, "tmdb_id", "") or "").strip()
            douban = str(getattr(entry, "douban_id", "") or getattr(entry, "media_id", "") or "").strip()
            title = str(getattr(entry, "title", "") or "").strip()
            year = getattr(entry, "year", None)
            raw_rating = getattr(entry, "vote_average", None)
            mtype_val = getattr(entry, "type", None)
            mtype_str = getattr(mtype_val, "value", mtype_val) if mtype_val is not None else default_mtype
            mtype = _normalize_media_type(str(mtype_str or default_mtype))
            genres = getattr(entry, "genres", None) or []
            genre_ids = getattr(entry, "genre_ids", None) or []
            category = str(getattr(entry, "category", "") or "").strip()
            card_subtitle = ""
            tags = ""
            overview = str(getattr(entry, "overview", "") or "").strip()
            region = ""
        ident = tmdb or (f"douban:{douban}" if douban else "")
        if not ident or not title:
            continue
        if ident in seen:
            continue
        seen.add(ident)
        try:
            rating_val = float(raw_rating) if raw_rating is not None and str(raw_rating).strip() != "" else None
        except (TypeError, ValueError):
            rating_val = None
        out.append({
            "source": source,
            "media_type": mtype,
            "tmdb_id": ident,
            "douban_id": douban,
            "title": title,
            "year": int(year) if str(year or "").isdigit() else None,
            "rating": rating_val,
            "genres": genres,
            "genre_ids": genre_ids,
            "category": category,
            "card_subtitle": card_subtitle,
            "tags": tags,
            "region": region,
            "overview": overview[:180],
        })
    return out


def _existing_ancestor(path_str: str) -> str:
    """向上查找存在的目录（若只剩下根目录 '/' 则返回空串，避免误把容器根分区当媒体盘）。"""
    clean = str(path_str or "").strip()
    if not clean:
        return ""
    p = Path(clean)
    for cand in (p, *p.parents):
        s = str(cand)
        if s == "/":
            break
        if cand.exists():
            return s
    return ""


def _resolve_disk_probe_path(store) -> str:
    """优先检测 qB 下载目录 / MP 媒体目录 / STRM 目录所在真实存储卷，避免误测容器根分区 /。"""
    candidates: list[str] = []
    # 1. qB 种子实际 save_path
    try:
        with store.read() as db:
            rows = db.execute(
                """
                SELECT save_path, COUNT(*) AS cnt FROM pt_pipeline_tasks
                WHERE save_path<>'' GROUP BY save_path ORDER BY cnt DESC LIMIT 5
                """
            ).fetchall()
            for r in rows:
                candidates.append(str(r["save_path"] or ""))
    except Exception:
        pass

    # 2. MP DirectoryHelper 配置的下载目录与媒体库目录（MP V3 位于 app.application.directory，兼容旧版 app.helper.directory）
    try:
        try:
            from app.application.directory import DirectoryHelper  # type: ignore
        except ImportError:
            from app.helper.directory import DirectoryHelper  # type: ignore
        dirs = DirectoryHelper().get_dirs() or []
        for d in dirs:
            for attr in ("download_path", "library_path"):
                val = getattr(d, attr, None)
                if val:
                    candidates.append(str(val))
    except Exception:
        pass

    # 3. 插件配置的本地 STRM 目录
    try:
        cfg = core_config.load_core_config(store)
        if getattr(cfg, "local_strm_root", ""):
            candidates.append(str(cfg.local_strm_root))
    except Exception:
        pass

    for raw in candidates:
        found = _existing_ancestor(raw)
        if found:
            return found

    # 4. 常见 NAS 挂载点（仅当与容器根分区不同设备或存在目录时选用）
    try:
        root_dev = os.stat("/").st_dev
    except OSError:
        root_dev = None
    for mount in ("/media", "/downloads", "/网盘", "/vol1", "/data"):
        if os.path.isdir(mount):
            try:
                if root_dev is None or os.stat(mount).st_dev != root_dev:
                    return mount
            except OSError:
                continue
    return "/"


def _default_disk_free_info(store) -> tuple[float, str]:
    probe_path = _resolve_disk_probe_path(store)
    try:
        usage = shutil.disk_usage(probe_path)
        return round(usage.free / (1024 ** 3), 2), probe_path
    except OSError:
        return 0.0, probe_path


def _default_disk_free_gb(store) -> float:
    gb, _ = _default_disk_free_info(store)
    return gb


_CHART_REGION_SYNONYMS: dict[str, tuple[str, ...]] = {
    "欧美": ("欧美", "美国", "英国", "法国", "德国", "加拿大", "澳大利亚", "意大利", "西班牙"),
    "华语": ("华语", "中国大陆", "中国香港", "中国台湾", "香港", "台湾"),
}


def _matches_chart_year(item_year: int | None, year_filter: str) -> bool:
    yf = str(year_filter or "").strip()
    if not yf:
        return True
    if item_year is None:
        return False
    if re.fullmatch(r"\d{4}", yf):
        return item_year == int(yf)
    decade_ranges = {
        "2010年代": (2010, 2019),
        "2000年代": (2000, 2009),
        "90年代": (1990, 1999),
        "80年代": (1980, 1989),
    }
    if yf in decade_ranges:
        lo, hi = decade_ranges[yf]
        return lo <= item_year <= hi
    return True


def _matches_chart_metadata_token(item: dict[str, Any], token: str, *, is_region: bool = False) -> bool:
    tk = str(token or "").strip()
    if not tk:
        return True
    parts: list[str] = []
    for k in ("category", "card_subtitle", "region", "countries", "tags", "overview", "title"):
        val = item.get(k)
        if isinstance(val, list):
            parts.extend(str(v) for v in val if v)
        elif val:
            parts.append(str(val))
    for g in (item.get("genres") or []):
        if isinstance(g, dict) and g.get("name"):
            parts.append(str(g["name"]))
        elif g:
            parts.append(str(g))
    hay = " ".join(parts).lower()
    if not hay:
        return False
    candidates = _CHART_REGION_SYNONYMS.get(tk, (tk,)) if is_region else (tk,)
    return any(c.lower() in hay for c in candidates)


def import_batch_items(
    store,
    *,
    source: str = "manual",
    items: list[dict[str, Any]] | None = None,
    page: int = 1,
    count: int = 25,
    douban_fetcher: Callable[[str, int, int], list[dict[str, Any]]] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
    chart_filters: dict[str, Any] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """导入豆瓣片单或手动 TMDB 列表，并自动对照 core_library_ledger 与 MoviePilot 订阅去重；
    传入 chart_filters 时按评分下限/风格/地区/年代/排除非影视类型过滤（暂无评分项默认不被评分下限误杀）。
    """
    stamp = int(time() * 1000) if now is None else int(now)
    src = str(source or "manual").strip()
    if items is not None:
        raw_list = list(items)
    else:
        fetcher = douban_fetcher or _default_douban_fetcher
        raw_list = fetcher(src, page, count)

    f_cfg = chart_filters if isinstance(chart_filters, dict) else {}
    min_rating_filter = max(0.0, float(f_cfg.get("min_rating") or 0.0))
    genre_filter = str(f_cfg.get("genre") or "").strip()
    region_filter = str(f_cfg.get("region") or "").strip()
    year_filter = str(f_cfg.get("year") or "").strip()
    raw_ex = f_cfg.get("exclude_genres")
    if isinstance(raw_ex, list):
        exclude_tokens = [str(s).strip() for s in raw_ex if str(s).strip()]
    elif isinstance(raw_ex, str):
        exclude_tokens = [s.strip() for s in raw_ex.split(",") if s.strip()]
    else:
        exclude_tokens = []

    checker = subscribe_checker or _default_subscribe_checker
    imported = 0
    skipped_lib = 0
    skipped_sub = 0
    skipped_low_rating = 0
    skipped_excluded_genre = 0
    skipped_filter_mismatch = 0
    duplicates = 0

    with store.write() as db:
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            mtype = _normalize_media_type(str(item.get("media_type") or item.get("type") or "movie"))
            douban_id = str(item.get("douban_id") or "").strip()
            raw_tmdb_id = str(item.get("tmdb_id") or item.get("tmdbid") or "").strip()
            tmdb_id = _canonical_media_id(raw_tmdb_id, douban_id) or ""
            title = str(item.get("title") or "").strip() or f"TMDB-{tmdb_id}"
            if not tmdb_id:
                continue
            year_raw = item.get("year")
            year = int(year_raw) if str(year_raw or "").isdigit() else None
            rating_raw = item.get("rating")
            if isinstance(rating_raw, dict):
                rating_raw = rating_raw.get("value")
            try:
                rating = float(rating_raw) if rating_raw is not None and str(rating_raw).strip() != "" else None
            except (TypeError, ValueError):
                rating = None
            priority = int(item.get("priority") or (100 + idx))

            # 榜单筛选过滤（不满足条件直接跳过、不入队，并按原因分桶统计）
            # 1) 评分下限：仅对已有明确评分（>0）且低于下限的作品过滤，暂无评分新片/新剧默认不误杀
            if min_rating_filter > 0 and rating is not None and rating > 0 and rating < min_rating_filter:
                skipped_low_rating += 1
                continue
            # 2) 排除非影视类型（复用探索选片同一套 _matches_excluded_genre 口径）
            if exclude_tokens and _matches_excluded_genre(item, item, exclude_tokens):
                skipped_excluded_genre += 1
                continue
            # 3) 风格 / 地区 / 年代筛选
            if year_filter and not _matches_chart_year(year, year_filter):
                skipped_filter_mismatch += 1
                continue
            if genre_filter and not _matches_chart_metadata_token(item, genre_filter, is_region=False):
                skipped_filter_mismatch += 1
                continue
            if region_filter and not _matches_chart_metadata_token(item, region_filter, is_region=True):
                skipped_filter_mismatch += 1
                continue

            existing = db.execute(
                "SELECT id FROM pt_batch_queue WHERE media_type=? AND tmdb_id=?",
                (mtype, tmdb_id),
            ).fetchone()
            if existing is not None:
                duplicates += 1
                continue

            status = "QUEUED"
            skip_reason = ""
            if _ledger_has_work(db, mtype, tmdb_id):
                status = "SKIPPED"
                skip_reason = "已在 115 资源库账本中"
                skipped_lib += 1
            elif checker(mtype, tmdb_id):
                status = "SKIPPED"
                skip_reason = "已在 MoviePilot 订阅列表中"
                skipped_sub += 1
            else:
                imported += 1

            db.execute(
                """
                INSERT INTO pt_batch_queue(
                    source, media_type, tmdb_id, douban_id, title, year, rating,
                    priority, status, skip_reason, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(item.get("source") or src), mtype, tmdb_id, douban_id,
                    title, year, rating, priority, status, skip_reason, stamp, stamp,
                ),
            )

        if src in VALID_CHART_SOURCE_KEYS:
            summary_payload = {
                "source": src,
                "last_imported_at": stamp,
                "total_received": len(raw_list),
                "imported": imported,
                "skipped_in_library": skipped_lib,
                "skipped_subscribed": skipped_sub,
                "skipped_low_rating": skipped_low_rating,
                "skipped_excluded_genre": skipped_excluded_genre,
                "skipped_filter_mismatch": skipped_filter_mismatch,
                "duplicates": duplicates,
                "all_covered": bool(len(raw_list) > 0 and imported == 0),
            }
            Store.cursor(db, f"pt_chart_import:{src}", json.dumps(summary_payload, ensure_ascii=False), stamp)

    all_covered = bool(len(raw_list) > 0 and imported == 0)
    return {
        "source": src,
        "total_received": len(raw_list),
        "imported": imported,
        "skipped_in_library": skipped_lib,
        "skipped_subscribed": skipped_sub,
        "skipped_low_rating": skipped_low_rating,
        "skipped_excluded_genre": skipped_excluded_genre,
        "skipped_filter_mismatch": skipped_filter_mismatch,
        "duplicates": duplicates,
        "all_covered": all_covered,
        "real_115_writes": 0,
    }


def _extract_media_item(entry: Any, *, default_provider: str, default_mtype: str) -> dict[str, Any] | None:
    """将 MoviePilot MediaInfo 对象或 dict 统一投影为探索海报墙与入队结构。"""
    if isinstance(entry, dict):
        msrc = str(entry.get("media_source") or entry.get("source") or "").lower()
        mid = str(entry.get("media_id") or "").strip()
        tmdb = str(entry.get("tmdb_id") or entry.get("tmdbid") or (mid if "tmdb" in msrc or "themoviedb" in msrc else "")).strip()
        douban = str(entry.get("douban_id") or entry.get("doubanid") or (mid if "douban" in msrc else "") or (entry.get("id") if default_provider == "douban" else "") or "").strip()
        title = str(entry.get("title") or entry.get("name") or "").strip()
        year = entry.get("year")
        rating = entry.get("vote_average") if entry.get("vote_average") is not None else entry.get("rating")
        poster = str(entry.get("poster_path") or entry.get("poster_url") or entry.get("poster") or "").strip()
        overview = str(entry.get("overview") or entry.get("summary") or "").strip()
        mtype = _normalize_media_type(str(entry.get("type") or entry.get("media_type") or default_mtype))
    else:
        tmdb = str(getattr(entry, "tmdb_id", "") or "").strip()
        douban = str(getattr(entry, "douban_id", "") or "").strip()
        if not tmdb and not douban:
            mid = str(getattr(entry, "media_id", "") or "").strip()
            if default_provider == "tmdb":
                tmdb = mid
            else:
                douban = mid
        title = str(getattr(entry, "title", "") or "").strip()
        year = getattr(entry, "year", None)
        rating = getattr(entry, "vote_average", None)
        poster = str(getattr(entry, "poster_path", "") or "").strip()
        overview = str(getattr(entry, "overview", "") or "").strip()
        mtype_val = getattr(entry, "type", None)
        mtype_str = getattr(mtype_val, "value", mtype_val) if mtype_val is not None else default_mtype
        mtype = _normalize_media_type(str(mtype_str or default_mtype))

    if poster.startswith("/") and default_provider == "tmdb":
        poster = f"https://image.tmdb.org/t/p/w500{poster}"
    ident = _canonical_media_id(tmdb, douban)
    if not ident or not title:
        return None
    try:
        rating_val = round(float(rating), 1) if rating is not None and str(rating).strip() != "" else None
    except (TypeError, ValueError):
        rating_val = None
    year_int = int(year) if str(year or "").isdigit() else None
    return {
        "provider": default_provider,
        "source": f"discover_{default_provider}",
        "media_type": mtype,
        "tmdb_id": ident,
        "douban_id": douban,
        "title": title,
        "year": year_int,
        "rating": rating_val,
        "poster_url": poster,
        "overview": overview[:180],
    }


DEFAULT_DISCOVER_EXCLUDE_GENRES = "演唱会,纪录片,真人秀,脱口秀,短片,音乐"

_EXCLUDE_GENRE_RULES: dict[str, tuple[tuple[str, ...], tuple[int, ...]]] = {
    "演唱会": (("演唱会", "巡回演唱会", "live", "concert", "音乐会", "舞台剧", "歌会", "跨年晚会", "春晚"), (10402,)),
    "纪录片": (("纪录片", "记录片", "documentary"), (99,)),
    "真人秀": (("真人秀", "综艺", "reality", "选秀"), (10764,)),
    "脱口秀": (("脱口秀", "talk show", "单口喜剧"), (10767,)),
    "短片": (("短片", "微电影", "short"), ()),
    "音乐": (("音乐", "歌舞剧", "mv"), (10402,)),
}


def _matches_excluded_genre(entry: Any, item: dict[str, Any], excluded_tokens: list[str]) -> bool:
    if not excluded_tokens:
        return False
    genre_ids: set[int] = set()
    genre_texts: list[str] = [
        str(item.get("title") or ""),
        str(item.get("overview") or ""),
    ]
    if isinstance(entry, dict):
        for g in (entry.get("genre_ids") or []):
            if str(g).isdigit():
                genre_ids.add(int(g))
        for g in (entry.get("genres") or []):
            if isinstance(g, dict):
                if str(g.get("id") or "").isdigit():
                    genre_ids.add(int(g["id"]))
                if g.get("name"):
                    genre_texts.append(str(g["name"]))
            elif g:
                genre_texts.append(str(g))
        for key in ("category", "card_subtitle", "tags"):
            v = entry.get(key)
            if v:
                genre_texts.append(str(v))
    else:
        for g in (getattr(entry, "genre_ids", None) or []):
            if str(g).isdigit():
                genre_ids.add(int(g))
        for g in (getattr(entry, "genres", None) or []):
            if isinstance(g, dict) and g.get("name"):
                genre_texts.append(str(g["name"]))
            elif g:
                genre_texts.append(str(g))
        for attr in ("category", "title", "original_title", "overview"):
            v = getattr(entry, attr, None)
            if v:
                genre_texts.append(str(v))

    hay = " ".join(genre_texts).lower()
    for token in excluded_tokens:
        rule = _EXCLUDE_GENRE_RULES.get(token)
        if rule is not None:
            kws, ids = rule
            if any(gid in genre_ids for gid in ids):
                return True
            if any(kw in hay for kw in kws):
                return True
        elif token.lower() in hay:
            return True
    return False


def _fetch_discover_subpage(
    *,
    provider: str,
    media_type: str,
    sort: str,
    min_rating: float,
    genre: str,
    region: str,
    year: str,
    sub_page: int,
    per_sub: int = 20,
    chain=None,
) -> list[Any]:
    """拉取单个上游发现子页（豆瓣按 20 条对齐原生接口防跳条，TMDB 原生每页 20 条）。"""
    from app.schemas.types import MediaType  # type: ignore

    mtype_enum = MediaType.TV if media_type == "tv" else MediaType.MOVIE
    sp = max(1, int(sub_page or 1))
    if provider == "tmdb":
        if chain is None:
            from app.chain.tmdb import TmdbChain  # type: ignore
            chain = TmdbChain()
        if sort == "score":
            sort_by = "vote_average.desc"
        elif sort == "time":
            sort_by = "first_air_date.desc" if media_type == "tv" else "primary_release_date.desc"
        else:
            sort_by = "popularity.desc"
        genre_map = _TMDB_TV_GENRE_IDS if media_type == "tv" else _TMDB_MOVIE_GENRE_IDS
        with_genres = genre_map.get(genre, genre if genre.isdigit() else "")
        with_lang = _TMDB_REGION_LANGS.get(region, region if len(region) == 2 and region.isalpha() else "")
        vote_count = 100 if (sort == "score" or min_rating >= 6.0) else 0
        release_date = year if re.fullmatch(r"\d{4}", year) else ""
        return chain.tmdb_discover(
            mtype=mtype_enum,
            sort_by=sort_by,
            with_genres=with_genres,
            with_original_language=with_lang,
            with_keywords="",
            with_watch_providers="",
            vote_average=float(min_rating or 0.0),
            vote_count=vote_count,
            release_date=release_date,
            page=sp,
        ) or []

    if chain is None:
        from app.chain.douban import DoubanChain  # type: ignore
        chain = DoubanChain()
    douban_sort = {"score": "S", "hot": "U", "time": "R"}.get(sort, "S")
    tag_parts = [p for p in (genre, region, year) if p]
    tags = ",".join(tag_parts)
    return chain.douban_discover(
        mtype=mtype_enum,
        sort=douban_sort,
        tags=tags,
        page=sp,
        count=max(1, min(30, int(per_sub or 20))),
    ) or []


_DISCOVER_STREAM_LOCK = threading.Lock()
_DISCOVER_STREAM_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_DISCOVER_STREAM_TTL_SECONDS = 300.0
_DISCOVER_STREAM_MAX_ENTRIES = 16


def clear_discover_stream_cache() -> None:
    """清空探索选片分页流缓存（供测试或显式刷新使用）。"""
    with _DISCOVER_STREAM_LOCK:
        _DISCOVER_STREAM_CACHE.clear()


def _get_or_create_discover_stream(cache_key: tuple[Any, ...], now_ts: float, *, acquire_ref: bool = False) -> dict[str, Any]:
    with _DISCOVER_STREAM_LOCK:
        # 绝不淘汰或过期任何正在被持有（active_refs > 0 或 lock 被占用）的活跃流，保证同 key 全程唯一流对象
        expired = [
            k for k, v in _DISCOVER_STREAM_CACHE.items()
            if (now_ts - float(v.get("ts") or 0.0)) > _DISCOVER_STREAM_TTL_SECONDS
            and int(v.get("active_refs") or 0) <= 0
            and not v["lock"].locked()
        ]
        for k in expired:
            _DISCOVER_STREAM_CACHE.pop(k, None)
        entry = _DISCOVER_STREAM_CACHE.get(cache_key)
        if entry is None:
            if len(_DISCOVER_STREAM_CACHE) >= _DISCOVER_STREAM_MAX_ENTRIES:
                idle_keys = [
                    k for k, v in _DISCOVER_STREAM_CACHE.items()
                    if int(v.get("active_refs") or 0) <= 0 and not v["lock"].locked()
                ]
                if idle_keys:
                    oldest_key = min(idle_keys, key=lambda k: float(_DISCOVER_STREAM_CACHE[k].get("ts") or 0.0))
                    _DISCOVER_STREAM_CACHE.pop(oldest_key, None)
            entry = {
                "lock": threading.Lock(),
                "active_refs": 0,
                "valid_items": [],
                "seen_raw": set(),
                "seen_valid": set(),
                "next_sub_page": 1,
                "exhausted": False,
                "raw_fetched": 0,
                "excluded_count": 0,
                "ts": now_ts,
            }
            _DISCOVER_STREAM_CACHE[cache_key] = entry
        else:
            entry["ts"] = now_ts
        if acquire_ref:
            entry["active_refs"] = int(entry.get("active_refs") or 0) + 1
        return entry


def _release_discover_stream(entry: dict[str, Any]) -> None:
    with _DISCOVER_STREAM_LOCK:
        entry["active_refs"] = max(0, int(entry.get("active_refs") or 0) - 1)
        entry["ts"] = time()


def _default_discover_fetcher(
    *,
    provider: str,
    media_type: str,
    sort: str,
    min_rating: float,
    genre: str,
    region: str,
    year: str,
    page: int,
    count: int,
) -> list[Any]:
    """向后兼容包装：按单子页拉取上游数据。"""
    return _fetch_discover_subpage(
        provider=provider,
        media_type=media_type,
        sort=sort,
        min_rating=min_rating,
        genre=genre,
        region=region,
        year=year,
        sub_page=max(1, int(page or 1)),
        per_sub=20,
    )


def discover_media(
    store,
    *,
    provider: str = "douban",
    media_type: str = "movie",
    sort: str = "score",
    min_rating: float = 0.0,
    genre: str = "",
    region: str = "",
    year: str = "",
    exclude_genres: str = DEFAULT_DISCOVER_EXCLUDE_GENRES,
    page: int = 1,
    count: int = 60,
    discover_fetcher: Callable[..., list[Any]] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """探索选片接口：动态多子页聚合 MP 原生豆瓣/TMDB 发现结果，在聚合全集上做评分与非影视过滤，尽量取满 60/90 部直到真实耗尽。"""
    prov = "tmdb" if str(provider or "").strip().lower() == "tmdb" else "douban"
    mtype = _normalize_media_type(media_type)
    sort_norm = str(sort or "score").strip().lower()
    if sort_norm not in ("score", "hot", "time"):
        sort_norm = "score"
    try:
        min_r = max(0.0, min(10.0, float(min_rating or 0.0)))
    except (TypeError, ValueError):
        min_r = 0.0
    g_val = str(genre or "").strip()
    r_val = str(region or "").strip()
    y_val = str(year or "").strip()
    p_val = max(1, int(page or 1))
    c_val = max(1, min(90, int(count or 60)))
    # 若用户显式选择了某类型（如纪录片），自动从排除列表剔除该项避免自相矛盾
    excluded_tokens = [
        tok.strip()
        for tok in re.split(r"[,，\s]+", str(exclude_genres or ""))
        if tok.strip() and tok.strip() != g_val
    ]

    error_msg = ""
    valid_all: list[dict[str, Any]] = []
    seen_valid: set[str] = set()
    seen_raw: set[str] = set()
    excluded_count = 0
    raw_fetched = 0
    sub_pages_fetched = 0
    stream_exhausted = False
    truncated_by_budget = False
    has_more = False

    if discover_fetcher is None:
        # 生产路径：按筛选条件维护短 TTL 分页流游标（每条流独立加锁保证并发同条件请求结果一致且不误标 exhausted），
        # 按过滤后精确偏移 [offset : offset+c_val] 切片并连续推进上游子页，重过滤单次预算支持至多 100 子页（2000 原始条），
        # 仍未取满时显式返回 exhausted=False / has_more=True / truncated_by_budget=True。
        offset = (p_val - 1) * c_val
        need_total = offset + c_val
        stream_key = (prov, mtype, sort_norm, round(min_r, 2), g_val, r_val, y_val, tuple(excluded_tokens))
        stream = _get_or_create_discover_stream(stream_key, time(), acquire_ref=True)
        try:
            with stream["lock"]:
                stream["ts"] = time()
                chain_obj = None
                if len(stream["valid_items"]) < need_total and not stream["exhausted"]:
                    try:
                        if prov == "tmdb":
                            from app.chain.tmdb import TmdbChain  # type: ignore
                            chain_obj = TmdbChain()
                        else:
                            from app.chain.douban import DoubanChain  # type: ignore
                            chain_obj = DoubanChain()
                    except Exception as exc:
                        error_msg = f"探索数据源暂不可用：{exc}"
                        chain_obj = None

                if not error_msg and len(stream["valid_items"]) < need_total and not stream["exhausted"]:
                    per_call_budget = 100
                    for _ in range(per_call_budget):
                        if len(stream["valid_items"]) >= need_total or stream["exhausted"]:
                            break
                        sp = int(stream["next_sub_page"])
                        try:
                            batch = _fetch_discover_subpage(
                                provider=prov,
                                media_type=mtype,
                                sort=sort_norm,
                                min_rating=min_r,
                                genre=g_val,
                                region=r_val,
                                year=y_val,
                                sub_page=sp,
                                per_sub=20,
                                chain=chain_obj,
                            ) or []
                        except Exception as exc:
                            if sub_pages_fetched == 0 and len(stream["valid_items"]) == 0:
                                error_msg = f"探索数据源暂不可用：{exc}"
                            break
                        stream["next_sub_page"] = sp + 1
                        sub_pages_fetched += 1
                        if not batch:
                            stream["exhausted"] = True
                            break
                        stream["raw_fetched"] += len(batch)
                        new_in_batch = 0
                        for entry in batch:
                            item = _extract_media_item(entry, default_provider=prov, default_mtype=mtype)
                            if item is None:
                                continue
                            key = f"{item['media_type']}:{item['tmdb_id']}"
                            if key in stream["seen_raw"]:
                                continue
                            stream["seen_raw"].add(key)
                            new_in_batch += 1
                            if min_r > 0 and (item["rating"] is None or float(item["rating"]) < min_r):
                                continue
                            if _matches_excluded_genre(entry, item, excluded_tokens):
                                stream["excluded_count"] += 1
                                continue
                            if key not in stream["seen_valid"]:
                                stream["seen_valid"].add(key)
                                stream["valid_items"].append(item)
                        if new_in_batch == 0:
                            stream["exhausted"] = True
                            break
                raw_fetched = int(stream["raw_fetched"])
                excluded_count = int(stream["excluded_count"])
                stream_exhausted = bool(stream["exhausted"])
                normalized = [dict(x) for x in stream["valid_items"][offset:offset + c_val]]
                has_more = (not stream_exhausted) or (len(stream["valid_items"]) > offset + len(normalized))
                truncated_by_budget = bool(len(normalized) < c_val and not stream_exhausted and not error_msg)
        finally:
            _release_discover_stream(stream)
    else:
        # 注入 fetcher（单测/自定义源）：同样支持自动多页聚合，遇到空页或无新增条立即停（兼容静态单页 mock）
        max_sub_pages = 12
        for step in range(max_sub_pages):
            sp = p_val + step
            try:
                batch = discover_fetcher(
                    provider=prov,
                    media_type=mtype,
                    sort=sort_norm,
                    min_rating=min_r,
                    genre=g_val,
                    region=r_val,
                    year=y_val,
                    page=sp,
                    count=c_val,
                ) or []
            except Exception as exc:
                if sub_pages_fetched == 0:
                    error_msg = f"探索数据源暂不可用：{exc}"
                break
            sub_pages_fetched += 1
            if not batch:
                break
            raw_fetched += len(batch)
            new_in_batch = 0
            for entry in batch:
                item = _extract_media_item(entry, default_provider=prov, default_mtype=mtype)
                if item is None:
                    continue
                key = f"{item['media_type']}:{item['tmdb_id']}"
                if key in seen_raw:
                    continue
                seen_raw.add(key)
                new_in_batch += 1
                if min_r > 0 and (item["rating"] is None or float(item["rating"]) < min_r):
                    continue
                if _matches_excluded_genre(entry, item, excluded_tokens):
                    excluded_count += 1
                    continue
                if key not in seen_valid:
                    seen_valid.add(key)
                    valid_all.append(item)
            if len(valid_all) >= c_val or new_in_batch == 0:
                break
        normalized = valid_all[:c_val]

    with store.read() as db:
        queue_map: dict[tuple[str, str], str] = {}
        has_queue = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pt_batch_queue'"
        ).fetchone()
        if has_queue:
            for qr in db.execute("SELECT media_type, tmdb_id, status FROM pt_batch_queue").fetchall():
                queue_map[(str(qr["media_type"]), str(qr["tmdb_id"]))] = str(qr["status"] or "QUEUED")
        for item in normalized:
            in_lib = _ledger_has_work(db, item["media_type"], item["tmdb_id"])
            q_status = queue_map.get((item["media_type"], item["tmdb_id"]), "")
            item["in_library"] = in_lib
            item["in_queue"] = bool(q_status)
            item["queue_status"] = q_status

    checker = subscribe_checker or _default_subscribe_checker
    for item in normalized:
        if item["in_library"] or item["in_queue"]:
            item["subscribed"] = False
            continue
        try:
            item["subscribed"] = bool(checker(item["media_type"], item["tmdb_id"]))
        except Exception:
            item["subscribed"] = False

    return {
        "provider": prov,
        "media_type": mtype,
        "sort": sort_norm,
        "min_rating": min_r,
        "genre": g_val,
        "region": r_val,
        "year": y_val,
        "page": p_val,
        "count": c_val,
        "exclude_genres": excluded_tokens,
        "excluded_count": excluded_count,
        "raw_fetched": raw_fetched,
        "sub_pages_fetched": sub_pages_fetched,
        "exhausted": stream_exhausted,
        "has_more": has_more,
        "truncated_by_budget": truncated_by_budget,
        "total": len(normalized),
        "items": normalized,
        "error": error_msg,
        "real_115_writes": 0,
    }


def get_chart_import_status(store) -> dict[str, Any]:
    """返回各榜单最近导入状态、累计入队数与定时增量导入配置。"""
    cfg = pt_pipeline.load_pt_config(store)
    charts: dict[str, dict[str, Any]] = {}
    with store.read() as db:
        has_streams = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_streams'"
        ).fetchone()
        has_queue = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pt_batch_queue'"
        ).fetchone()
        for meta in CHART_SOURCES:
            key = meta["key"]
            last_info: dict[str, Any] = {}
            if has_streams:
                row = db.execute(
                    "SELECT cursor, updated_at FROM source_streams WHERE name=?",
                    (f"pt_chart_import:{key}",),
                ).fetchone()
                if row and row["cursor"]:
                    try:
                        parsed = json.loads(str(row["cursor"]))
                        if isinstance(parsed, dict):
                            last_info = parsed
                    except Exception:
                        last_info = {}
            queue_total = 0
            if has_queue:
                queue_total = int(
                    db.execute("SELECT COUNT(*) FROM pt_batch_queue WHERE source=?", (key,)).fetchone()[0]
                )
            charts[key] = {
                "key": key,
                "label": meta["label"],
                "media_type": meta["media_type"],
                "default_count": meta["default_count"],
                "enabled": key in (cfg.chart_auto_import_sources or []),
                "queue_total": queue_total,
                "last_imported_at": int(last_info.get("last_imported_at") or 0),
                "last_total_received": int(last_info.get("total_received") or 0),
                "last_imported": int(last_info.get("imported") or 0),
                "last_skipped_in_library": int(last_info.get("skipped_in_library") or 0),
                "last_skipped_subscribed": int(last_info.get("skipped_subscribed") or 0),
                "last_skipped_low_rating": int(last_info.get("skipped_low_rating") or 0),
                "last_skipped_excluded_genre": int(last_info.get("skipped_excluded_genre") or 0),
                "last_skipped_filter_mismatch": int(last_info.get("skipped_filter_mismatch") or 0),
                "last_skipped": (
                    int(last_info.get("skipped_in_library") or 0)
                    + int(last_info.get("skipped_subscribed") or 0)
                    + int(last_info.get("skipped_low_rating") or 0)
                    + int(last_info.get("skipped_excluded_genre") or 0)
                    + int(last_info.get("skipped_filter_mismatch") or 0)
                ),
                "last_duplicates": int(last_info.get("duplicates") or 0),
                "all_covered": bool(last_info.get("all_covered", False)),
            }
    return {
        "auto_enabled": bool(cfg.chart_auto_import_enabled),
        "interval_hours": int(cfg.chart_auto_import_interval_hours),
        "enabled_sources": list(cfg.chart_auto_import_sources or []),
        "filters": {
            "min_rating": float(cfg.chart_auto_import_min_rating or 0.0),
            "genre": str(cfg.chart_auto_import_genre or ""),
            "region": str(cfg.chart_auto_import_region or ""),
            "year": str(cfg.chart_auto_import_year or ""),
            "exclude_genres": list(cfg.chart_auto_import_exclude_genres or []),
        },
        "charts": charts,
        "real_115_writes": 0,
    }


def run_chart_auto_import_if_due(
    store,
    *,
    now: int | None = None,
    force: bool = False,
    douban_fetcher: Callable[[str, int, int], list[dict[str, Any]]] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """按配置周期与筛选条件对已启用榜单执行定时增量导入（自动过滤低分/排除类型/条件不符并跳过 115 已有与已订阅）。"""
    stamp = int(time() * 1000) if now is None else int(now)
    cfg = pt_pipeline.load_pt_config(store)
    if not force and not cfg.chart_auto_import_enabled:
        return {"status": "disabled", "ran": [], "total_imported": 0, "real_115_writes": 0}
    sources = [s for s in (cfg.chart_auto_import_sources or []) if s in VALID_CHART_SOURCE_KEYS]
    if not sources:
        return {"status": "no_sources", "ran": [], "total_imported": 0, "real_115_writes": 0}

    status_map = get_chart_import_status(store)["charts"]
    interval_ms = max(1, int(cfg.chart_auto_import_interval_hours or 24)) * 3600 * 1000
    chart_filters = {
        "min_rating": float(cfg.chart_auto_import_min_rating or 0.0),
        "genre": str(cfg.chart_auto_import_genre or ""),
        "region": str(cfg.chart_auto_import_region or ""),
        "year": str(cfg.chart_auto_import_year or ""),
        "exclude_genres": list(cfg.chart_auto_import_exclude_genres or []),
    }
    ran: list[dict[str, Any]] = []
    total_imported = 0

    for src in sources:
        info = status_map.get(src) or {}
        last_ts = int(info.get("last_imported_at") or 0)
        if not force and last_ts > 0 and (stamp - last_ts) < interval_ms:
            continue
        default_cnt = int(info.get("default_count") or (250 if src == "douban_top250" else 100))
        res = import_batch_items(
            store,
            source=src,
            page=1,
            count=default_cnt,
            douban_fetcher=douban_fetcher,
            subscribe_checker=subscribe_checker,
            chart_filters=chart_filters,
            now=stamp,
        )
        total_imported += int(res.get("imported") or 0)
        ran.append(res)

    return {
        "status": "ran" if ran else "not_due",
        "ran": ran,
        "total_imported": total_imported,
        "real_115_writes": 0,
    }


def get_backpressure_status(
    store,
    config: pt_pipeline.PtAutomationConfig | None = None,
    *,
    disk_free_fn: Callable[[], float] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """计算磁盘剩余保护、并发下载、在途任务与月度 PT 预算四项背压水位。"""
    cfg = config or pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    month_cutoff = stamp - 30 * 86400 * 1000
    reserve_cutoff = stamp - 24 * 3600 * 1000

    if disk_free_fn is not None:
        free_gb = float(disk_free_fn())
        disk_monitor_path = "custom"
    else:
        free_gb, disk_monitor_path = _default_disk_free_info(store)
    with store.read() as db:
        active_dl = int(
            db.execute(
                "SELECT COUNT(*) FROM pt_pipeline_tasks WHERE state='DOWNLOADING'"
            ).fetchone()[0]
        )
        # 在途任务与统一状态机对齐：计入活跃在途状态，排除已核验/已清理/保种终态
        pipeline_inflight = int(
            db.execute(
                """
                SELECT COUNT(*) FROM pt_pipeline_tasks
                WHERE state IN ('SUBSCRIBED', 'DOWNLOADING', 'UPLOADING', 'VERIFYING')
                   OR (state IN ('DOWNLOADED', 'TRANSFERRED') AND seeding_time_sec < 3600)
                """
            ).fetchone()[0]
        )
        # T11：已提交但尚未关联到下载流水线、未入库、未超过 24 小时租期的在途订阅预留额度
        has_ledger_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone() is not None
        if has_ledger_tbl:
            reserved_subscribes = int(
                db.execute(
                    """
                    SELECT COUNT(*) FROM pt_batch_queue q
                    WHERE q.status='SUBMITTED'
                      AND q.submitted_at > 0
                      AND q.submitted_at >= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM pt_pipeline_tasks pt
                          WHERE pt.tmdb_id <> '' AND pt.tmdb_id = q.tmdb_id AND pt.media_type = q.media_type
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM core_library_ledger l
                          WHERE l.tmdb_id <> '' AND l.tmdb_id = q.tmdb_id AND l.media_type = q.media_type
                      )
                    """,
                    (reserve_cutoff,),
                ).fetchone()[0]
            )
        else:
            reserved_subscribes = int(
                db.execute(
                    """
                    SELECT COUNT(*) FROM pt_batch_queue q
                    WHERE q.status='SUBMITTED'
                      AND q.submitted_at > 0
                      AND q.submitted_at >= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM pt_pipeline_tasks pt
                          WHERE pt.tmdb_id <> '' AND pt.tmdb_id = q.tmdb_id AND pt.media_type = q.media_type
                      )
                    """,
                    (reserve_cutoff,),
                ).fetchone()[0]
            )
        inflight = pipeline_inflight + reserved_subscribes
        effective_active_dl = active_dl + reserved_subscribes

        # T24：预算优先按近 30 天下载采样增量（download_samples JOIN pt_usage）统计，未知倍率单列；
        # 对无采样记录的新增任务按首次下载/创建时间兜底补充，避免保种刷新 updated_at 或重复计费。
        sample_known_row = db.execute(
            """
            SELECT COALESCE(SUM(u.estimated_bytes), 0) AS est,
                   COALESCE(SUM(u.estimated_remainder), 0) AS rem,
                   COUNT(*) AS cnt
            FROM download_samples s
            JOIN pt_usage u ON u.sample_id = s.id
            WHERE s.observed_at >= ? AND u.attribution = 'known'
            """,
            (month_cutoff,),
        ).fetchone()
        sample_known_bytes = (
            int(sample_known_row["est"] or 0) + int(sample_known_row["rem"] or 0) // 1_000_000
            if sample_known_row else 0
        )
        budget_sample_count = int(sample_known_row["cnt"] or 0) if sample_known_row else 0

        sample_unknown_bytes = int(
            db.execute(
                """
                SELECT COALESCE(SUM(u.counted_bytes), 0)
                FROM download_samples s
                JOIN pt_usage u ON u.sample_id = s.id
                WHERE s.observed_at >= ? AND (u.attribution <> 'known' OR u.multiplier_ppm IS NULL)
                """,
                (month_cutoff,),
            ).fetchone()[0]
        )
        fallback_task_bytes = int(
            db.execute(
                """
                SELECT COALESCE(SUM(pt.estimated_pt_bytes), 0)
                FROM pt_pipeline_tasks pt
                LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
                WHERE COALESCE(tt.added_at, pt.created_at) >= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM download_samples s WHERE s.task_id = pt.torrent_task_id
                  )
                """,
                (month_cutoff,),
            ).fetchone()[0]
        )
        monthly_bytes = sample_known_bytes + fallback_task_bytes
        queued_cnt = int(
            db.execute("SELECT COUNT(*) FROM pt_batch_queue WHERE status='QUEUED'").fetchone()[0]
        )

    monthly_gb = round(monthly_bytes / (1024 ** 3), 2)
    unknown_monthly_gb = round(sample_unknown_bytes / (1024 ** 3), 2)
    disk_ok = free_gb >= float(cfg.min_free_disk_gb)
    concurrency_ok = effective_active_dl < int(cfg.max_concurrent_downloads)
    inflight_ok = inflight < int(cfg.max_inflight_tasks)
    budget_limit = float(cfg.pt_monthly_budget_gb)
    budget_limit_bytes = int(round(budget_limit * (1024 ** 3))) if budget_limit > 0 else 0
    # S08：预算比较严格按原始字节，展示时再取整（剩余 1 MiB 不得因 round 误拦）
    budget_ok = (budget_limit <= 0) or (monthly_bytes < budget_limit_bytes)

    block_reasons: list[str] = []
    if not disk_ok:
        block_reasons.append(f"磁盘剩余 {free_gb:.1f}GB 低于保护阈值 {cfg.min_free_disk_gb:.1f}GB")
    if not concurrency_ok:
        block_reasons.append(f"并发下载/在途预留 {effective_active_dl} 已达上限 {cfg.max_concurrent_downloads}")
    if not inflight_ok:
        block_reasons.append(f"在途任务 {inflight}（含预留订阅 {reserved_subscribes}）已达上限 {cfg.max_inflight_tasks}")
    if not budget_ok:
        block_reasons.append(f"近30天 PT 消耗 {monthly_gb:.1f}GB 已达月度预算 {budget_limit:.1f}GB")

    return {
        "schedule_enabled": cfg.schedule_enabled,
        "schedule_paused": cfg.schedule_paused,
        "disk_free_gb": free_gb,
        "disk_monitor_path": disk_monitor_path,
        "min_free_disk_gb": float(cfg.min_free_disk_gb),
        "disk_ok": disk_ok,
        "active_downloads": effective_active_dl,
        "active_downloading_only": active_dl,
        "reserved_subscribes": reserved_subscribes,
        "max_concurrent_downloads": int(cfg.max_concurrent_downloads),
        "concurrency_ok": concurrency_ok,
        "inflight_tasks": inflight,
        "max_inflight_tasks": int(cfg.max_inflight_tasks),
        "inflight_ok": inflight_ok,
        "monthly_pt_usage_gb": monthly_gb,
        "unknown_monthly_pt_gb": unknown_monthly_gb,
        "budget_sample_count": budget_sample_count,
        "pt_monthly_budget_gb": budget_limit,
        "budget_ok": budget_ok,
        "queued_count": queued_cnt,
        "can_submit": len(block_reasons) == 0,
        "block_reasons": block_reasons,
    }


def run_scheduler_tick(
    store,
    *,
    disk_free_fn: Callable[[], float] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
    subscribe_adder: Callable[[dict[str, Any]], tuple[int | None, str]] | None = None,
    alert_fn: Callable[[str, str], None] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """执行一轮背压感知的分批订阅调度（默认关闭/暂停，开启后按水位安全提交）。"""
    cfg = pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    bp = get_backpressure_status(store, cfg, disk_free_fn=disk_free_fn, now=stamp)

    if not cfg.schedule_enabled or cfg.schedule_paused:
        return {
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "blocked": True,
            "reasons": ["自动调度未开启或已暂停"],
            "backpressure": bp,
            "items": [],
            "real_115_writes": 0,
        }

    if not bp["can_submit"]:
        if alert_fn is not None and (not bp["disk_ok"] or not bp["budget_ok"]):
            alert_fn("PT115 自动调度触发背压保护", "；".join(bp["block_reasons"]))
        return {
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "blocked": True,
            "reasons": bp["block_reasons"],
            "backpressure": bp,
            "items": [],
            "real_115_writes": 0,
        }

    slots = min(
        int(cfg.batch_submit_size),
        max(0, int(cfg.max_concurrent_downloads) - int(bp["active_downloads"])),
        max(0, int(cfg.max_inflight_tasks) - int(bp["inflight_tasks"])),
    )
    if slots <= 0:
        return {
            "submitted": 0, "skipped": 0, "failed": 0, "blocked": True,
            "reasons": ["无可用调度配额"], "backpressure": bp, "items": [], "real_115_writes": 0,
        }

    # 只恢复已经过期的短租约。恢复后仍必须重新执行去重检查。
    with store.write() as db:
        db.execute(
            """
            UPDATE pt_batch_queue
            SET status='QUEUED', claim_token='', claim_until=0, claim_error='', updated_at=?
            WHERE status='CLAIMED' AND claim_until>0 AND claim_until<=?
            """,
            (stamp, stamp),
        )

    with store.read() as db:
        candidates = [
            dict(r)
            for r in db.execute(
                """
                SELECT * FROM pt_batch_queue
                WHERE status='QUEUED'
                ORDER BY priority ASC, id ASC
                LIMIT ?
                """,
                (slots * 2,),
            ).fetchall()
        ]

    checker = subscribe_checker or _default_subscribe_checker
    adder = subscribe_adder or _default_subscribe_adder
    submitted = 0
    skipped = 0
    failed = 0
    results: list[dict[str, Any]] = []

    for item in candidates:
        if submitted >= slots:
            break
        claim_token = uuid.uuid4().hex
        claim_until = stamp + 5 * 60 * 1000
        with store.write() as db:
            claimed = db.execute(
                """
                UPDATE pt_batch_queue
                SET status='CLAIMED', claim_token=?, claim_until=?, claim_error='', updated_at=?
                WHERE id=? AND status='QUEUED'
                """,
                (claim_token, claim_until, stamp, item["id"]),
            ).rowcount
        if claimed != 1:
            continue
        with store.read() as db:
            in_lib = _ledger_has_work(db, item["media_type"], item["tmdb_id"])
        try:
            subscribed = checker(item["media_type"], item["tmdb_id"])
        except ValueError as exc:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='FAILED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error=?, updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (str(exc)[:300], str(exc)[:300], stamp, item["id"], claim_token),
                )
            failed += 1
            results.append({"id": item["id"], "title": item["title"], "status": "FAILED", "reason": str(exc)})
            continue
        except Exception as exc:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='QUEUED', claim_token='', claim_until=0,
                        claim_error=?, updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (f"MoviePilot 去重查询失败: {type(exc).__name__}", stamp, item["id"], claim_token),
                )
            return {
                "submitted": submitted,
                "skipped": skipped,
                "failed": failed,
                "blocked": True,
                "reasons": [f"MoviePilot 去重查询失败: {type(exc).__name__}"],
                "backpressure": bp,
                "items": results,
                "real_115_writes": 0,
            }
        if in_lib or subscribed:
            reason = "已在 115 资源库账本中" if in_lib else "已在 MoviePilot 订阅列表中"
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='SKIPPED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (reason, stamp, item["id"], claim_token),
                )
            skipped += 1
            results.append({"id": item["id"], "title": item["title"], "status": "SKIPPED", "reason": reason})
            continue

        item_payload = dict(item)
        if cfg.site_whitelist:
            item_payload["site_whitelist"] = list(cfg.site_whitelist)
        sub_id, msg = adder(item_payload)
        if sub_id is not None:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='SUBMITTED', subscribe_id=?, submitted_at=?, skip_reason='',
                        claim_token='', claim_until=0, claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (sub_id, stamp, stamp, item["id"], claim_token),
                )
            submitted += 1
            results.append({"id": item["id"], "title": item["title"], "status": "SUBMITTED", "subscribe_id": sub_id})
        else:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='FAILED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (msg[:300] or "提交订阅失败", stamp, item["id"], claim_token),
                )
            failed += 1
            results.append({"id": item["id"], "title": item["title"], "status": "FAILED", "reason": msg})
            if alert_fn is not None:
                alert_fn("PT115 片单提交订阅失败", f"{item['title']}: {msg}")

    return {
        "submitted": submitted,
        "skipped": skipped,
        "failed": failed,
        "blocked": False,
        "reasons": [],
        "backpressure": get_backpressure_status(store, cfg, disk_free_fn=disk_free_fn, now=stamp),
        "items": results,
        "real_115_writes": 0,
    }


def retry_failed_queue_items(
    store,
    *,
    subscribe_checker: Callable[[str, str], bool] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """重试失败队列前先与 115 资源库账本和 MP 当前订阅去重：已入库/已订阅直接标 SKIPPED，仅未覆盖项回到 QUEUED。"""
    stamp = int(time() * 1000) if now is None else int(now)
    checker = subscribe_checker or _default_subscribe_checker
    with store.read() as db:
        failed_rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_batch_queue WHERE status='FAILED' ORDER BY id ASC"
            ).fetchall()
        ]
    requeued = 0
    skipped_lib = 0
    skipped_sub = 0
    for item in failed_rows:
        mtype = str(item.get("media_type") or "movie")
        tmdb_id = str(item.get("tmdb_id") or "").strip()
        with store.read() as db:
            in_lib = _ledger_has_work(db, mtype, tmdb_id)
        if in_lib:
            with store.write() as db:
                db.execute(
                    "UPDATE pt_batch_queue SET status='SKIPPED', skip_reason='已在 115 资源库账本中', updated_at=? WHERE id=?",
                    (stamp, item["id"]),
                )
            skipped_lib += 1
            continue
        if checker(mtype, tmdb_id):
            with store.write() as db:
                db.execute(
                    "UPDATE pt_batch_queue SET status='SKIPPED', skip_reason='已在 MoviePilot 订阅列表中', updated_at=? WHERE id=?",
                    (stamp, item["id"]),
                )
            skipped_sub += 1
            continue
        with store.write() as db:
            db.execute(
                "UPDATE pt_batch_queue SET status='QUEUED', skip_reason='', claim_token='', claim_until=0, claim_error='', updated_at=? WHERE id=?",
                (stamp, item["id"]),
            )
        requeued += 1
    return {
        "total_failed": len(failed_rows),
        "requeued": requeued,
        "skipped_in_library": skipped_lib,
        "skipped_subscribed": skipped_sub,
        "real_115_writes": 0,
    }


def toggle_scheduler(store, *, enabled: bool | None = None, paused: bool | None = None) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if enabled is not None:
        patch["schedule_enabled"] = bool(enabled)
    if paused is not None:
        patch["schedule_paused"] = bool(paused)
    saved = pt_pipeline.save_pt_config(store, patch)
    return {
        "schedule_enabled": saved.schedule_enabled,
        "schedule_paused": saved.schedule_paused,
        "real_115_writes": 0,
    }


def list_batch_queue(
    store,
    *,
    status: str = "",
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    with store.read() as db:
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_batch_queue ORDER BY priority ASC, id DESC"
            ).fetchall()
        ]
    counts: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "QUEUED")
        counts[st] = counts.get(st, 0) + 1
    st_filter = str(status or "").strip().upper()
    filtered = [r for r in rows if not st_filter or str(r.get("status") or "").upper() == st_filter]
    total = len(filtered)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "status_counts": counts,
        "items": filtered[start:start + page_size],
        "backpressure": get_backpressure_status(store),
        "chart_status": get_chart_import_status(store),
        "real_115_writes": 0,
    }


def remove_batch_item(store, item_id: int) -> dict[str, Any]:
    with store.write() as db:
        cur = db.execute("DELETE FROM pt_batch_queue WHERE id=?", (int(item_id),))
        removed = cur.rowcount
    return {"removed": removed > 0, "id": int(item_id), "real_115_writes": 0}
