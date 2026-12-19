"""MoviePilot V3 原生能力薄适配层（识别 / 优先级规则组 / 分类重命名 / 二次刮削）。

严格遵循最大复用原则：
- 宿主运行时直接调用 MP 原生 MediaChain / FilterModule / TransferChain / RuleHelper / classify_media；
- 离线测试通过构造参数注入轻量替身，确保零网络、零外部依赖即可完整验证核心逻辑。
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Callable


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


def _default_recognize(cloud_path: str) -> dict | None:
    try:
        from app.chain.media import MediaChain
        from app.sdk.media import MetaInfoPath

        meta = MetaInfoPath(Path(cloud_path))
        mediainfo = MediaChain().recognize_media(meta=meta)
        if not mediainfo or not getattr(mediainfo, "tmdb_id", None):
            return None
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
        return self._recognize_fn(cloud_path)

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
