"""封存快照逐文件识别。只解析路径和已提供的证据，不打开路径或请求云端。"""
from copy import copy
from io import BytesIO
from hashlib import sha256
from time import time
from types import SimpleNamespace
from typing import NamedTuple
from collections.abc import Callable, Iterable
from datetime import date as calendar_date
import json
import unicodedata
from uuid import uuid4
import re
from pathlib import Path

from . import package_classification
from . import package_nfo as nfo
from . import package_snapshot as snapshot
from . import package_quality as quality
from .package_titles import clues
from .package_identity import Candidate, compare, rank_search, title_key

RULES = 12
PAGE = 50


def parse_path(path: Path):
    from app.sdk.media import MetaInfoPath
    return MetaInfoPath(path)


def public_settings(config: dict | None) -> tuple[bool, str]:
    raw = config or {}
    enabled = raw.get("package_tmdb_enabled", False)
    names = raw.get("package_tmdb_titles", "")
    if type(enabled) is not bool or not isinstance(names, str) or len(names) > 16000:
        raise ValueError("公开查询配置无效")
    for title in names.splitlines():
        if title and (not re.fullmatch(r"[A-Za-z0-9一-鿿][A-Za-z0-9一-鿿 '’·:：-]{0,79}", title)
                      or not re.search(r"[A-Za-z一-鿿]", title)
                      or re.search(r"(?i)^(?:[a-z]|https?|file|ftp|data|javascript)[:：]|[:：]{2}", title)
                      or re.search(r"(?i)^(?:user(?:name)?|admin|account|auth|bearer|key|login|pwd|api key) *[:：]", title)
                      or re.search(r"(?i)passkey|password|token|cookie|secret|apikey|private|"
                                   r"账号|密码|私人|私密|[0-9]{7}|[a-z0-9]{24}|"
                                   r"1080p|2160p|bluray|web-?dl|s\d+e\d+", title)):
            raise ValueError("白名单仅允许公开片名，每行一项，禁止路径、隐私或发布信息")
    return enabled, names


class VerifiedFallback(NamedTuple):
    row: object
    folder: dict
    classified: object
    facts: dict


