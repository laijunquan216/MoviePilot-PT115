"""MoviePilot V3 原生能力薄适配层（识别 / 优先级规则组 / 分类重命名 / 二次刮削）。

严格遵循最大复用原则：
- 宿主运行时直接调用 MP 原生 MediaChain / FilterModule / TransferChain / RuleHelper / classify_media；
- 离线测试通过构造参数注入轻量替身，确保零网络、零外部依赖即可完整验证核心逻辑。
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
from typing import Callable

_LEADING_RATING_RE = re.compile(
    r"^\s*(?:豆瓣\s*)?(?:[\(\（\[\【]\s*\d+(?:\.\d+)?\s*(?:分)?\s*[\)\）\]\】]|\d+\.\d+\s*分)\s*"
)
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]|【[^】]*】")
_SIZE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?\s*(?:GB|MB|TB|GiB|MiB)(?![A-Za-z0-9])", re.IGNORECASE)
_EN_TITLE_YEAR_RE = re.compile(r"([A-Za-z][A-Za-z0-9'&\-\.\s]{1,80}?)[.\s_\-\(\（]+((?:19|20)\d{2})(?![0-9])")
_ANY_TITLE_YEAR_RE = re.compile(r"([^\[\]【】\(\)（）]{1,80}?)[.\s_\-\(\（]+((?:19|20)\d{2})(?![0-9])")


def _clean_media_noise(text: str) -> str:
    cleaned = str(text or "").strip()
    while True:
        updated = _LEADING_RATING_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _BRACKET_TAG_RE.sub(" ", cleaned)
    cleaned = _SIZE_TOKEN_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[._]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.")
    return cleaned


def build_fallback_recognize_candidates(cloud_path: str) -> list[str]:
    """当 MP 原生首次识别失败时，清洗评分前缀/方括号标签并提取英文片名+年份作为二次兜底候选。"""
    p = PurePosixPath(str(cloud_path or ""))
    stem = p.stem
    suffix = p.suffix
    parent_name = p.parent.name if p.parent and p.parent.name not in ("", "/") else ""
    candidates: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in candidates:
            candidates.append(v)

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


def _pack_recognition(meta, mediainfo) -> dict:
    raw_type = getattr(getattr(mediainfo, "type", None), "value", None) or str(getattr(mediainfo, "type", ""))
    media_type = "tv" if "剧" in raw_type or raw_type.lower() == "tv" else "movie"
    orig_lang = str(
        getattr(mediainfo, "original_language", None)
        or (getattr(mediainfo, "tmdb_info", None) or {}).get("original_language", "")
        or ""
    ).strip().lower()
    return {
        "media_type": media_type,
        "tmdb_id": str(mediainfo.tmdb_id),
        "title": str(getattr(mediainfo, "title", "") or getattr(meta, "name", "")),
        "year": int(mediainfo.year) if str(getattr(mediainfo, "year", "")).isdigit() else None,
        "season": getattr(meta, "begin_season", None) if media_type == "tv" else None,
        "episode": getattr(meta, "begin_episode", None) if media_type == "tv" else None,
        "category": str(getattr(mediainfo, "category", "") or ""),
        "original_language": orig_lang,
        "meta": meta,
        "mediainfo": mediainfo,
    }


def _default_recognize(cloud_path: str) -> dict | None:
    try:
        from app.chain.media import MediaChain
        from app.sdk.media import MetaInfo, MetaInfoPath

        chain = MediaChain()
        meta = MetaInfoPath(Path(cloud_path))
        mediainfo = chain.recognize_media(meta=meta)
        if mediainfo and getattr(mediainfo, "tmdb_id", None):
            return _pack_recognition(meta, mediainfo)

        # 二次兜底识别：清洗评分前缀、方括号标签或提取英文片名+年份二次调用 MediaChain.recognize_media
        for cand in build_fallback_recognize_candidates(cloud_path):
            fb_meta = MetaInfo(title=cand)
            if getattr(fb_meta, "begin_season", None) is None and getattr(meta, "begin_season", None) is not None:
                fb_meta.begin_season = meta.begin_season
            if getattr(fb_meta, "begin_episode", None) is None and getattr(meta, "begin_episode", None) is not None:
                fb_meta.begin_episode = meta.begin_episode
            fb_info = chain.recognize_media(meta=fb_meta)
            if fb_info and getattr(fb_info, "tmdb_id", None):
                return _pack_recognition(fb_meta, fb_info)
        return None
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


def _default_recommend_target(cloud_path: str, recognition: dict, *, library_root: str) -> dict:
    ext = PurePosixPath(cloud_path).suffix
    title = str(recognition.get("title") or PurePosixPath(cloud_path).stem)
    year = recognition.get("year")
    media_type = recognition.get("media_type") or "movie"
    category = str(recognition.get("category") or ("电影" if media_type == "movie" else "电视剧")).strip("/")
    rel_name = ""

    meta = recognition.get("meta")
    mediainfo = recognition.get("mediainfo")
    if meta is not None and mediainfo is not None:
        try:
            from app.chain.transfer import TransferChain
            from app.sdk.classification import classify_media

            classified = classify_media(mediainfo)
            if getattr(classified, "category", None):
                category = str(classified.category).strip("/")
            recommended = TransferChain().recommend_name(meta=meta, mediainfo=classified)
            if recommended:
                rel_name = str(recommended).lstrip("/")
        except Exception:
            rel_name = ""

    if not rel_name:
        base = f"{title} ({year})" if year else title
        if media_type == "tv" and recognition.get("season") is not None and recognition.get("episode") is not None:
            s = int(recognition["season"])
            e = int(recognition["episode"])
            rel_name = f"{base}/Season {s}/{title} - S{s:02d}E{e:02d}{ext}"
        else:
            rel_name = f"{base}/{base}{ext}"

    root = library_root.rstrip("/")
    target_path = f"{root}/{category}/{rel_name}" if category else f"{root}/{rel_name}"
    return {
        "category": category,
        "relative_path": f"{category}/{rel_name}" if category else rel_name,
        "target_path": target_path,
        "filename": PurePosixPath(rel_name).name,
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

        path = Path(local_strm_path)
        item = FileItem(
            storage="local",
            type="file",
            path=str(path),
            name=path.name,
            basename=path.stem,
            extension=path.suffix.lstrip("."),
        )
        res = scraper.scrape_metadata(
            fileitem=item,
            meta=recognition.get("meta"),
            mediainfo=recognition.get("mediainfo"),
            overwrite=False,
        )
        if isinstance(res, tuple) and res and res[0] is False:
            return {
                "scraped": False,
                "engine": "mp_native",
                "path": str(path),
                "error": str(res[1] if len(res) > 1 else "scrape_returned_false"),
            }
        return {"scraped": True, "engine": "mp_native", "path": str(path)}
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

    def recommend_target(self, cloud_path: str, recognition: dict, *, library_root: str) -> dict:
        return self._target_fn(cloud_path, recognition, library_root=library_root)

    def scrape_strm(self, local_strm_path: str, recognition: dict) -> dict:
        return self._scrape_fn(local_strm_path, recognition)