class PublicLookup:
    """仅复用唯一详情与完整季清单，不缓存单集结论。"""
    def __init__(self, names: str, check: Callable, *, retry_without_year: bool = False):
        self.native_cache = None
        self.prior_works = frozenset()
        self.previous_page = None
        self.retry_without_year = retry_without_year
        self.names = frozenset(public_settings({"package_tmdb_titles": names})[1].splitlines()) - {""}
        # 仅做全半角对应，发送时始终取白名单中的原文。
        self.spellings = {}
        for name in sorted(self.names):
            self.spellings.setdefault(unicodedata.normalize("NFKC", name), name)
        self.check = check
        self.cache = {}
        self.details = {}
        self.scope = None
        self.persisted = {}
        self.checked = {}
        self.expired = set()
        self.seasons = {}
        self.groups = {}
        self.stats = dict(search=0, detail=0, confirmed=0, reused=0, skipped=0,
                          empty=0, ambiguous=0, failed=0, season_hits=0,
                          series_hits=0, episode_checks=0, episode_misses=0, file_hits=0, invalidated=0)

    def resume_native(self, works: dict) -> None:
        self.native_cache = works.copy()
        self.prior_works = frozenset(works)

    def restore(self, db, task: int, version: int) -> None:
        self.persisted.clear()
        self.expired.clear()
        self.checked.clear()
        self.cache.clear()
        self.details.clear()
        self.seasons.clear()
        self.groups.clear()
        self.scope = sha256(json.dumps([RULES, version, sorted(self.names)]).encode()).hexdigest()
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_series_evidence'").fetchone():
            return
        for title, year, season, stamp, payload in db.execute(
                "SELECT title,year,season,checked,payload FROM pkg_series_evidence "
                "WHERE snapshot_id=? AND scope=?", (task, self.scope)):
            key = title, year, season
            try:
                work = json.loads(payload)
                episodes = work["numbers"]
                aliases = {title_key(work[field]) for field in ("title", "original_title", "en_title")}
                valid = (title in self.names and title_key(title) in aliases and work["title"]
                         and work["year"] == year and 0 <= time() - stamp < 86400
                         and re.fullmatch(r"[1-9][0-9]{0,9}", work["media_id"])
                         and isinstance(episodes, list) and episodes and episodes == sorted(set(episodes))
                         and all(type(n) is int and 1 <= n <= 9999 for n in episodes))
            except (TypeError, ValueError, KeyError):
                valid = False
            if valid:
                self.persisted[key] = work
            else:
                self.stats["invalidated"] += 1
                self.expired.add(key)

    def save(self, db, task: int) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS pkg_series_evidence(
            snapshot_id INTEGER NOT NULL REFERENCES pkg_snapshot(id),
            scope TEXT NOT NULL, title TEXT NOT NULL, year INTEGER NOT NULL, season INTEGER NOT NULL,
            checked INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(snapshot_id,title,year,season))""")
        db.execute("DELETE FROM pkg_series_evidence WHERE snapshot_id=? AND scope<>?", (task, self.scope))
        db.executemany("DELETE FROM pkg_series_evidence WHERE snapshot_id=? AND title=? AND year=? AND season=?",
                       [(task, *key) for key in self.expired])
        db.executemany("INSERT OR REPLACE INTO pkg_series_evidence VALUES(?,?,?,?,?,?,?)",
                       [(task, self.scope, *key, int(time()), json.dumps(value))
                        for key, value in self.checked.items()])

    def remember(self, parsed: dict, row) -> None:
        season = parsed["season"]
        key = parsed["file_title"], parsed["year"], season
        numbers = self.seasons.get((tmdb(row), season))
        if (not numbers or key in self.persisted or not parsed["year"] or parsed.get("group_year")
                or parsed.get("tmdb_id") not in (None, tmdb(row)) or not parsed["episode"]
                or parsed["episode"] not in numbers or not parsed["path_clues"]["seasons"]
                or not parsed["path_clues"]["episodes"]):
            return
        self.checked[key] = dict(classification_facts=self.details.get(("tv", tmdb(row)), {}),
                                 media_id=tmdb(row), title=row.title, year=number(row.year),
                                 original_title=getattr(row, "original_title", None),
                                 en_title=getattr(row, "en_title", None), numbers=sorted(numbers))

    def prepare(self, paths: Iterable[Path]) -> None:
        """只用文件自身的片名和编号收集年份及外部身份，不从目录传播身份。"""
        for path in paths:
            fields = clues(Path(path.name))
            title = self.file_title(fields)
            if not title or not fields["episodes"] or not fields["seasons"]:
                continue
            group = self.groups.setdefault(title, {k: set() for k in ("years", "tmdb_ids", "imdb_ids")})
            for field in group:
                group[field].update(fields[field])

    def approved_titles(self, titles: Iterable[str | None]) -> list[str]:
        names = []
        values = tuple(titles)
        for value in values:
            if not isinstance(value, str):
                continue
            name = value if value in self.names else self.spellings.get(unicodedata.normalize("NFKC", value))
            if name and name not in names:
                names.append(name)
        if self.retry_without_year:
            # 只从已授权原文补齐标点变体，保留所有系列编号。
            keys = {title_key(v) for v in values if isinstance(v, str)} - {""}
            names.extend(n for n in sorted(self.names) if n not in names and title_key(n) in keys)
        return names

    def file_title(self, fields: dict) -> str | None:
        names = self.approved_titles(fields[k] for k in ("cn_name", "original_title", "en_name"))
        return names[0] if names else None

    def verify(self, row, season: int, episodes: list[int]) -> bool | None:
        """每次复用季清单仍逐个核对集号。"""
        key = tmdb(row), season
        if key in self.seasons:
            self.stats["season_hits"] += 1
        else:
            if self.stats["failed"] or self.stats["detail"] >= 10:
                self.stats["skipped"] += 1
                return None
            try:
                from app.sdk.chain import ChainBase
                self.check()
                self.stats["detail"] += 1
                detail = ChainBase().tmdb_info(tmdbid=int(key[0]), mtype=row.type, season=season)
                if number(detail.get("season_number")) != season or not detail.get("episodes"):
                    raise ValueError
                numbers = set()
                for item in detail["episodes"]:
                    n = number(item.get("episode_number"))
                    if (not n or n in numbers or number(item.get("season_number")) != season
                            or str(item.get("show_id")) != key[0]):
                        raise ValueError
                    numbers.add(n)
                self.seasons[key] = numbers
            except Exception:
                self.stats["failed"] += 1
                return None
        missing = set(episodes) - self.seasons[key]
        self.stats["episode_checks"] += len(episodes)
        self.stats["episode_misses"] += len(missing)
        return not missing

    def sync_manual(self, path: Path, manual: dict) -> str:
        """只核对管理员显式选中的纠错。手填编号不作为详情请求入口。"""
        title = manual["title"]
        if title not in self.names:
            self.stats["skipped"] += 1
            return "unapproved"
        try:
            meta = parse_path(path)
            query = SimpleNamespace(type=meta.type, name=title)
            rows = self(query, dict(manual, file_title=title))
            if not rows:
                return "pending"
            matches = [row for row in rows if tmdb(row) == manual["tmdb_id"]
                       and number(row.year) == manual["year"] and kind(row) == manual["media_type"]]
            if len(matches) != 1:
                return "conflict"
            if manual["media_type"] == "tv":
                found = self.verify(matches[0], manual["season"], [manual["episode"]])
                if found is not True:
                    return "pending" if found is None else "conflict"
            return "verified"
        except Exception:
            self.stats["failed"] += 1
            return "pending"

    def native(self, meta, parsed: dict, key: tuple) -> list | None:
        """仅原生未命中时返回 None，允许候选补证。"""
        title, year, _, _ = key
        self.check()
        try:
            from app.sdk.chain import ChainBase
            from app.sdk.config import settings
            from app.sdk.media import MetaBase, normalize_media_source
            source = normalize_media_source("themoviedb")
            if settings.MEDIA_RECOGNIZE_SHARE is not False or source.name != "TMDB":
                raise PermissionError
            if title not in self.names:
                raise PermissionError
            if key in self.native_cache:
                cached = self.native_cache[key]
                if isinstance(cached, VerifiedFallback):
                    # 仅复用经详情核对的唯一候选，原生识别仍为未命中。
                    parsed.update(cached.folder, fallback_status="page_hit" if key in self.prior_works else "cache_hit")
                    self.classified = cached.classified
                    self.details[kind(cached.row), tmdb(cached.row)] = cached.facts
                    self.stats["reused"] += 1
                    return [cached.row]
                row, folder, classified = cached
                parsed["mp_cache_hit"] = 1
                parsed["mp_page_hit"] = int(key in self.prior_works)
                self.stats["reused"] += 1
            else:
                query = MetaBase(title)
                query.name, query.type = title, meta.type
                query.title = title
                query.year = str(year) if year else None
                self.stats["search"] += 1
                row = ChainBase().recognize_media(meta=query, media_source=source, cache=True)
                if row is None:
                    return None
                hit = getattr(row, "recognize_cache_hit", None)
                parsed["mp_host_cache_hit"] = hit if type(hit) is bool else None
                folder, classified = native_folder(row)
            mid, typ = tmdb(row), kind(row)
            if not typ or not re.fullmatch(r"[1-9][0-9]{0,9}", mid or ""):
                raise ValueError
            parsed.update(mp_status="matched", mp_tmdb_id=mid, mp_type=typ,
                          mp_title=row.title, mp_year=number(row.year), **folder)
            if not row.title or not number(row.year):
                return []
            self.details[typ, mid] = package_classification.facts(vars(row))
            self.stats["confirmed"] += 1
            self.native_cache[key] = row, folder, classified
            self.classified = classified
            return [row]
        except Exception as exc:
            self.stats["failed"] += 1
            parsed.update(mp_status="error", mp_error="recognize_media." + type(exc).__name__)
            return []

    def __call__(self, meta, parsed: dict) -> list:
        titles = (parsed["title"], meta.name, parsed.get("cn_name"), parsed.get("original_title"),
                  parsed.get("en_name"))
        if self.native_cache is not None:
            titles = (meta.name, parsed["title"], *titles[2:])
        approved = self.approved_titles(titles)
        title = approved[0] if approved else None
        year = parsed["year"]
        expected = parsed["media_type"]
        if expected == "tv":
            title = parsed.get("file_title")
            group = self.groups.get(title, {})
            inconsistent = any(parsed.get(key) and group.get(field) and parsed[key] not in group[field]
                               for key, field in (("year", "years"), ("tmdb_id", "tmdb_ids"),
                                                  ("imdb_id", "imdb_ids")))
            if inconsistent or any(len(values) > 1 for values in group.values()):
                parsed["group_conflict"] = True
                self.stats["skipped"] += 1
                return []
            years = group.get("years", set())
            if years and year is None:
                year = next(iter(years))
                parsed["group_year"] = year
        unknown = getattr(meta.type, "name", None) == "UNKNOWN"
        if (not title or title not in self.names or (not unknown and (not kind(meta) or kind(meta) != expected))
                or (year is not None and not 1800 <= year <= 2100)):
            self.stats["skipped"] += 1
            return []
        key = (title, year, kind(meta), expected)
        if key in self.cache:
            self.stats["reused"] += 1
            return self.cache[key]
        year_retry = False
        if self.native_cache is not None:
            if self.stats["failed"] or (key not in self.native_cache and self.stats["search"] >= 10):
                self.stats["skipped"] += 1
                parsed.update(mp_status="error", mp_error="request_guard")
                return []
            direct = self.native(meta, parsed, key)
            if direct is not None:
                year_retry = (len(direct) == 1 and parsed.get("mp_type") == "movie"
                              and (expected == "movie" or (expected is None and unknown))
                              and year and parsed.get("path_clues", {}).get("years") == [year]
                              and parsed["mp_year"] != year and title_key(title) in {
                                  title_key(getattr(direct[0], k, None))
                                  for k in ("title", "original_title", "en_title")})
                if not year_retry:
                    return direct
                # 保留原生身份和缓存，补证不能继承错误年份的分类。
                parsed.pop("mp_folder", None)
                parsed.pop("category_error", None)
                parsed["fallback_status"] = "year_conflict"
                expected = "movie"
                key = (*key, "year", tuple(approved))
                if key in self.native_cache:
                    cached = self.native_cache[key]
                    parsed.update(cached.folder, fallback_status="year_cache_hit")
                    self.classified = cached.classified
                    self.details[kind(cached.row), tmdb(cached.row)] = cached.facts
                    return [cached.row]
        stored = self.persisted.get((title, year, parsed.get("season"))) if expected == "tv" else None
        if self.native_cache is None and stored and kind(meta) == "tv" and not parsed.get("group_year"):
            from app.sdk.media import normalize_media_source
            source = normalize_media_source("themoviedb")
            if getattr(source, "name", None) != "TMDB":
                raise ValueError
            row = SimpleNamespace(type=meta.type, media_source=source, **{
                k: stored[k] for k in ("media_id", "title", "year", "original_title", "en_title")})
            self.details["tv", tmdb(row)] = stored.get("classification_facts", {})
            self.seasons[tmdb(row), parsed["season"]] = set(stored["numbers"])
            self.stats["series_hits"] += 1
            self.stats["reused"] += 1
            return [row]
        if self.stats["failed"] or self.stats["search"] >= 10:
            self.stats["skipped"] += 1
            return []
        try:
            from app.sdk.chain import ChainBase
            from app.sdk.media import MetaBase, normalize_media_source
            source = normalize_media_source("themoviedb")
            if getattr(source, "name", None) != "TMDB":
                raise ValueError
            attempts = [(title, year)]
            if year_retry:
                # 外文搜索的结果可能只提供本地译名。限定同一年和同一类型，
                # 仅在首选名称未命中时尝试由同一资源解析且已获准的别名。
                attempts.extend((name, year) for name in approved[1:])
            elif expected != "tv":
                attempts.extend((name, year) for name in approved[1:])
                if year and (self.retry_without_year or len(approved) > 1 or parsed.get("tmdb_id")):
                    attempts.extend((n, None) for n in (approved if self.retry_without_year else [title]))
            chain = ChainBase()
            matches = []
            for name, date_hint in attempts:
                if self.stats["search"] >= 10:
                    self.stats["skipped"] += 1
                    return []
                query = MetaBase(name)
                query.name = name
                query.year = str(date_hint) if date_hint else None
                query.type = direct[0].type if year_retry else meta.type
                self.check()
                self.stats["search"] += 1
                rows = chain.search_medias(meta=query, media_source=source)
                if not rows:
                    self.stats["empty"] += 1
                    continue
                for row in rows:
                    aliases = {title_key(getattr(row, field, None))
                               for field in ("title", "original_title", "en_title")}
                    if (kind(row) and (not expected or kind(row) == expected)
                            and row.title and title_key(name) in aliases
                            and (not date_hint or number(row.year) == date_hint)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", tmdb(row) or "")):
                        matches.append(row)
                if matches:
                    break
            if not matches and not rows:
                return []
            # 不截断集合后判唯一。重复身份、超预算或部分详情失败均放弃整组。
            keys = {(kind(row), tmdb(row)) for row in matches}
            if not matches or len(keys) != len(matches) or len(matches) + self.stats["detail"] > 10:
                self.stats["ambiguous"] += 1
                return []
            for row in matches:
                self.check()
                fetch = chain.tmdb_info
                self.stats["detail"] += 1
                detail = fetch(tmdbid=int(tmdb(row)), mtype=row.type)
                tv = kind(row) == "tv"
                date = detail.get("first_air_date" if tv else "release_date") if detail else None
                if (not date or str(detail.get("id")) != tmdb(row)
                        or detail.get("media_type") != row.type
                        or detail.get("name" if tv else "title") != row.title
                        or not number(row.year) or calendar_date.fromisoformat(date).year != number(row.year)):
                    raise ValueError
                self.details[kind(row), tmdb(row)] = package_classification.facts(detail)
                self.stats["confirmed"] += 1
            if len(matches) > 1:
                self.stats["ambiguous"] += 1
                return [] if year_retry else matches
            # 别名和无年份回退依赖当前文件的额外证据，不按首选词传播。
            if year_retry or (name, date_hint) == (title, year):
                if self.native_cache is None:
                    self.cache[key] = matches
                else:
                    row = matches[0]
                    folder, self.classified = native_folder(row)
                    parsed.update(folder, fallback_status="year_verified" if year_retry else "verified")
                    if not folder.get("category_error"):
                        self.native_cache[key] = VerifiedFallback(
                            row, folder, self.classified, self.details[kind(row), tmdb(row)])
            return matches
        except Exception as exc:
            self.stats["failed"] += 1
            if self.native_cache is not None:
                parsed["fallback_error"] = "candidate_lookup." + type(exc).__name__
            return []


def native_folder(info) -> tuple[dict, object]:
    """使用隔离模拟根，不读取实际媒体库。"""
    stage = "classify_media"
    try:
        from app.sdk.classification import classify_media
        classified = classify_media(info)
        if (kind(classified), tmdb(classified), classified.title, classified.year) != (
                kind(info), tmdb(info), info.title, info.year):
            raise ValueError
        stage = "build_media_library_path"
        from app.application.directory import build_media_library_path
        from app.schemas.system import TransferDirectoryConf
        directory = TransferDirectoryConf(library_path="/影视资源", library_type_folder=True,
                                          library_category_folder=True)
        folder = build_media_library_path(directory, classified)
        relative = folder.relative_to(directory.library_path)
        return dict(mp_folder=relative.as_posix() if len(relative.parts) > 1 else ""), classified
    except Exception as exc:
        return dict(mp_folder="", category_error=stage + "." + type(exc).__name__), info


def native_name(info, suffix: str, parsed: dict) -> dict:
    try:
        from app.sdk.media import MetaBase
        from app.modules.filemanager.module import FileManagerModule
        # 在命名副本中处理标题，保留原始识别及分类结果，模板输出仍完整校验。
        title = unicodedata.normalize("NFKC", info.title)
        if re.match(r"^\s*[A-Za-z]:", title) or re.search(r"[/\\]", title) or title.strip() in (".", ".."):
            return dict(mp_name="", naming_error="标准标题含路径或驱动器前缀")
        if ":" in title:
            info = copy(info)
            info.title = re.sub(r"\s*[:：]\s*", " - ", info.title)
        clean = MetaBase(info.title)
        clean.name, clean.title, clean.type = info.title, info.title + suffix, info.type
        clean.year = str(info.year)
        clean.begin_season, clean.begin_episode = parsed["season"], parsed["episode"]
        heights = parsed["mp_quality"].get("height", [])
        if len(heights) == 1:
            clean.resource_pix = f"{heights[0]}p"
        name = FileManagerModule.recommend_name(clean, info) or ""
        return dict(mp_name=name)
    except Exception as exc:
        return dict(mp_name="", naming_error="recommend_name." + type(exc).__name__)


def kind(meta) -> str | None:
    return {"MOVIE": "movie", "TV": "tv"}.get(getattr(meta.type, "name", None))


def tmdb(meta) -> str | None:
    if getattr(meta.media_source, "name", None) == "TMDB" and meta.media_id:
        return str(meta.media_id)
    return None


def number(value) -> int | None:
    return int(value) if re.fullmatch(r"[0-9]{1,4}", str(value)) else None


def category(text: str) -> str | None:
    if re.search(r"纪录片|documentary|documentaries", text, re.I):
        return "documentary"
    if re.search(r"动画|动漫|日番|国漫|anime|animation", text, re.I):
        return "animation"
    return None


nfo_fields = nfo.fields
check_nfo = nfo.check


def recognize(path: Path, group, xml: str | None = None, lookup=None, *, relative: Path | None = None) -> dict:
    reasons = set()
    result = dict(title=None, year=None, media_type=None, tmdb_id=None, season=None,
                  episode=None, category=category(str(path)), source="mp_path", candidates=[])
    try:
        evidence = clues(relative or path)
        result["path_clues"] = evidence
        result.update(original_title=evidence["original_title"], release_group=evidence["release_group"],
                      imdb_id=evidence["imdb_ids"][0] if len(evidence["imdb_ids"]) == 1 else None)
        if len(evidence["imdb_ids"]) > 1:
            reasons.add("path_id_conflict")
        meta = parse_path(path)

        def merge(value, values, conflict):
            if len(values) > 1 or (value is not None and values and value not in values):
                reasons.add(conflict)
            return value if value is not None else (values[0] if len(values) == 1 else None)

        result["mp_quality"] = quality.hints(" ".join(
            str(getattr(meta, field, "") or "") for field in
            ("resource_type", "resource_pix", "video_encode", "audio_encode", "resource_effect")))
        season, episode = number(meta.begin_season), number(meta.begin_episode)
        season = merge(season, evidence["seasons"], "number_conflict")
        episode = merge(episode, evidence["episodes"], "number_conflict")
        hint = group.episode_hint
        if hint and hint.kind == "season":
            result["episodes"] = list(hint.episodes)
            if len(hint.episodes) > 1 and season is None:
                season = hint.season
        if hint and hint.kind == "season" and len(hint.episodes) == 1:
            if season not in (None, hint.season) or episode not in (None, hint.episodes[0]):
                reasons.add("number_conflict")
            season, episode = hint.season, hint.episodes[0]
        elif hint and hint.kind == "sp":
            result["special"] = hint.episodes[0]
            reasons.add("special_numbering")
        elif hint:
            reasons.add("number_review")
        if getattr(meta, "end_episode", None) not in (None, episode):
            reasons.add("episode_range")
        if getattr(meta, "end_season", None) not in (None, season):
            reasons.add("season_range")
        media_type = "tv" if season is not None or episode or hint else kind(meta)
        if media_type == "tv" and kind(meta) == "movie":
            reasons.add("type_conflict")
        # 已有宿主身份时，分类目录或文件别名不能改变模拟目标和重名检查。
        title = meta.name if tmdb(meta) and meta.name else (
            evidence["cn_name"] or evidence["original_title"] or meta.name)
        year = number(meta.year)
        if year in evidence["version_years"] and year not in evidence["years"]:
            year = None
        if evidence["version_years"] and not year and not evidence["years"]:
            reasons.add("version_year_review")
        result.update(title=title, year=merge(year, evidence["years"], "year_conflict"),
                      media_type=media_type, season=season, episode=episode,
                      tmdb_id=merge(tmdb(meta), evidence["tmdb_ids"], "path_id_conflict"),
                      cn_name=evidence["cn_name"] or meta.cn_name, en_name=evidence["en_name"] or meta.en_name)
        ids = set(re.findall(r"(?i)\btmdb(?:id)?[-= ]([0-9]+)", str(path)))
        if ids and ids != {result["tmdb_id"]}:
            reasons.add("path_id_conflict")
        if result["tmdb_id"]:
            trusted = Candidate(title, "tmdb", media_type, result["tmdb_id"], result["year"])
            reasons.update(compare((trusted,)).reasons)
        if lookup is not None:
            public = isinstance(lookup, PublicLookup)
            if public and lookup.native_cache is not None:
                result.update(mp_status="unmatched", mp_cache_hit=0)
            if public and media_type == "tv":
                result["file_title"] = lookup.file_title(clues(Path(path.name)))
                if not result["file_title"]:
                    reasons.add("work_unconfirmed")
            before = lookup.stats.copy() if public else {}
            rows = lookup(meta, result) if public else lookup(meta)
            if result.get("mp_status") == "unmatched":
                if lookup.stats["ambiguous"] > before["ambiguous"]:
                    result["fallback_status"] = "ambiguous"
                elif lookup.stats["failed"] > before["failed"]:
                    result["fallback_status"] = "error"
            if result.get("fallback_status") == "year_conflict":
                reasons.add("year_conflict")
            if result.get("group_conflict"):
                reasons.add("group_conflict")
            if result.get("group_year"):
                reasons.add("group_year_inferred")
            local = relative or path

            def names(part: str) -> set[str]:
                fields = clues(Path(part))
                return {title_key(fields[k]) for k in ("cn_name", "en_name", "original_title")} - {""}

            result["shared_names"] = sorted(names(local.name) & names(local.parent.name + ".mkv"))
            for info in rows:
                candidate = Candidate(info.title, "tmdb", kind(info), tmdb(info), number(info.year))
                if not candidate.name or not candidate.year or not compare((candidate,)).work_key:
                    continue
                seasons = getattr(info, "seasons", None)
                match = None
                if public and candidate.media_type == "tv":
                    numbers = result.get("episodes") or ([episode] if episode else [])
                    if numbers and season is not None and not result.get("special"):
                        match = lookup.verify(info, season, numbers)
                        if match and len(rows) == 1 and not reasons:
                            lookup.remember(result, info)
                    if match is None:
                        reasons.add("episode_unconfirmed")
                        if not numbers or season is None:
                            reasons.add("number_missing")
                elif seasons and episode and season is not None and candidate.media_type == "tv":
                    match = episode in seasons.get(season, [])
                projection = {}
                if public and lookup.native_cache is not None:
                    if "mp_folder" in result:
                        named = lookup.classified
                    else:
                        projection, named = native_folder(info)
                    projection.update(native_name(named, path.suffix, result))
                result["candidates"].append(dict(
                    **projection,
                    classification_facts=lookup.details.get((kind(info), tmdb(info)), {}) if public else {},
                    title=info.title, year=candidate.year, original_title=getattr(info, "original_title", None),
                    en_title=getattr(info, "en_title", None), episode_match=match,
                    verified=public and (candidate.media_type != "tv" or match is True),
                    media_type=candidate.media_type, tmdb_id=candidate.native_id))
            if not result["candidates"] and public and (media_type == "tv" or not result["tmdb_id"]):
                reasons.add("public_unconfirmed")
        if not result["candidates"] and not result["tmdb_id"]:
            reasons.add("no_candidate")
        if not media_type:
            reasons.add("type_unknown")
        if not result["title"] or not result["year"] or result["year"] < 1000:
            reasons.add("missing_metadata")
        if result["media_type"] == "tv" and (season is None or not episode):
            reasons.add("number_missing")
    except Exception as exc:
        if isinstance(lookup, PublicLookup) and lookup.native_cache is not None:
            result.setdefault("mp_error", ("projection." if "mp_status" in result else "MetaInfoPath.") +
                              type(exc).__name__)
            result.setdefault("mp_status", "error")
        reasons.add("recognition_failed")
    if group.review:
        reasons.add("protected_group")
    if result["candidates"] and "recognition_failed" not in reasons:
        result["search_base"] = {key: result[key] for key in ("title", "year", "media_type", "tmdb_id", "source")}
        result["search_base"]["reasons"] = sorted(reasons)
        result = resolve_search(result, {}, xml)
        reasons = set(result["reasons"])
    if xml is not None:
        reasons.update(check_nfo(xml, result))
    return dict(result, status="review" if reasons else "recognized", reasons=sorted(reasons))


def resolve_search(parsed: dict, history: dict, xml: str | None) -> dict:
    auto = dict(parsed, **parsed["search_base"])
    reasons = set(auto["reasons"])
    nfo_id = None
    nfo_kind = "movie"
    if xml:
        try:
            item = nfo.evidence(nfo_fields(xml))
            if item["scope"] in ("movie", "tvshow"):
                nfo_kind = nfo.TAGS[item["scope"]]
                ids = set(item["fields"].get("tmdbid", []))
                if len(ids) == 1:
                    value = ids.pop()
                    if any(row["tmdb_id"] == value and not check_nfo(xml, row)
                           for row in auto["candidates"]):
                        nfo_id = value
        except ValueError:
            pass  # 后续逐附件核验保留解析异常，禁止参与排序。
    auto.update(rank_search(auto, auto["candidates"], history, nfo_id, nfo_kind))
    reasons.update(auto["conflicts"])
    best = auto["recommendation"]
    if not best and len(auto["candidates"]) == 1:
        only = auto["candidates"][0]
        reasons.update(only["conflicts"])
        if only["conflicts"] == ["title_conflict"] and auto["media_type"]:
            best = only
    if best:
        if not auto["media_type"] and (not best["verified"] or not (
                auto["year"] or nfo_id or "mp_history" in best["basis"])):
            reasons.add("type_unknown")
        else:
            aliases = {title_key(best[k]) for k in ("title", "original_title", "en_title")} - {""}
            paths = {title_key(auto["path_clues"].get(k)) for k in ("cn_name", "en_name", "original_title")}
            if title_key(auto["title"]) not in aliases and not aliases.intersection(paths):
                reasons.add("title_conflict")
            auto.update(media_type=best["media_type"], tmdb_id=best["tmdb_id"],
                        year=best["year"], source="mp_media")
            reasons.discard("type_unknown")
            if auto["title"]:
                reasons.discard("missing_metadata")
            if auto["media_type"] == "tv" and (auto["season"] is None or not auto["episode"]):
                reasons.add("number_missing")
    auto["reasons"] = sorted(reasons)
    return auto


def correction(data: dict) -> dict:
    title = data["title"]
    media_type = data["media_type"]
    year = data["year"]
    value = str(data["tmdb_id"])
    if (not isinstance(title, str) or not re.fullmatch(r"[^/\\\x00-\x1f]{1,200}", title)
            or title.strip() in ("", ".", "..") or type(year) is not int or not 1000 <= year <= 9999
            or media_type not in ("movie", "tv") or not re.fullmatch("[1-9][0-9]{0,15}", value)):
        raise ValueError
    season, episode = data.get("season"), data.get("episode")
    if media_type == "tv":
        if (type(season) is not int or type(episode) is not int
                or not 0 <= season <= 999 or not 1 <= episode <= 9999):
            raise ValueError
    elif season is not None or episode is not None:
        raise ValueError
    genre = data.get("category")
    allowed = {"cn_movie", "foreign_movie"} if media_type == "movie" else {
        "cn_tv", "west_tv", "asia_tv", "cn_animation", "jp_animation", "west_animation"}
    if genre not in (None, "animation", "documentary") and genre not in allowed:
        raise ValueError
    return dict(title=title.strip(), media_type=media_type, year=year, tmdb_id=value,
                season=season, episode=episode, category=genre, source="manual", status="corrected")


def observations(db, parsed: dict) -> dict:
    ids = {row["tmdb_id"] for row in parsed.values() if row["tmdb_id"]}
    ids.update(c["tmdb_id"] for row in parsed.values() for c in row.get("candidates", []))
    history = {}
    ordered = sorted(ids)
    for start in range(0, len(ordered), 400):
        ids = ordered[start:start + 400]
        marks = ",".join("?" for _ in ids)
        for mid, kind_name, title, year in db.execute(f"""
            SELECT DISTINCT media_id,media_type,title,year FROM mp_observations
            WHERE media_source='themoviedb' AND media_id IN ({marks})
            AND (kind='download' OR success=1) AND media_type IN ('电影','电视剧')
            ORDER BY media_id,media_type,title,year
        """, tuple(ids)):
            key = (mid, "movie" if kind_name == "电影" else "tv")
            history.setdefault(key, []).append(dict(title=title, year=number(year)))
    return history


def enrich(parsed: dict, history: dict, candidate: str | None, sidecars: list, xml: str | None) -> dict:
    auto = resolve_search(parsed, history, xml) if "search_base" in parsed else dict(parsed)
    reasons = set(auto["reasons"])
    rows = history.get((auto["tmdb_id"], auto["media_type"]), [])
    if rows:
        auto["history"] = rows[:10]
        for field in ("title", "year"):
            values = {row[field] for row in rows if row[field]}
            best = auto.get("recommendation")
            if field == "title" and best and best["verified"]:
                aliases = {title_key(best.get(k)) for k in ("title", "original_title", "en_title")} - {""}
                if values and all(title_key(value) in aliases for value in values):
                    continue
            if len(values) > 1 or (values and auto[field] and auto[field] not in values):
                reasons.add(field + "_conflict")
            elif values and not auto[field]:
                auto[field] = values.pop()
                auto["source"] = "mp_history"
        if auto["title"] and (auto["year"] or 0) >= 1000:
            reasons.discard("missing_metadata")
    if candidate:
        auto["upload_candidate"] = candidate
        if auto["tmdb_id"] != candidate:
            reasons.add("id_conflict" if auto["tmdb_id"] else "upload_unverified")
    if xml is not None:
        reasons.update(check_nfo(xml, auto))
    # MP 路径中的类型和编号只提供核对线索，不能凭空生成搜索推荐。
    auto["id_hint"] = parsed.get("search_base", parsed)["tmdb_id"]
    auto["conflicts"] = sorted(set(auto.get("conflicts", [])) | {r for r in reasons if r.endswith("_conflict")})
    return dict(auto, reasons=sorted(reasons), status="review" if reasons else "recognized")


# 只豁免不涉及作品身份的整理保护。新原因默认阻止自动确认。
ORGANIZATION_ONLY = {"protected_group", "nfo_pending", "nfo_ambiguous", "nfo_invalid", "nfo_non_xml_text", "nfo_incomplete"}


def classify(auto: dict) -> dict:
    best = auto.get("recommendation") or {}
    blockers = set(auto["reasons"]) - ORGANIZATION_ONLY
    if not best.get("verified") or best.get("conflicts") or auto["source"] != "mp_media":
        blockers.add("public_unconfirmed")
    elif not {"year", "typed_id", "mp_history", "movie_nfo", "tv_nfo"}.intersection(best["basis"]):
        blockers.add("identity_anchor_missing")
    if auto["media_type"] == "tv" and best.get("episode_match") is not True:
        blockers.add("episode_unconfirmed")
    if blockers:
        auto["status"] = "review"
        if not auto["reasons"]:
            auto["reasons"] = sorted(blockers)
    auto.update(identity_status="pending" if blockers else "automatic",
                identity_reasons=sorted(blockers), identity_confirmed=not blockers)
    return auto


def same_input(before: dict, current: dict) -> bool:
    """离线重算只在解析依据未变时沿用同一封存对象的查询证据。"""
    fields = ("path_clues", "season", "episode", "episodes", "special", "cn_name", "en_name")
    base = before["search_base"]
    return ("recognition_failed" not in current["reasons"]
            and all(current.get(k) == before.get(k) for k in fields)
            and all(current[k] == base[k] for k in ("title", "year", "media_type", "tmdb_id"))
            and set(current["reasons"]) - {"no_candidate"} <= set(base["reasons"]))


def manifest(host, db, task: int):
    proofs, version = host.scope(db)
    job, count = snapshot.checked_manifest(db, host.root_id, proofs, auth_version=version,
                                          snapshot_id=task, enabled=True, admin=True, max_members=10000)
    root, members = snapshot._tree_members(db, job, task, count)
    return (*inventory(db, task, root, members), version)


def inventory(db, task, root, members, *, grouped=None):
    groups = snapshot.group_tree(root, members) if grouped is None else grouped
    videos = {g.assignment.member.object_id: g for g in groups if g.role == "primary"}
    files = db.execute("SELECT object_id,relative_path FROM pkg_member WHERE snapshot_id=? AND kind='file'",
                       (task,)).fetchall()
    subtitles = {}
    for group in groups:
        a = group.assignment
        if group.role == "subtitle" and a.status == "matched":
            subtitles.setdefault(a.candidates[0], []).append(dict(
                object_id=a.member.object_id, name=a.member.name, tags=list(a.tags),
                labels=quality.hints(" ".join(a.tags)).get("subtitles", [])))
    return root.name, videos, dict(files), subtitles


def season_groups(db, task: int, videos: dict) -> dict:
    """按快照内已确认身份分组，不以目录或同名推断整季。"""
    groups = {}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_recognition'").fetchone():
        return groups
    for oid, raw, manual in db.execute(
            "SELECT object_id,automatic,manual FROM pkg_recognition WHERE snapshot_id=? AND rules=?",
            (task, RULES)):
        if oid not in videos:
            continue
        row = json.loads(manual) if manual else json.loads(raw)["result"]
        if (row.get("media_type") == "tv" and row.get("tmdb_id") and row.get("season") is not None
                and (manual or row.get("identity_confirmed"))):
            groups.setdefault((row["tmdb_id"], row["season"]), []).append(oid)
    return groups


def run(host, task: int, page: int, body: dict, *, lookup: Callable | None = None,
        reader: Callable | None = None, batch: list[int] | None = None) -> dict:
    """以快照、对象为主键。规则升级或显式刷新重算自动结果，保留人工结论。"""
    if type(body.get("refresh", False)) is not bool:
        raise ValueError
    if "selection" in body and body.keys() != {"object_id", "selection", "revision"}:
        raise ValueError
    if "revision" in body and "selection" not in body:
        raise ValueError
    if task <= 0 or page < 1 or body.keys() - {"refresh", "object_id", "correction", "nfo", "selection", "revision"}:
        raise ValueError
    with host.store.read() as db:
        *data, version = manifest(host, db, task)
        videos = data[1]
        ids = sorted(videos)[(page-1)*PAGE:page*PAGE]
        if batch is not None:
            if (not isinstance(lookup, PublicLookup) or type(batch) is not list
                    or not 1 <= len(batch) <= PAGE or any(type(i) is not int or i not in videos for i in batch)
                    or len(set(batch)) != len(batch)):
                raise ValueError
            ids = batch
        if isinstance(lookup, PublicLookup):
            lookup.restore(db, task, version)
            if lookup.previous_page:
                sid, prior_page, scope, stamp, works, seasons = lookup.previous_page
                if (sid, prior_page, scope) == (task, page - 1, lookup.scope) and 0 <= time() - stamp < 1800:
                    lookup.resume_native(works)
                    lookup.seasons.update(seasons)
        change = {}
        items, updates = analyze_rows(db, task, data, ids, body, lookup, change, reader)
    if isinstance(lookup, PublicLookup):
        lookup.check()
    with host.store.write() as db:
        host.session.check()
        host.session.check_expiry()
        # 解析期间不持有写锁，落库前复查封存与权限。
        proofs, current = host.scope(db)
        if current != version:
            raise ValueError
        snapshot.checked_manifest(db, host.root_id, proofs, auth_version=current,
                                  snapshot_id=task, enabled=True, admin=True, max_members=10000)
        if isinstance(lookup, PublicLookup):
            lookup.save(db, task)
        elif body.keys() & {"correction", "selection"} and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='pkg_series_evidence'").fetchone():
            db.execute("DELETE FROM pkg_series_evidence WHERE snapshot_id=?", (task,))
        if change:
            db.execute("""CREATE TABLE IF NOT EXISTS pkg_nfo(
                snapshot_id INTEGER NOT NULL, object_id INTEGER NOT NULL, cleaned TEXT,
                PRIMARY KEY(snapshot_id,object_id),
                FOREIGN KEY(snapshot_id,object_id) REFERENCES pkg_member(snapshot_id,object_id))""")
            db.executemany("""INSERT INTO pkg_nfo VALUES(?,?,?)
                ON CONFLICT(snapshot_id,object_id) DO UPDATE SET cleaned=excluded.cleaned""",
                           [(task, key, value) for key, value in change.items()])
        db.execute("""CREATE TABLE IF NOT EXISTS pkg_recognition(
            snapshot_id INTEGER NOT NULL, object_id INTEGER NOT NULL, rules INTEGER NOT NULL,
            automatic TEXT NOT NULL, manual TEXT, nfo TEXT, PRIMARY KEY(snapshot_id,object_id),
            FOREIGN KEY(snapshot_id,object_id) REFERENCES pkg_member(snapshot_id,object_id))""")
        db.executemany("""INSERT INTO pkg_recognition VALUES(?,?,?,?,?,?)
            ON CONFLICT(snapshot_id,object_id) DO UPDATE SET rules=excluded.rules,
            automatic=excluded.automatic,manual=excluded.manual,nfo=excluded.nfo""", updates)
        if any(r["media_type"] == "tv" and r["identity_confirmed"] for r in items):
            groups = season_groups(db, task, videos)
            for row in items:
                if row["media_type"] == "tv" and row["identity_confirmed"]:
                    row["season_ids"] = groups.get((row["tmdb_id"], row["season"]), [])
    report = dict(task=task, page=page, page_size=PAGE, total=len(videos), items=items)
    if isinstance(lookup, PublicLookup):
        report["public_lookup"] = lookup.stats
    return report


def analyze_rows(db, task: int, data, ids: list[int], body: dict, lookup=None,
                 change: dict | None = None, reader: Callable | None = None, *,
                 sealed_docs: dict | None = None) -> tuple[list, list]:
    root, videos, files, subtitles = data
    sizes = dict(db.execute("SELECT object_id,size FROM pkg_member WHERE snapshot_id=?", (task,)))
    facts = dict(db.execute("""
        SELECT m.object_id,f.value FROM pkg_member m JOIN cloud_media_facts f
        ON f.revision_id=m.revision_id AND f.field='tmdb_id'
        WHERE m.snapshot_id=? AND f.source='pt_upload_candidate'
    """, (task,)).fetchall())
    saved = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_recognition'").fetchone():
        saved = {row[0]: row for row in db.execute(
            "SELECT object_id,rules,automatic,manual,nfo FROM pkg_recognition WHERE snapshot_id=? "
            "AND object_id BETWEEN ? AND ?", (task, min(ids, default=0), max(ids, default=0)))}
    selected = body.get("object_id")
    if body.keys() & {"selection", "correction", "nfo"} and (type(selected) is not int or selected not in ids):
        raise ValueError
    directories = db.execute("SELECT relative_path FROM pkg_member WHERE snapshot_id=? AND kind='dir'", (task,))
    attachments = nfo.Index(files, videos, (row[0] for row in directories))
    if sealed_docs is not None and (lookup is not None or body or reader is not None):
        raise ValueError
    docs = dict(sealed_docs or {})
    if "nfo" in body and db.execute("SELECT 1 FROM sqlite_master WHERE name='pkg_nfo'").fetchone():
        keys = sorted(attachments.links(Path(files[selected]))[0])
        for offset in range(0, len(keys), 400):
            batch = keys[offset:offset+400]
            marks = ",".join("?" for _ in batch)
            docs.update(db.execute(f"SELECT object_id,cleaned FROM pkg_nfo WHERE snapshot_id=? "
                                   f"AND object_id IN ({marks})", (task, *batch)))
    if "nfo" in body:
        payload = body["nfo"]
        links, ambiguous = attachments.links(Path(files[selected]))
        expected = {"object_id"} if reader is not None else {"object_id", "xml"}
        if (ambiguous or not isinstance(payload, dict) or payload.keys() != expected
                or type(payload["object_id"]) is not int or payload["object_id"] not in links
                or (reader is None and not isinstance(payload["xml"], str))):
            raise ValueError
        key = payload["object_id"]
        try:
            if reader is None:
                if len(payload["xml"]) > nfo.LIMIT:
                    raise ValueError
                raw = payload["xml"].encode()
                docs[key] = nfo.read(BytesIO(raw), len(raw))
            else:
                size = sizes[key]
                if type(size) is not int or not 0 < size <= nfo.LIMIT:
                    raise ValueError
                with reader(task, key) as stream:
                    docs[key] = nfo.read(stream, size)
        except Exception:
            # 读取端异常可能包含敏感内容，拒绝沿用先前成功证据。
            docs[key] = None
        if change is not None:
            change[key] = docs[key]
    # 缓存只复用解析结果。历史观察会随回补变化，每页按原生身份重新核对。
    parsed = {}
    public = isinstance(lookup, PublicLookup)
    if public:
        lookup.prepare(Path(files[i]) for i in videos)
        if body.get("refresh"):
            for oid in ids:
                previous = saved.get(oid)
                if previous and previous[1] == RULES:
                    prior = json.loads(previous[2])["parsed"]
                    key = prior.get("file_title"), prior.get("year"), prior.get("season")
                    if prior.get("candidates") and lookup.persisted.pop(key, None):
                        lookup.expired.add(key)
    for oid in ids:
        old = saved.get(oid)
        if public and old and (body.get("refresh") or old[1] != RULES):
            lookup.stats["invalidated"] += 1
        cached = json.loads(old[2])["parsed"] if old and old[1] == RULES else None
        if public and body.get("refresh") and old and old[3]:
            parsed[oid] = cached or recognize(Path(root) / files[oid], videos[oid], relative=Path(files[oid]))
            continue
        if cached and not body.get("refresh"):
            if lookup is None and not (oid == selected and "selection" in body):
                parsed[oid] = cached
                continue
            if (public and cached.get("lookup_scope") == lookup.scope
                    and cached.get("status") == "recognized" and cached.get("media_type") == "movie"
                    and cached.get("title") in lookup.names and cached.get("candidates")
                    and all(c["verified"] for c in cached["candidates"])):
                lookup.stats["file_hits"] += 1
                parsed[oid] = dict(cached, mp_cache_hit=0, mp_page_hit=0, mp_host_cache_hit=None, file_cache_hit=True)
                continue
        current = recognize(Path(root) / files[oid], videos[oid], lookup=lookup,
                            relative=Path(files[oid]))
        if public:
            current["lookup_scope"] = lookup.scope
        if lookup is None and cached and "search_base" in cached and same_input(cached, current):
            current = dict(cached, mp_quality=current["mp_quality"])
        elif cached and not current["candidates"]:
            # 解析依据变化或重新查询失败。保留上一组只读记录，不参加排名、选择和查重。
            prior = cached["candidates"] or cached.get("previous_candidates")
            if prior:
                current["previous_candidates"] = prior
        parsed[oid] = current
    history = observations(db, parsed)
    items, updates = [], []
    for oid in ids:
        path = Path(files[oid])
        old = saved.get(oid)
        manual = json.loads(old[3]) if old and old[3] else None
        links, ambiguous = attachments.links(path)
        # 未读附件只供诊断，不改变身份或模拟资格。
        bundle = nfo.Bundle(links, ambiguous, docs if sealed_docs is not None or oid == selected else {})
        # 已记录的可信冲突只复用结论，正常浏览不重新解析旧附件。
        prior_result = json.loads(old[2]).get("result", {}) if old else {}
        prior_conflict = (prior_result.get("nfo_status") == "conflict"
                          or "nfo_conflict" in prior_result.get("reasons", []))
        sidecars, xml = bundle.ids, bundle.identity
        if oid == selected and "correction" in body:
            manual = correction(body["correction"]) if body["correction"] is not None else None
        # 封存附件只做交叉核验，不能改变公开候选的排序或消除歧义。
        ranking_xml = xml if oid == selected and "nfo" in body else None
        enriched = enrich(parsed[oid], history, facts.get(oid), [], ranking_xml)
        if prior_conflict and (not bundle.identity or bundle.errors or check_nfo(bundle.identity, enriched)):
            bundle.errors.add("nfo_conflict")
        auto = classify(bundle.apply(enriched))
        previous = json.loads(old[2]) if old and old[1] == RULES else {}
        if oid == selected and "selection" in body:
            index = body["selection"]
            if (not previous.get("revision") or previous["revision"] != body["revision"]
                    or type(index) is not int or index < 0):
                raise ValueError
            # 仅从上一版展示清单取人工输入，重验解析依据及当前历史和附件。
            choices = previous["result"]["candidates"]
            if (index >= len(choices) or not choices[index]["verified"]
                    or "recognition_failed" in auto["reasons"]):
                raise ValueError
            if "search_base" not in parsed[oid] or auto != previous["result"]:
                raise ValueError
            choice = choices[index]
            manual = correction(dict(choice, category=auto["category"],
                                     season=auto["season"], episode=auto["episode"]))
            manual["selected_candidate"] = choice
        revision = None
        if auto["candidates"] and "recognition_failed" not in auto["reasons"]:
            revision = (previous.get("revision") if previous.get("result") == auto and not body
                        and lookup is None else None) or uuid4().hex
        result = dict(auto, revision=revision)
        result.pop("lookup_scope", None)
        result.pop("search_base", None)
        result.pop("shared_names", None)
        result.setdefault("recommendation", None)
        if manual:
            if public and body.get("refresh"):
                manual["manual_sync"] = lookup.sync_manual(Path(root) / path, manual)
            result.update(manual, identity_status="manual", identity_confirmed=True, identity_reasons=[])
            result["automatic"] = {key: value for key, value in auto.items()
                                   if key not in ("search_base", "shared_names", "lookup_scope")}
            result["reasons"] = []
            bundle.apply(result)
            if manual.get("manual_sync") not in (None, "verified"):
                result["reasons"].append("manual_sync_" + manual["manual_sync"])
            for reason in ("special_numbering", "number_review", "episode_range", "season_range",
                           "group_conflict", "episode_unconfirmed", "number_conflict"):
                if reason in auto["reasons"]:
                    result["reasons"].append(reason)
            if videos[oid].review:
                result["reasons"].append("protected_group")
            if result["reasons"]:
                result["status"] = "review"
        if sealed_docs is not None and result["nfo_status"] == "consistent" and not result["identity_confirmed"]:
            result.update(nfo_status="unverified")
            result.pop("nfo_genres", None)
        metadata = bundle.quality if result["nfo_status"] == "consistent" else None
        report = quality.analyze(videos[oid], sizes[oid], subtitles.get(oid, []), metadata,
                                 result.pop("mp_quality", {}), directory=path.parent.name or root)
        if sealed_docs is not None:
            result["nfo_parsed"] = sum(isinstance(docs.get(i), str) for i in links)
            result["nfo_text"] = sum(docs.get(i) is nfo.ReleaseText for i in links)
            result["nfo_invalid"] = sum(i in docs and docs[i] is None for i in links)
            result["nfo_usable"] = len(links) if result["nfo_status"] == "consistent" else 0
            result["nfo_other_work"] = any(
                item["scope"] != "episodedetails" and result.get("tmdb_id")
                and any(mid != result["tmdb_id"] for mid in item["fields"].get("tmdbid", []))
                for item in bundle.items)
        items.append(dict(result, quality=report, object_id=oid, relative_path=str(path), nfo_ids=sidecars))
        record = (task, oid, RULES, json.dumps(dict(parsed=parsed[oid], result=auto, revision=revision)),
                  json.dumps(manual) if manual else None, old[4] if old else None)
        if not old or tuple(old) != record[1:]:
            updates.append(record)
    return items, updates
