"""PT 自动化统一任务 ID 状态机、默认配置、站点贡献统计与失败聚合重试引擎（Phase P1）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
from time import time
from typing import Any
from urllib.parse import urlsplit

from . import core_config
from .presentation import VIDEO
from .store import StoreError

_cleanup_evaluator = None

# 清理策略只保留三种用户可理解的模式。fast_replenish 是旧版本别名，读取时归一化为 after_verified。
VALID_TIMING_POLICIES = ("after_verified", "after_seed", "manual_only")

_BUILTIN_SITE_NAME_ALIASES: dict[str, str] = {
    "cinefiles": "观众",
}

_BUILTIN_TRACKER_SITES: dict[str, str] = {
    "hdsky.me": "天空",
    "ptchdbits.co": "彩虹岛",
    "chdbits.co": "彩虹岛",
    "chdbits.xyz": "彩虹岛",
    "rainbowisland.co": "彩虹岛",
    "m-team.cc": "馒头",
    "m-team.io": "馒头",
    "cinefiles.info": "观众",
    "cinefiles": "观众",
    "audiences.me": "观众",
    "ourbits.club": "我堡",
    "totheglory.im": "TTG",
    "hdhome.org": "家园",
    "springsunday.net": "春天",
    "pterclub.com": "猫站",
    "hares.top": "白兔",
    "ubits.club": "UBits",
    "leaves.red": "红叶",
    "agsvpt.com": "末日",
    "zmpt.cc": "织梦",
    "hdchina.org": "瓷器",
    "open.cd": "皇后",
    "keepfrds.com": "朋友",
    "pt.keepfrds.com": "朋友",
    "soulvoice.club": "聆音",
    "pthome.net": "铂金家",
    "hddolby.com": "杜比",
    "beitai.pt": "备胎",
    "nicept.net": "老师",
    "btschool.club": "学校",
    "hdfans.org": "红豆饭",
    "hdfun.me": "红豆饭",
    "pttime.org": "时间",
    "piggo.me": "猪猪",
    "rousi.zip": "肉丝",
    "azusa.wiki": "梓喵",
    "sharkpt.net": "鲨鱼",
    "carpt.net": "车站",
    "crabpt.vip": "蟹黄堡",
    "okpt.net": "OKPT",
    "dajiao.cyou": "打胶",
}

_DEV_TEST_PATTERNS = ("%自动化清理测试%", "%pt115-index-fixture-%")
_SE_RE = re.compile(r"(?<![a-z0-9])S(\d{1,2})[ ._-]?E(\d{1,3})(?![0-9])", re.IGNORECASE)
_QB_ACTIVE_STATES = frozenset({
    "DOWNLOADING", "QUEUED", "WAITING", "PAUSED", "CHECKING",
    "ALLOCATING", "STALLED", "METADATA", "FETCHING_METADATA",
})
_ARCHIVED_STATES = frozenset({"TORRENT_CLEANED", "DISMISSED", "ARCHIVED"})


def _extract_season_episode(name: str) -> tuple[int, int] | None:
    m = _SE_RE.search(str(name or ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _extract_file_se(file_row: dict[str, Any]) -> tuple[int, int] | None:
    for field in ("local_src_path", "file_key", "transfer_dest_path", "cloud_path"):
        val = str(file_row.get(field) or "").strip()
        if not val:
            continue
        se = _extract_season_episode(PurePosixPath(val).name or val)
        if se is not None:
            return se
    return None


def _se_matches(candidate_path: str, expected_se: tuple[int, int] | None) -> bool:
    if expected_se is None:
        return True
    cand = str(candidate_path or "").strip()
    if not cand:
        return False
    return _extract_season_episode(PurePosixPath(cand).name or cand) == expected_se

VALID_PIPELINE_STATES = (
    "SUBSCRIBED",
    "DOWNLOADING",
    "DOWNLOADED",
    "TRANSFERRED",
    "UPLOADING",
    "UPLOADED",
    "VERIFYING",
    "VERIFIED",
    "LOCAL_CLEANED",
    "SEEDING",
    "TORRENT_CLEANED",
    "FAILED",
    "BLOCKED",
)


def _parse_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if type(raw) is bool:
        return raw
    if type(raw) is int and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if not low:
            return default
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"无效的布尔配置值: {raw!r}")
    raise ValueError(f"无效的布尔配置值: {raw!r}")


def _parse_int(raw: Any, default: int, *, min_val: int | None = None, max_val: int | None = None) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        val = int(default)
    elif type(raw) is bool:
        raise ValueError("数值配置不能传入布尔值")
    else:
        val = int(raw)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _parse_float(raw: Any, default: float, *, min_val: float | None = None, max_val: float | None = None) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        val = float(default)
    elif type(raw) is bool:
        raise ValueError("数值配置不能传入布尔值")
    else:
        val = float(raw)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


@dataclass(frozen=True)
class PtAutomationConfig:
    """PT 自动化全链路默认配置（所有危险操作默认关闭 / Dry-Run / 暂停）。"""

    cleanup_enabled: bool = False
    cleanup_dry_run: bool = True
    cleanup_timing_policy: str = "after_seed"
    auto_cleanup_enabled: bool = False
    auto_cleanup_interval_minutes: int = 60
    schedule_enabled: bool = False
    schedule_paused: bool = True
    min_seed_hours: float = 168.0
    # 保留旧字段以兼容数据库，清理判定不再额外增加隐藏缓冲时长。
    seed_buffer_hours: float = 0.0
    min_ratio: float = 0.0
    site_seed_rules: dict[str, dict[str, Any]] = field(default_factory=dict)
    min_free_disk_gb: float = 150.0
    max_concurrent_downloads: int = 5
    max_inflight_tasks: int = 10
    pt_monthly_budget_gb: float = 0.0
    download_root_path: str = ""
    observe_all_qb_torrents: bool = True
    count_ordinary_1x: bool = True
    delay_cleanup_minutes: int = 30
    require_ffprobe_for_cleanup: bool = False
    require_metadata_for_cleanup: bool = False
    site_whitelist: list[str] = field(default_factory=list)
    batch_submit_size: int = 3
    stats_since_ms: int = 0
    tracker_site_aliases: dict[str, str] = field(default_factory=dict)
    chart_auto_import_enabled: bool = False
    chart_auto_import_sources: list[str] = field(default_factory=lambda: ["douban_top250", "douban_tv_hot"])
    chart_auto_import_interval_hours: int = 24
    chart_auto_import_min_rating: float = 0.0
    chart_auto_import_genre: str = ""
    chart_auto_import_region: str = ""
    chart_auto_import_year: str = ""
    chart_auto_import_exclude_genres: list[str] = field(
        default_factory=lambda: ["演唱会", "纪录片", "真人秀", "脱口秀", "短片"]
    )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PtAutomationConfig":
        raw = data if isinstance(data, dict) else {}
        site_rules: dict[str, dict[str, Any]] = {}
        if isinstance(raw.get("site_seed_rules"), dict):
            for site, rule in raw["site_seed_rules"].items():
                sname = str(site or "").strip()
                if not sname or not isinstance(rule, dict):
                    continue
                entry: dict[str, Any] = {}
                if rule.get("min_seed_hours") is not None:
                    entry["min_seed_hours"] = max(0.0, float(rule["min_seed_hours"]))
                if rule.get("min_ratio") is not None:
                    entry["min_ratio"] = max(0.0, float(rule["min_ratio"]))
                tp = str(rule.get("cleanup_timing_policy") or "").strip()
                if tp in VALID_TIMING_POLICIES:
                    entry["cleanup_timing_policy"] = tp
                if entry:
                    site_rules[sname] = entry

        timing = str(raw.get("cleanup_timing_policy") or "after_seed").strip()
        if timing == "fast_replenish":
            timing = "after_verified"
        if timing not in VALID_TIMING_POLICIES:
            timing = "after_seed"

        whitelist = [
            str(s).strip()
            for s in (raw.get("site_whitelist") or [])
            if str(s).strip()
        ] if isinstance(raw.get("site_whitelist"), list) else []

        aliases: dict[str, str] = {}
        if isinstance(raw.get("tracker_site_aliases"), dict):
            for k, v in raw["tracker_site_aliases"].items():
                dk = str(k or "").strip().lower()
                dv = str(v or "").strip()
                if dk and dv:
                    aliases[dk] = dv

        valid_chart_sources = {
            "douban_top250",
            "douban_tv_hot",
            "douban_tv_weekly_chinese",
            "douban_tv_weekly_global",
            "douban_show_hot",
            "douban_movie_hot",
        }
        raw_charts = raw.get("chart_auto_import_sources")
        if isinstance(raw_charts, list):
            chart_sources = [str(s).strip() for s in raw_charts if str(s).strip() in valid_chart_sources]
        else:
            chart_sources = ["douban_top250", "douban_tv_hot"]

        raw_chart_excludes = raw.get("chart_auto_import_exclude_genres")
        if isinstance(raw_chart_excludes, list):
            chart_excludes = [str(s).strip() for s in raw_chart_excludes if str(s).strip()]
        elif isinstance(raw_chart_excludes, str):
            chart_excludes = [s.strip() for s in raw_chart_excludes.split(",") if s.strip()]
        else:
            chart_excludes = ["演唱会", "纪录片", "真人秀", "脱口秀", "短片"]

        return cls(
            cleanup_enabled=_parse_bool(raw.get("cleanup_enabled"), False),
            cleanup_dry_run=_parse_bool(raw.get("cleanup_dry_run"), True),
            cleanup_timing_policy=timing,
            auto_cleanup_enabled=_parse_bool(raw.get("auto_cleanup_enabled"), False),
            auto_cleanup_interval_minutes=_parse_int(raw.get("auto_cleanup_interval_minutes"), 60, min_val=5, max_val=1440),
            schedule_enabled=_parse_bool(raw.get("schedule_enabled"), False),
            schedule_paused=_parse_bool(raw.get("schedule_paused"), True),
            min_seed_hours=_parse_float(raw.get("min_seed_hours"), 168.0, min_val=0.0),
            seed_buffer_hours=_parse_float(raw.get("seed_buffer_hours"), 0.0, min_val=0.0),
            min_ratio=_parse_float(raw.get("min_ratio"), 0.0, min_val=0.0),
            site_seed_rules=site_rules,
            min_free_disk_gb=_parse_float(raw.get("min_free_disk_gb"), 150.0, min_val=1.0),
            max_concurrent_downloads=_parse_int(raw.get("max_concurrent_downloads"), 5, min_val=1, max_val=50),
            max_inflight_tasks=_parse_int(raw.get("max_inflight_tasks"), 10, min_val=1, max_val=200),
            pt_monthly_budget_gb=_parse_float(raw.get("pt_monthly_budget_gb"), 0.0, min_val=0.0),
            download_root_path=str(raw.get("download_root_path") or "").strip(),
            observe_all_qb_torrents=_parse_bool(raw.get("observe_all_qb_torrents"), True),
            count_ordinary_1x=_parse_bool(raw.get("count_ordinary_1x"), True),
            delay_cleanup_minutes=_parse_int(raw.get("delay_cleanup_minutes"), 30, min_val=0),
            require_ffprobe_for_cleanup=_parse_bool(raw.get("require_ffprobe_for_cleanup"), False),
            require_metadata_for_cleanup=_parse_bool(raw.get("require_metadata_for_cleanup"), False),
            site_whitelist=whitelist,
            batch_submit_size=_parse_int(raw.get("batch_submit_size"), 3, min_val=1, max_val=20),
            stats_since_ms=_parse_int(raw.get("stats_since_ms"), 0, min_val=0),
            tracker_site_aliases=aliases,
            chart_auto_import_enabled=_parse_bool(raw.get("chart_auto_import_enabled"), False),
            chart_auto_import_sources=chart_sources,
            chart_auto_import_interval_hours=_parse_int(raw.get("chart_auto_import_interval_hours"), 24, min_val=1, max_val=168),
            chart_auto_import_min_rating=_parse_float(raw.get("chart_auto_import_min_rating"), 0.0, min_val=0.0, max_val=10.0),
            chart_auto_import_genre=str(raw.get("chart_auto_import_genre") or "").strip(),
            chart_auto_import_region=str(raw.get("chart_auto_import_region") or "").strip(),
            chart_auto_import_year=str(raw.get("chart_auto_import_year") or "").strip(),
            chart_auto_import_exclude_genres=chart_excludes,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def required_seed_seconds(self, site_name: str) -> int:
        rule = self.site_seed_rules.get(str(site_name or "").strip()) or {}
        hours = float(rule.get("min_seed_hours", self.min_seed_hours))
        return int(round(hours * 3600))

    def required_ratio(self, site_name: str) -> float:
        rule = self.site_seed_rules.get(str(site_name or "").strip()) or {}
        return float(rule.get("min_ratio", self.min_ratio))

    def effective_timing_policy(self, site_name: str) -> str:
        rule = self.site_seed_rules.get(str(site_name or "").strip()) or {}
        tp = str(rule.get("cleanup_timing_policy") or self.cleanup_timing_policy or "after_seed").strip()
        if tp == "fast_replenish":
            tp = "after_verified"
        return tp if tp in VALID_TIMING_POLICIES else "after_seed"


def _root_domain(host: str) -> str:
    clean = str(host or "").strip().lower().strip(".")
    if not clean:
        return ""
    parts = clean.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return clean


def _load_mp_site_domain_map(
    site_entries: list[Any] | None = None,
    custom_aliases: dict[str, str] | None = None,
) -> dict[str, str]:
    """合并内置常见 PT 站点多域名别名 + MP SiteOper 站点 + 用户自定义 tracker 别名映射。"""
    mapping: dict[str, str] = dict(_BUILTIN_TRACKER_SITES)
    entries = site_entries
    if entries is None:
        try:
            from app.db.oper.site import SiteOper  # type: ignore
            entries = SiteOper().list() or []
        except Exception:
            entries = []
    for s in entries or []:
        if isinstance(s, dict):
            name = str(s.get("name") or "").strip()
            domain = str(s.get("domain") or "").strip().lower()
            url = str(s.get("url") or "").strip()
            rss = str(s.get("rss") or "").strip()
        else:
            name = str(getattr(s, "name", "") or "").strip()
            domain = str(getattr(s, "domain", "") or "").strip().lower()
            url = str(getattr(s, "url", "") or "").strip()
            rss = str(getattr(s, "rss", "") or "").strip()
        if not name:
            continue
        canonical_name = _BUILTIN_SITE_NAME_ALIASES.get(name.lower(), name)
        hosts: set[str] = set()
        if domain:
            hosts.add(domain)
            hosts.add(_root_domain(domain))
        for raw_u in (url, rss):
            if raw_u:
                try:
                    h = (urlsplit(raw_u if "://" in raw_u else f"https://{raw_u}").hostname or "").lower()
                    if h:
                        hosts.add(h)
                        hosts.add(_root_domain(h))
                except ValueError:
                    pass
        for h in hosts:
            if h:
                mapping[h] = canonical_name
    # 用户自定义别名优先级最高，支持精确域名或根域名归并
    for k, v in (custom_aliases or {}).items():
        dk = str(k or "").strip().lower()
        dv = str(v or "").strip()
        if dk and dv:
            mapping[dk] = dv
            rd = _root_domain(dk)
            if rd and rd == dk:
                mapping[rd] = dv
    return mapping


def resolve_site_display_name(
    site_name: str,
    tracker_host: str = "",
    domain_map: dict[str, str] | None = None,
) -> str:
    """将 tracker.hdsky.me / tracker.ptchdbits.co 等域名规范映射为站点中文名并合并统计。"""
    dmap = domain_map if domain_map is not None else _load_mp_site_domain_map()
    for raw in (site_name, tracker_host):
        val = str(raw or "").strip()
        if not val or val == "未知站点":
            continue
        low = val.lower()
        if low in dmap:
            return dmap[low]
        rd = _root_domain(low)
        if rd and rd in dmap:
            return dmap[rd]
        # 若原值不是域名（不含点号），直接作为中文/自定义站点名返回
        if "." not in val:
            return val
    clean_site = str(site_name or "").strip()
    clean_host = str(tracker_host or "").strip()
    return clean_site or clean_host or "未知站点"


def purge_dev_test_artifacts(store) -> dict[str, int]:
    """清理残留的开发测试夹具数据（/自动化清理测试、/pt115-index-fixture-*），严格遵守外键顺序永不抛 503。"""
    removed = {"pt_pipeline_tasks": 0, "cloud_objects": 0, "cloud_roots": 0, "torrent_tasks": 0}
    with store.write() as db:
        for pat in _DEV_TEST_PATTERNS:
            if _table_exists(db, "pt_pipeline_tasks"):
                pids = [
                    str(r[0]) for r in db.execute(
                        """
                        SELECT pipeline_id FROM pt_pipeline_tasks
                        WHERE title LIKE ? OR save_path LIKE ? OR pipeline_id IN (
                            SELECT pipeline_id FROM pt_pipeline_files
                            WHERE local_src_path LIKE ? OR transfer_dest_path LIKE ? OR cloud_path LIKE ?
                        )
                        """,
                        (pat, pat, pat, pat, pat),
                    ).fetchall()
                ]
                for pid in pids:
                    if _table_exists(db, "pt_pipeline_files"):
                        db.execute("DELETE FROM pt_pipeline_files WHERE pipeline_id=?", (pid,))
                    cur = db.execute("DELETE FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,))
                    removed["pt_pipeline_tasks"] += max(0, cur.rowcount)

            if _table_exists(db, "cloud_roots"):
                root_ids = [
                    r[0] for r in db.execute("SELECT id FROM cloud_roots WHERE path LIKE ?", (pat,)).fetchall()
                ]
                for rid in root_ids:
                    db.execute("SAVEPOINT sp_purge_root")
                    try:
                        if _table_exists(db, "cloud_scans"):
                            scan_ids = [r[0] for r in db.execute("SELECT id FROM cloud_scans WHERE root_id=?", (rid,)).fetchall()]
                            for sid in scan_ids:
                                for child in ("cloud_scan_pages", "cloud_scan_dirs"):
                                    if _table_exists(db, child):
                                        db.execute(f"DELETE FROM {child} WHERE scan_id=?", (sid,))
                                db.execute("DELETE FROM cloud_scans WHERE id=?", (sid,))
                        if _table_exists(db, "cloud_memberships"):
                            db.execute("DELETE FROM cloud_memberships WHERE root_id=?", (rid,))
                        cur = db.execute("DELETE FROM cloud_roots WHERE id=?", (rid,))
                        removed["cloud_roots"] += max(0, cur.rowcount)
                        db.execute("RELEASE SAVEPOINT sp_purge_root")
                    except Exception:
                        db.execute("ROLLBACK TO SAVEPOINT sp_purge_root")
                        db.execute("RELEASE SAVEPOINT sp_purge_root")

            if _table_exists(db, "cloud_objects"):
                obj_ids = [
                    r[0] for r in db.execute("SELECT id FROM cloud_objects WHERE original_path LIKE ?", (pat,)).fetchall()
                ]
                for oid in obj_ids:
                    db.execute("SAVEPOINT sp_purge_obj")
                    try:
                        rev_ids = (
                            [r[0] for r in db.execute("SELECT id FROM cloud_revisions WHERE object_id=?", (oid,)).fetchall()]
                            if _table_exists(db, "cloud_revisions") else []
                        )
                        for rev_id in rev_ids:
                            if _table_exists(db, "cloud_links"):
                                link_ids = [r[0] for r in db.execute("SELECT id FROM cloud_links WHERE revision_id=?", (rev_id,)).fetchall()]
                                for lid in link_ids:
                                    if _table_exists(db, "cloud_verifications"):
                                        db.execute("DELETE FROM cloud_verifications WHERE link_id=?", (lid,))
                                db.execute("DELETE FROM cloud_links WHERE revision_id=?", (rev_id,))
                            for rev_child in ("cloud_strm_probes", "cloud_native_details"):
                                if _table_exists(db, rev_child):
                                    db.execute(f"DELETE FROM {rev_child} WHERE revision_id=?", (rev_id,))
                        for obj_child in ("cloud_memberships", "cloud_paths", "cloud_revisions"):
                            if _table_exists(db, obj_child):
                                db.execute(f"DELETE FROM {obj_child} WHERE object_id=?", (oid,))
                        cur = db.execute("DELETE FROM cloud_objects WHERE id=?", (oid,))
                        removed["cloud_objects"] += max(0, cur.rowcount)
                        db.execute("RELEASE SAVEPOINT sp_purge_obj")
                    except Exception:
                        db.execute("ROLLBACK TO SAVEPOINT sp_purge_obj")
                        db.execute("RELEASE SAVEPOINT sp_purge_obj")

            if _table_exists(db, "torrent_tasks"):
                db.execute("SAVEPOINT sp_purge_tt")
                try:
                    cur = db.execute(
                        """
                        DELETE FROM torrent_tasks
                        WHERE (title LIKE ? OR save_path LIKE ?)
                          AND id NOT IN (SELECT task_id FROM download_samples)
                          AND id NOT IN (SELECT task_id FROM task_files)
                        """,
                        (pat, pat),
                    )
                    removed["torrent_tasks"] += max(0, cur.rowcount)
                    db.execute("RELEASE SAVEPOINT sp_purge_tt")
                except Exception:
                    db.execute("ROLLBACK TO SAVEPOINT sp_purge_tt")
                    db.execute("RELEASE SAVEPOINT sp_purge_tt")
    return removed


def _fallback_uploaded_from_ledger_or_strm(
    db,
    *,
    work_key: str,
    fname: str,
    tr_dest: str,
    library_roots: list[str],
    strm_root: str,
    tmdb_id: str = "",
    media_type: str = "",
    title: str = "",
    season: int | None = None,
    episode: int | None = None,
) -> dict[str, Any] | None:
    """p115strmhelper 日志轮转查不到 upload_attempts 时，回退核对 115 账本/云端索引 + 本地 STRM。"""
    sroot = str(strm_root or "").strip().rstrip("/")
    stem = PurePosixPath(fname).stem if fname else ""
    dest_stem = PurePosixPath(tr_dest).stem if tr_dest else ""

    def _derive_strm(cpath: str) -> str:
        if not cpath or not sroot:
            return ""
        for lr in library_roots or []:
            root = str(lr or "").strip().rstrip("/")
            if root and (cpath == root or cpath.startswith(root + "/")):
                rel = cpath[len(root):].lstrip("/")
                return f"{sroot}/{PurePosixPath(rel).with_suffix('.strm').as_posix()}"
        return ""

    # 1. 查 core_library_ledger（剧集严格按 season+episode 匹配，严禁跨集回退）
    expected_se = (int(season), int(episode)) if (season is not None and episode is not None) else _extract_season_episode(fname or tr_dest)
    is_tv = str(media_type or "").lower() == "tv" or expected_se is not None
    if _table_exists(db, "core_library_ledger"):
        row = None
        if work_key and not is_tv:
            row = db.execute(
                "SELECT * FROM core_library_ledger WHERE work_key=? ORDER BY updated_at DESC LIMIT 1",
                (work_key,),
            ).fetchone()
        if row is None and fname:
            cand_row = db.execute(
                "SELECT * FROM core_library_ledger WHERE original_name=? OR cloud_path LIKE ? ORDER BY updated_at DESC LIMIT 1",
                (fname, f"%/{fname}"),
            ).fetchone()
            if cand_row is not None and _se_matches(str(cand_row["cloud_path"] or cand_row["strm_path"] or ""), expected_se):
                row = cand_row
        if row is None and dest_stem and _se_matches(tr_dest, expected_se):
            cand_row = db.execute(
                "SELECT * FROM core_library_ledger WHERE cloud_path LIKE ? ORDER BY updated_at DESC LIMIT 1",
                (f"%/{dest_stem}.%",),
            ).fetchone()
            if cand_row is not None and _se_matches(str(cand_row["cloud_path"] or cand_row["strm_path"] or ""), expected_se):
                row = cand_row
        # MP 整理或洗版后文件名可能完全变化，优先使用稳定的 TMDB/季集身份回退；剧集严禁不带季集回退。
        if row is None and tmdb_id:
            if is_tv:
                if expected_se is not None:
                    row = db.execute(
                        "SELECT * FROM core_library_ledger WHERE tmdb_id=? AND season=? AND episode=? ORDER BY updated_at DESC LIMIT 1",
                        (str(tmdb_id), expected_se[0], expected_se[1]),
                    ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM core_library_ledger WHERE tmdb_id=? ORDER BY updated_at DESC LIMIT 1",
                    (str(tmdb_id),),
                ).fetchone()
        if row is None and title:
            if is_tv:
                if expected_se is not None:
                    row = db.execute(
                        "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND season=? AND episode=? ORDER BY updated_at DESC LIMIT 1",
                        (str(title).strip(), expected_se[0], expected_se[1]),
                    ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) ORDER BY updated_at DESC LIMIT 1",
                    (str(title).strip(),),
                ).fetchone()
        if row is not None:
            cpath = str(row["cloud_path"] or "")
            spath = str(row["strm_path"] or "") or _derive_strm(cpath)
            if cpath and spath and Path(spath).is_file() and _se_matches(cpath, expected_se) and _se_matches(spath, expected_se):
                return {
                    "cloud_path": cpath,
                    "strm_path": spath,
                    "cloud_pickcode": str(row["pickcode"] or ""),
                    "cloud_size": int(row["size"] or 0),
                    "cloud_sha1": str(row["sha1"] or "").lower(),
                }

    # 2. 查 cloud_paths + cloud_revisions（按文件名匹配）+ 核验本地 STRM 存在
    if _table_exists(db, "cloud_paths") and _table_exists(db, "cloud_revisions"):
        for target_name in dict.fromkeys(x for x in (PurePosixPath(tr_dest).name if tr_dest else "", fname) if x):
            row = db.execute(
                """
                SELECT cp.path, cr.pickcode, cr.size, cr.sha1
                FROM cloud_paths cp
                JOIN cloud_revisions cr ON cr.id = cp.revision_id
                WHERE cp.until IS NULL AND cp.path LIKE ?
                ORDER BY cr.observed_at DESC LIMIT 1
                """,
                (f"%/{target_name}",),
            ).fetchone()
            if row is not None:
                cpath = str(row["path"] or "")
                spath = _derive_strm(cpath)
                if cpath and spath and Path(spath).is_file():
                    return {
                        "cloud_path": cpath,
                        "strm_path": spath,
                        "cloud_pickcode": str(row["pickcode"] or ""),
                        "cloud_size": int(row["size"] or 0),
                        "cloud_sha1": str(row["sha1"] or "").lower(),
                    }

    # 3. 兜底：若本地 STRM 根目录下直接存在同茎 .strm，结合 library_roots 反推云端路径
    if sroot and Path(sroot).is_dir() and (dest_stem or stem):
        for candidate_stem in dict.fromkeys(x for x in (dest_stem, stem) if x):
            matches = list(Path(sroot).rglob(f"{candidate_stem}.strm"))[:1]
            if matches:
                sp = matches[0]
                rel = sp.relative_to(Path(sroot)).with_suffix(PurePosixPath(tr_dest or fname).suffix or ".mkv").as_posix()
                lroot = str(library_roots[0]).rstrip("/") if library_roots else ""
                cpath = f"{lroot}/{rel}" if lroot else f"/{rel}"
                return {
                    "cloud_path": cpath,
                    "strm_path": str(sp),
                    "cloud_pickcode": "",
                    "cloud_size": 0,
                    "cloud_sha1": "",
                }
    return None


def _table_exists(db, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _load_dismissed_ids(db) -> set[str]:
    if not _table_exists(db, "pt_pipeline_config"):
        return set()
    row = db.execute(
        "SELECT value_json FROM pt_pipeline_config WHERE key='dismissed_pipeline_ids'"
    ).fetchone()
    if not row or not row["value_json"]:
        return set()
    try:
        data = json.loads(row["value_json"])
        if isinstance(data, list):
            return {str(x) for x in data if x}
    except Exception:
        pass
    return set()


def _save_dismissed_ids(db, ids: set[str], stamp: int) -> None:
    if not _table_exists(db, "pt_pipeline_config"):
        return
    db.execute(
        """
        INSERT INTO pt_pipeline_config(key, value_json, updated_at)
        VALUES ('dismissed_pipeline_ids', ?, ?)
        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
        """,
        (json.dumps(sorted(ids), ensure_ascii=False), stamp),
    )


def load_pt_config(store) -> PtAutomationConfig:
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_config"):
            return PtAutomationConfig()
        row = db.execute(
            "SELECT value_json FROM pt_pipeline_config WHERE key='default'"
        ).fetchone()
    if not row or not row["value_json"]:
        return PtAutomationConfig()
    try:
        return PtAutomationConfig.from_dict(json.loads(row["value_json"]))
    except Exception:
        return PtAutomationConfig()


def save_pt_config(store, payload: dict[str, Any], *, now: int | None = None) -> PtAutomationConfig:
    """保存 PT 配置（patch 语义）。

    多个页面只提交局部字段（清理页、追片页、追片开关、重置统计起点），
    因此只覆盖 payload 中出现的已知字段，未出现的字段保留已保存的值，
    避免局部保存把其他设置静默重置为默认值。全量保存行为不变。
    """
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        merged: dict[str, Any] = {}
        if _table_exists(db, "pt_pipeline_config"):
            row = db.execute(
                "SELECT value_json FROM pt_pipeline_config WHERE key='default'"
            ).fetchone()
            if row and row["value_json"]:
                try:
                    existing = json.loads(row["value_json"])
                    if isinstance(existing, dict):
                        merged = existing
                except Exception:
                    merged = {}
        known_fields = set(PtAutomationConfig().to_dict())
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key in known_fields:
                    merged[key] = value
        cfg = PtAutomationConfig.from_dict(merged)
        db.execute(
            """
            INSERT INTO pt_pipeline_config(key, value_json, updated_at)
            VALUES ('default', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """,
            (json.dumps(cfg.to_dict(), ensure_ascii=False), stamp),
        )
    return cfg


def _derive_work_key(media_type: str, tmdb_id: str) -> str:
    mt = "tv" if ("剧" in str(media_type or "") or str(media_type or "").lower() == "tv") else ("movie" if media_type else "")
    tid = str(tmdb_id or "").strip()
    if mt and tid:
        return f"{mt}:{tid}"
    return ""


def _compute_estimated_pt(db, task_id: int, downloader: str, info_hash: str, downloaded: int, *, count_ordinary_1x: bool) -> int:
    known_row = db.execute(
        """
        SELECT COALESCE(SUM(u.estimated_bytes), 0) AS est,
               COALESCE(SUM(u.estimated_remainder), 0) AS rem,
               COUNT(*) AS cnt
        FROM download_samples s JOIN pt_usage u ON u.sample_id=s.id
        WHERE s.task_id=? AND u.attribution='known'
        """,
        (task_id,),
    ).fetchone()
    if known_row and int(known_row["cnt"] or 0) > 0:
        return int(known_row["est"] or 0) + int(known_row["rem"] or 0) // 1_000_000

    obs = db.execute(
        """
        SELECT multiplier_ppm, raw_volume_factor FROM mp_observations
        WHERE kind='download' AND downloader=? AND info_hash=?
        ORDER BY first_observed DESC LIMIT 1
        """,
        (downloader, info_hash),
    ).fetchone()
    if obs is None or downloaded <= 0:
        return 0
    if obs["multiplier_ppm"] is not None:
        return (downloaded * int(obs["multiplier_ppm"])) // 1_000_000
    # 无明确 multiplier_ppm 促销证据时，严禁凭 raw_volume_factor 打折（仅允许 >= 1.0 的普通 1x 保守估算）
    if count_ordinary_1x and obs["raw_volume_factor"] is not None:
        raw_f = float(obs["raw_volume_factor"])
        if raw_f >= 1.0:
            return int(round(downloaded * raw_f))
    return 0


def sync_pipeline_state(store, *, now: int | None = None, site_entries: list[Any] | None = None) -> dict[str, Any]:
    """将 mp_observations + torrent_tasks + task_files + upload_attempts 同步汇聚至统一状态机表。"""
    stamp = int(time() * 1000) if now is None else int(now)
    cfg = load_pt_config(store)
    core_cfg = core_config.load_core_config(store)
    library_roots = list(getattr(core_cfg, "u115_library_roots", None) or [])
    strm_root = str(getattr(core_cfg, "local_strm_root", "") or "")
    domain_map = _load_mp_site_domain_map(site_entries, cfg.tracker_site_aliases)
    try:
        purge_dev_test_artifacts(store)
    except Exception:
        pass

    synced_tasks = 0
    synced_files = 0

    with store.write() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {"synced_tasks": 0, "synced_files": 0, "real_115_writes": 0}

        dismissed_ids = _load_dismissed_ids(db)
        tasks = db.execute(
            """
            SELECT t.*, s.revision, s.total_bytes, s.selected_bytes, s.completed_bytes, s.downloaded_bytes
            FROM torrent_tasks t
            LEFT JOIN download_samples s ON s.id=(
                SELECT max(id) FROM download_samples WHERE task_id=t.id
            )
            WHERE t.id=(
                SELECT max(t2.id) FROM torrent_tasks t2
                WHERE t2.downloader=t.downloader AND t2.info_hash=t.info_hash
            )
            ORDER BY t.last_seen DESC
            """
        ).fetchall()

        for t in tasks:
            downloader = str(t["downloader"] or "")
            info_hash = str(t["info_hash"] or "")
            pipeline_id = f"pt:{downloader}:{info_hash}"
            task_id = int(t["id"])
            revision = int(t["revision"] or 1)

            dl_obs = db.execute(
                """
                SELECT * FROM mp_observations
                WHERE kind='download' AND downloader=? AND info_hash=?
                ORDER BY first_observed DESC LIMIT 1
                """,
                (downloader, info_hash),
            ).fetchone()
            tr_obs = db.execute(
                """
                SELECT * FROM mp_observations
                WHERE kind='transfer' AND (downloader=? OR downloader IS NULL) AND info_hash=?
                ORDER BY COALESCE(occurred_at, first_observed) DESC LIMIT 1
                """,
                (downloader, info_hash),
            ).fetchone()

            raw_mtype = str((dl_obs["media_type"] if dl_obs else None) or (tr_obs["media_type"] if tr_obs else None) or "")
            media_type = "tv" if ("剧" in raw_mtype or raw_mtype.lower() == "tv") else ("movie" if raw_mtype else "")
            tmdb_id = str((dl_obs["media_id"] if dl_obs else None) or (tr_obs["media_id"] if tr_obs else None) or "")
            title = str(
                (dl_obs["title"] if dl_obs and dl_obs["title"] else None)
                or (tr_obs["title"] if tr_obs and tr_obs["title"] else None)
                or t["title"]
                or info_hash[:12]
            )
            year = str((dl_obs["year"] if dl_obs and dl_obs["year"] else None) or (tr_obs["year"] if tr_obs and tr_obs["year"] else None) or "")
            tracker_host = str(t["tracker_host"] or "")
            raw_site_name = str(
                (dl_obs["site_name"] if dl_obs and dl_obs["site_name"] else None)
                or tracker_host
                or "未知站点"
            )
            site_name = resolve_site_display_name(raw_site_name, tracker_host, domain_map)
            transfer_mode = str((tr_obs["transfer_mode"] if tr_obs and tr_obs["transfer_mode"] else "") or "")
            save_path = str(t["save_path"] or "")
            work_key = _derive_work_key(media_type, tmdb_id)

            total_bytes = int(t["total_bytes"] or 0)
            downloaded_bytes = int(t["downloaded_bytes"] or t["completed_bytes"] or 0)
            uploaded_bytes = int(t["uploaded_bytes"] or 0)
            ratio = float(t["ratio"] or 0.0)
            seeding_time_sec = int(t["seeding_time_sec"] or 0)
            estimated_pt_bytes = _compute_estimated_pt(
                db, task_id, downloader, info_hash, downloaded_bytes, count_ordinary_1x=cfg.count_ordinary_1x,
            )

            existing_pt = db.execute(
                "SELECT state, retry_count, last_error FROM pt_pipeline_tasks WHERE pipeline_id=?",
                (pipeline_id,),
            ).fetchone()
            prev_state = str(existing_pt["state"]) if existing_pt else ""
            last_error = str(existing_pt["last_error"]) if existing_pt else ""

            # 汇总文件级上传/整理/校验状态
            file_rows = db.execute(
                "SELECT * FROM task_files WHERE task_id=? AND revision=? ORDER BY file_key ASC",
                (task_id, revision),
            ).fetchall()

            video_file_states: list[str] = []
            pending_file_rows: list[tuple[Any, ...]] = []
            for f in file_rows:
                fname = str(f["name"] or "")
                is_video = PurePosixPath(fname).suffix.lower() in VIDEO
                if not f["selected"] or not is_video:
                    continue
                fkey = str(f["file_key"])
                local_src = str(f["full_path"] or "")
                f_size = int(f["size"] or 0)

                f_tr = db.execute(
                    """
                    SELECT dest, success, transfer_mode FROM mp_observations
                    WHERE kind='transfer' AND src=?
                    ORDER BY COALESCE(occurred_at, first_observed) DESC LIMIT 1
                    """,
                    (local_src,),
                ).fetchone() if local_src else None
                tr_dest = str(f_tr["dest"] or "") if f_tr else ""
                if f_tr and f_tr["transfer_mode"] and not transfer_mode:
                    transfer_mode = str(f_tr["transfer_mode"])

                attempt = db.execute(
                    """
                    SELECT * FROM upload_attempts
                    WHERE task_id=? AND file_key=? AND revision=?
                    ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                    """,
                    (task_id, fkey, revision),
                ).fetchone()
                if attempt is None and tr_dest:
                    attempt = db.execute(
                        """
                        SELECT * FROM upload_attempts
                        WHERE src=?
                        ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                        """,
                        (tr_dest,),
                    ).fetchone()

                upload_status = str(attempt["result"]) if attempt else ("PENDING" if f["complete"] else "WAITING")
                cloud_path = str(attempt["dest"] or "") if attempt else ""
                fb_strm = ""
                fb_pc = ""
                fb_csize = 0
                fb_csha1 = ""

                # 修复老片因 p115strmhelper 日志轮转查不到 upload_attempts：回退核对 115 账本/云端索引 + 本地 STRM
                file_se = _extract_season_episode(fname or local_src)
                if upload_status != "SUCCESS" and f["complete"]:
                    fb = _fallback_uploaded_from_ledger_or_strm(
                        db,
                        work_key=work_key,
                        fname=fname,
                        tr_dest=tr_dest,
                        library_roots=library_roots,
                        strm_root=strm_root,
                        tmdb_id=tmdb_id,
                        media_type=media_type,
                        title=title,
                        season=file_se[0] if file_se is not None else None,
                        episode=file_se[1] if file_se is not None else None,
                    )
                    if fb is not None:
                        upload_status = "SUCCESS"
                        cloud_path = fb["cloud_path"]
                        fb_strm = fb["strm_path"]
                        fb_pc = fb["cloud_pickcode"]
                        fb_csize = fb["cloud_size"]
                        fb_csha1 = fb["cloud_sha1"]

                old_pf = db.execute(
                    "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? AND file_key=?",
                    (pipeline_id, fkey),
                ).fetchone()
                old_cpath = str(old_pf["cloud_path"] or "") if old_pf else ""
                old_spath = str(old_pf["strm_path"] or "") if old_pf else ""
                old_cross_mismatch = bool(
                    file_se is not None
                    and (
                        (old_cpath and not _se_matches(old_cpath, file_se))
                        or (old_spath and not _se_matches(old_spath, file_se))
                    )
                )
                # 若任务文件已有本地存在的 strm_path 但因日志轮转/原种英文名导致 cloud_path 为空、长期滞留 DOWNLOADED：
                # 直接通过 strm_path 查 core_library_ledger（或按 strm_root/library_roots 反推云端路径）补齐上传证据，推进到待核验。
                if upload_status != "SUCCESS" and f["complete"] and old_spath and not old_cross_mismatch and Path(old_spath).is_file():
                    ledger_hit = None
                    if _table_exists(db, "core_library_ledger"):
                        ledger_hit = db.execute(
                            "SELECT cloud_path, pickcode, size, sha1 FROM core_library_ledger WHERE strm_path=? ORDER BY updated_at DESC LIMIT 1",
                            (old_spath,),
                        ).fetchone()
                    if ledger_hit is not None and str(ledger_hit["cloud_path"] or "").strip():
                        upload_status = "SUCCESS"
                        cloud_path = str(ledger_hit["cloud_path"])
                        fb_strm = old_spath
                        fb_pc = str(ledger_hit["pickcode"] or "")
                        fb_csize = int(ledger_hit["size"] or 0)
                        fb_csha1 = str(ledger_hit["sha1"] or "").lower()
                    elif strm_root:
                        sroot_norm = strm_root.rstrip("/")
                        if old_spath.startswith(sroot_norm + "/"):
                            rel_strm = old_spath[len(sroot_norm) + 1:]
                            rel_media = PurePosixPath(rel_strm).with_suffix(PurePosixPath(tr_dest or fname).suffix or ".mkv").as_posix()
                            lroot = str(library_roots[0]).rstrip("/") if library_roots else ""
                            derived_cp = f"{lroot}/{rel_media}" if lroot else f"/{rel_media}"
                            upload_status = "SUCCESS"
                            cloud_path = derived_cp
                            fb_strm = old_spath
                verify_status = "PENDING" if old_cross_mismatch else (str(old_pf["verify_status"]) if old_pf else "PENDING")
                local_cleaned = int(old_pf["local_cleaned"]) if old_pf else 0
                # 观察表轮转或暂时为空时，不得用 PENDING 覆盖已经确认的最终成功状态（跨集污染除外）。
                if attempt is None and old_pf and not old_cross_mismatch and str(old_pf["upload_status"] or "") in {
                    "SUCCESS", "ALL_OBSERVED_SUCCESS"
                }:
                    upload_status = str(old_pf["upload_status"])
                    if not cloud_path:
                        cloud_path = old_cpath

                if local_cleaned:
                    f_state = "LOCAL_CLEANED"
                elif verify_status == "VERIFIED":
                    f_state = "VERIFIED"
                elif verify_status == "FAILED":
                    f_state = "FAILED"
                elif upload_status == "SUCCESS":
                    f_state = "UPLOADED"
                elif upload_status in ("FAILED", "TIMED_OUT"):
                    f_state = "FAILED"
                elif upload_status == "UPLOADING":
                    f_state = "UPLOADING"
                elif f_tr and f_tr["success"] == 1:
                    f_state = "TRANSFERRED"
                elif f_tr and f_tr["success"] == 0:
                    f_state = "FAILED"
                elif f["complete"]:
                    f_state = "DOWNLOADED"
                else:
                    f_state = "DOWNLOADING"

                video_file_states.append(f_state)
                pending_file_rows.append((
                    pipeline_id, task_id, fkey, local_src, tr_dest,
                    cloud_path, fb_strm, fb_pc, fb_csize, fb_csha1,
                    f_size, upload_status, verify_status, f_state, stamp,
                ))

            # 推导任务级状态机（绝不用单文件成功代表整任务成功）
            qb_status = str(t["status"] or "UNKNOWN")
            missing_cnt = int(t["missing_count"] or 0)
            # 已在 qB 中手动删种（MISSING 或 missing_count >= 1）的刷流/历史残留自动归档为 TORRENT_CLEANED，移出「进行中」与「有异常」
            if pipeline_id in dismissed_ids or prev_state in ("TORRENT_CLEANED", "DISMISSED", "ARCHIVED"):
                # 保护用户手工忽略/归档/已清理状态，绝不被周期同步覆盖回滚
                task_state = prev_state if prev_state in ("TORRENT_CLEANED", "DISMISSED", "ARCHIVED") else "TORRENT_CLEANED"
                last_error = ""
            elif qb_status == "MISSING" or missing_cnt >= 1:
                task_state = "TORRENT_CLEANED"
                last_error = ""
            elif prev_state in ("VERIFIED", "LOCAL_CLEANED", "SEEDING"):
                # 已核验/已完成任务绝不被周期同步降级为下载中/待核验/异常
                task_state = prev_state
                if not last_error or "此前误标已清理" not in last_error:
                    last_error = ""
            elif qb_status == "ERROR":
                task_state = "FAILED"
                last_error = "qBittorrent 任务状态异常 (ERROR)"
            elif tr_obs and tr_obs["success"] == 0 and not video_file_states:
                task_state = "FAILED"
                last_error = "MoviePilot 媒体整理失败"
            elif video_file_states and any(s == "FAILED" for s in video_file_states):
                task_state = "FAILED"
                last_error = last_error or "存在上传或校验失败的媒体文件"
            elif video_file_states and all(s == "LOCAL_CLEANED" for s in video_file_states):
                task_state = "SEEDING" if qb_status in ("COMPLETE", "SELECTION_COMPLETE") else "LOCAL_CLEANED"
            elif video_file_states and all(s in ("VERIFIED", "LOCAL_CLEANED") for s in video_file_states):
                task_state = "VERIFIED"
            elif video_file_states and all(s in ("UPLOADED", "VERIFIED", "LOCAL_CLEANED") for s in video_file_states):
                task_state = "UPLOADED"
            elif video_file_states and any(s == "UPLOADING" for s in video_file_states):
                task_state = "UPLOADING"
            elif (
                (video_file_states and all(s in ("TRANSFERRED", "UPLOADING", "UPLOADED", "VERIFIED", "LOCAL_CLEANED") for s in video_file_states))
                or (not video_file_states and tr_obs and tr_obs["success"] == 1)
            ):
                task_state = "TRANSFERRED"
            elif qb_status in ("COMPLETE", "SELECTION_COMPLETE"):
                task_state = "DOWNLOADED"
            else:
                task_state = "DOWNLOADING"

            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, tracker_host,
                    transfer_mode, save_path, state, total_bytes, downloaded_bytes,
                    uploaded_bytes, ratio, seeding_time_sec, estimated_pt_bytes,
                    retry_count, last_error, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
                ON CONFLICT(pipeline_id) DO UPDATE SET
                    work_key=CASE WHEN excluded.work_key<>'' THEN excluded.work_key ELSE pt_pipeline_tasks.work_key END,
                    media_type=CASE WHEN excluded.media_type<>'' THEN excluded.media_type ELSE pt_pipeline_tasks.media_type END,
                    tmdb_id=CASE WHEN excluded.tmdb_id<>'' THEN excluded.tmdb_id ELSE pt_pipeline_tasks.tmdb_id END,
                    title=excluded.title,
                    year=CASE WHEN excluded.year<>'' THEN excluded.year ELSE pt_pipeline_tasks.year END,
                    torrent_task_id=excluded.torrent_task_id,
                    site_name=excluded.site_name,
                    tracker_host=CASE WHEN excluded.tracker_host<>'' THEN excluded.tracker_host ELSE pt_pipeline_tasks.tracker_host END,
                    transfer_mode=CASE WHEN excluded.transfer_mode<>'' THEN excluded.transfer_mode ELSE pt_pipeline_tasks.transfer_mode END,
                    save_path=CASE WHEN excluded.save_path<>'' THEN excluded.save_path ELSE pt_pipeline_tasks.save_path END,
                    state=excluded.state,
                    total_bytes=excluded.total_bytes,
                    downloaded_bytes=excluded.downloaded_bytes,
                    uploaded_bytes=excluded.uploaded_bytes,
                    ratio=excluded.ratio,
                    seeding_time_sec=excluded.seeding_time_sec,
                    estimated_pt_bytes=excluded.estimated_pt_bytes,
                    last_error=CASE
                        WHEN excluded.state='FAILED' THEN excluded.last_error
                        WHEN excluded.last_error LIKE '%此前误标已清理%' THEN excluded.last_error
                        ELSE '' END,
                    updated_at=CASE
                        WHEN pt_pipeline_tasks.state IN ('TORRENT_CLEANED', 'DISMISSED', 'ARCHIVED')
                             AND excluded.state = pt_pipeline_tasks.state
                        THEN pt_pipeline_tasks.updated_at
                        ELSE excluded.updated_at END
                """,
                (
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, task_id, site_name, tracker_host,
                    transfer_mode, save_path, task_state, total_bytes, downloaded_bytes,
                    uploaded_bytes, ratio, seeding_time_sec, estimated_pt_bytes,
                    last_error if (task_state == "FAILED" or "此前误标已清理" in last_error) else "", stamp, stamp,
                ),
            )
            # 已核验文件的 cloud_size 以核验结果为准：账本/STRM 回退值可能是洗版新版
            # 大小，覆盖后会与核验详情打架并误阻清理门禁，故同步时不覆盖。
            for pf_params in pending_file_rows:
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                        cloud_path, strm_path, cloud_pickcode, cloud_size, cloud_sha1,
                        size, upload_status, verify_status, state, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(pipeline_id, file_key) DO UPDATE SET
                        task_id=excluded.task_id,
                        local_src_path=CASE WHEN excluded.local_src_path<>'' THEN excluded.local_src_path ELSE pt_pipeline_files.local_src_path END,
                        transfer_dest_path=CASE WHEN excluded.transfer_dest_path<>'' THEN excluded.transfer_dest_path ELSE pt_pipeline_files.transfer_dest_path END,
                        cloud_path=CASE WHEN excluded.cloud_path<>'' THEN excluded.cloud_path ELSE pt_pipeline_files.cloud_path END,
                        strm_path=CASE WHEN excluded.strm_path<>'' THEN excluded.strm_path ELSE pt_pipeline_files.strm_path END,
                        cloud_pickcode=CASE WHEN excluded.cloud_pickcode<>'' THEN excluded.cloud_pickcode ELSE pt_pipeline_files.cloud_pickcode END,
                        cloud_size=CASE
                            WHEN pt_pipeline_files.verify_status='VERIFIED' THEN pt_pipeline_files.cloud_size
                            WHEN excluded.cloud_size>0 THEN excluded.cloud_size
                            ELSE pt_pipeline_files.cloud_size END,
                        cloud_sha1=CASE WHEN excluded.cloud_sha1<>'' THEN excluded.cloud_sha1 ELSE pt_pipeline_files.cloud_sha1 END,
                        size=CASE WHEN excluded.size>0 THEN excluded.size ELSE pt_pipeline_files.size END,
                        upload_status=excluded.upload_status,
                        state=excluded.state,
                        updated_at=excluded.updated_at
                    """,
                    pf_params,
                )
                synced_files += 1
            synced_tasks += 1

    return {"synced_tasks": synced_tasks, "synced_files": synced_files, "real_115_writes": 0}


def sync_pipeline_upload_projection(store, pipeline_id: str, *, now: int | None = None) -> int:
    """将已有 upload_attempts 终态投影到单条流水线文件，不访问下载器或外部服务。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        return 0
    stamp = int(time() * 1000) if now is None else int(now)
    updated = 0
    with store.write() as db:
        task = db.execute(
            "SELECT torrent_task_id, info_hash FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)
        ).fetchone()
        if task is None or task["torrent_task_id"] is None:
            return 0
        task_id = int(task["torrent_task_id"])
        files = db.execute(
            "SELECT id, file_key, local_src_path, transfer_dest_path FROM pt_pipeline_files WHERE pipeline_id=?",
            (pid,),
        ).fetchall()
        for file in files:
            revision_row = db.execute(
                "SELECT revision FROM task_files WHERE task_id=? AND file_key=? ORDER BY revision DESC LIMIT 1",
                (task_id, str(file["file_key"])),
            ).fetchone()
            attempt = None
            if revision_row is not None:
                attempt = db.execute(
                    """
                    SELECT result, dest FROM upload_attempts
                    WHERE task_id=? AND file_key=? AND revision=?
                    ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                    """,
                    (task_id, str(file["file_key"]), int(revision_row["revision"])),
                ).fetchone()
            if attempt is None:
                sources = [str(file["transfer_dest_path"] or ""), str(file["local_src_path"] or "")]
                mp_rows = db.execute(
                    """
                    SELECT src, dest FROM mp_observations
                    WHERE kind='transfer' AND success=1
                      AND (info_hash=? OR src=? OR dest=?)
                    ORDER BY COALESCE(occurred_at, first_observed) DESC
                    """,
                    (str(task["info_hash"] or ""), str(file["local_src_path"] or ""),
                     str(file["transfer_dest_path"] or "")),
                ).fetchall()
                if len(mp_rows) == 1:
                    sources.extend([str(mp_rows[0]["src"] or ""), str(mp_rows[0]["dest"] or "")])
                for source in dict.fromkeys(sources):
                    if not source:
                        continue
                    attempt = db.execute(
                        """
                        SELECT result, dest FROM upload_attempts
                        WHERE src=?
                        ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                        """,
                        (source,),
                    ).fetchone()
                    if attempt is not None:
                        break
            if attempt is None:
                continue
            dest = str(attempt["dest"] or "")
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET upload_status=?,
                    cloud_path=CASE WHEN ?<>'' THEN ? ELSE cloud_path END,
                    updated_at=?
                WHERE id=?
                """,
                (str(attempt["result"] or "UNKNOWN"), dest, dest, stamp, int(file["id"])),
            )
            updated += 1
    return updated


def _promo_kind_for_task(db, downloader: str, info_hash: str) -> str:
    """判定种子促销来源：'confirmed_free'(明确0x) / 'known_billed'(明确计费倍率) / 'unknown'(无促销记录)。"""
    row = db.execute(
        """
        SELECT multiplier_ppm, raw_volume_factor FROM mp_observations
        WHERE kind='download' AND downloader=? AND info_hash=?
        ORDER BY first_observed DESC LIMIT 1
        """,
        (downloader, info_hash),
    ).fetchone()
    if row is None:
        return "unknown"
    m_ppm = row["multiplier_ppm"]
    raw_f = row["raw_volume_factor"]
    if m_ppm == 0 or (m_ppm is None and raw_f is not None and float(raw_f) == 0.0):
        return "confirmed_free"
    if m_ppm is not None and int(m_ppm) > 0:
        return "known_billed"
    return "unknown"


def _billing_breakdown_for_task(
    db,
    task_id: int | None,
    downloader: str,
    info_hash: str,
    dl: int,
    *,
    count_ordinary_1x: bool = True,
) -> tuple[int, int, int, int, int, bool]:
    """返回单任务严格闭合的下载量拆解：(confirmed_free, billed, unknown, discount_dl, discount_waived, is_estimated)。

    数学闭合不变量（任何分支恒成立）：
        confirmed_free + billed + unknown == dl
    无明确促销证据（pt_usage.attribution!='known' 且 mp_observations.multiplier_ppm 为空）时绝不打折：
    - raw_volume_factor >= 1.0 且开启 count_ordinary_1x：按 100% 计费（不打折）并标注「估算」；
    - 否则（含无记录或无证据的 <1.0 系数）：全部归入 unknown 保持闭合。
    """
    if dl <= 0:
        return 0, 0, 0, 0, 0, False

    # 1. 优先采信逐采样确认的 pt_usage(attribution='known')
    if task_id:
        known_row = db.execute(
            """
            SELECT COALESCE(SUM(u.estimated_bytes), 0) AS est,
                   COALESCE(SUM(u.estimated_remainder), 0) AS rem,
                   COUNT(*) AS cnt
            FROM download_samples s JOIN pt_usage u ON u.sample_id=s.id
            WHERE s.task_id=? AND u.attribution='known'
            """,
            (int(task_id),),
        ).fetchone()
        if known_row and int(known_row["cnt"] or 0) > 0:
            known_est = int(known_row["est"] or 0) + int(known_row["rem"] or 0) // 1_000_000
            if known_est <= 0:
                return dl, 0, 0, 0, 0, False
            billed = min(dl, known_est)
            waived = dl - billed
            return waived, billed, 0, (dl if waived > 0 else 0), waived, False

    # 2. 其次采信 mp_observations 中明确记录的 multiplier_ppm（有促销证据，按估算口径标注）
    obs = db.execute(
        """
        SELECT multiplier_ppm, raw_volume_factor FROM mp_observations
        WHERE kind='download' AND downloader=? AND info_hash=?
        ORDER BY first_observed DESC LIMIT 1
        """,
        (downloader, info_hash),
    ).fetchone()
    if obs is not None:
        m_ppm = obs["multiplier_ppm"]
        raw_f = obs["raw_volume_factor"]
        if m_ppm == 0 or (m_ppm is None and raw_f is not None and float(raw_f) == 0.0):
            return dl, 0, 0, 0, 0, False
        if m_ppm is not None and int(m_ppm) > 0:
            ppm_val = int(m_ppm)
            est_billed = (dl * ppm_val) // 1_000_000
            billed = min(dl, max(0, est_billed))
            waived = dl - billed
            return waived, billed, 0, (dl if waived > 0 else 0), waived, True
        # 普通 1x 种（raw_volume_factor >= 1.0）且开启「普通种按 1 倍算消耗」：不打折，按全额计费并标注「估算」
        if count_ordinary_1x and raw_f is not None and float(raw_f) >= 1.0:
            return 0, dl, 0, 0, 0, True

    # 3. 无明确促销证据（multiplier_ppm 为空且 pt_usage 非 known）：严禁无证据打折，全部归入「未知」保持闭合
    return 0, 0, dl, 0, 0, False


def reset_stats_baseline(store, *, since_ms: int | None = None) -> dict[str, Any]:
    """重置「站点与流量」统计起点（传 0 表示恢复统计全部历史）。"""
    stamp = int(time() * 1000) if since_ms is None else max(0, int(since_ms))
    saved = save_pt_config(store, {"stats_since_ms": stamp})
    return {"stats_since_ms": saved.stats_since_ms, "real_115_writes": 0}


def get_site_contribution_stats(store, *, days: int = 0, site_entries: list[Any] | None = None) -> dict[str, Any]:
    """按 PT 站点聚合统计：统一统计起点与时间窗，保证免费+计费+未知=总下载严格闭合。"""
    days_int = max(0, int(days or 0))
    cfg = load_pt_config(store)
    days_cutoff = int(time() * 1000) - days_int * 86400 * 1000 if days_int > 0 else 0
    stats_since_ms = int(cfg.stats_since_ms or 0)
    effective_cutoff = max(days_cutoff, stats_since_ms)
    domain_map = _load_mp_site_domain_map(site_entries, cfg.tracker_site_aliases)
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {
                "summary": {
                    "site_count": 0, "task_count": 0, "seeding_count": 0,
                    "verified_count": 0, "failed_count": 0, "local_cleaned_count": 0,
                    "torrent_cleaned_count": 0, "total_size_bytes": 0,
                    "downloaded_bytes": 0, "uploaded_bytes": 0, "overall_ratio": 0.0,
                    "estimated_pt_usage_bytes": 0, "billed_download_bytes": 0,
                    "confirmed_free_bytes": 0, "free_download_bytes": 0,
                    "unknown_promo_bytes": 0, "discount_download_bytes": 0,
                    "discount_waived_bytes": 0, "has_estimated_billing": False,
                    "logical_cleanup_bytes": 0, "actual_freed_bytes": 0,
                    "cleanup_run_count": 0,
                },
                "sites": [],
                "state_counts": {},
                "days": days_int,
                "stats_since_ms": stats_since_ms,
                "real_115_writes": 0,
            }
        # 统一归一化秒/毫秒时间戳，取 max(tt.added_at, pt.created_at) 避免 tt.added_at=0/旧值/秒级把起点后入队的任务误剔除
        if effective_cutoff > 0:
            rows = [
                dict(r)
                for r in db.execute(
                    """
                    SELECT pt.* FROM pt_pipeline_tasks pt
                    LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
                    WHERE MAX(
                        CASE WHEN tt.added_at IS NOT NULL AND tt.added_at > 0
                             THEN (CASE WHEN tt.added_at < 10000000000 THEN tt.added_at * 1000 ELSE tt.added_at END)
                             ELSE 0 END,
                        CASE WHEN pt.created_at IS NOT NULL AND pt.created_at > 0
                             THEN (CASE WHEN pt.created_at < 10000000000 THEN pt.created_at * 1000 ELSE pt.created_at END)
                             ELSE 0 END
                    ) >= ?
                    """,
                    (effective_cutoff,),
                ).fetchall()
            ]
        else:
            rows = [dict(r) for r in db.execute("SELECT * FROM pt_pipeline_tasks").fetchall()]

        breakdown_by_pid: dict[str, tuple[int, int, int, int, int, bool]] = {}
        for r in rows:
            sz = int(r.get("total_bytes") or 0)
            st = str(r.get("state") or "UNKNOWN")
            dl = int(r.get("downloaded_bytes") or 0)
            if dl <= 0 and sz > 0 and st in ("VERIFIED", "LOCAL_CLEANED", "TORRENT_CLEANED"):
                dl = sz
            r["_effective_dl"] = dl
            breakdown_by_pid[str(r["pipeline_id"])] = _billing_breakdown_for_task(
                db,
                r.get("torrent_task_id"),
                str(r.get("downloader") or ""),
                str(r.get("info_hash") or ""),
                dl,
                count_ordinary_1x=bool(cfg.count_ordinary_1x),
            )

        # 清理释放空间与任务统计使用同一时间窗 cutoff，消除「腾出空间 >> 总下载」的口径撕裂
        if effective_cutoff > 0:
            cleanup_totals = db.execute(
                """
                SELECT COUNT(*) AS run_cnt,
                       COALESCE(SUM(logical_bytes), 0) AS logical_b,
                       COALESCE(SUM(freed_bytes), 0) AS freed_b
                FROM pt_cleanup_runs
                WHERE mode='live'
                  AND (CASE WHEN created_at > 0 AND created_at < 10000000000 THEN created_at * 1000 ELSE created_at END) >= ?
                """,
                (effective_cutoff,),
            ).fetchone()
        else:
            cleanup_totals = db.execute(
                """
                SELECT COUNT(*) AS run_cnt,
                       COALESCE(SUM(logical_bytes), 0) AS logical_b,
                       COALESCE(SUM(freed_bytes), 0) AS freed_b
                FROM pt_cleanup_runs WHERE mode='live'
                """
            ).fetchone()

    state_counts: dict[str, int] = {}
    by_site: dict[str, dict[str, Any]] = {}
    total_size = 0
    total_dl = 0
    total_ul = 0
    total_billed = 0
    total_confirmed_free = 0
    total_unknown_promo = 0
    total_discount = 0
    total_discount_waived = 0
    summary_has_estimated = False
    seeding_cnt = 0
    verified_cnt = 0
    failed_cnt = 0
    local_cleaned_cnt = 0
    torrent_cleaned_cnt = 0

    for r in rows:
        st = str(r.get("state") or "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1
        sz = int(r.get("total_bytes") or 0)
        dl = int(r.get("_effective_dl") or 0)
        ul = int(r.get("uploaded_bytes") or 0)
        seed_sec = int(r.get("seeding_time_sec") or 0)
        confirmed_free_b, billed_b, unknown_promo_b, discount_b, discount_waived_b, is_est = breakdown_by_pid.get(
            str(r["pipeline_id"]), (0, 0, dl, 0, 0, False),
        )
        if is_est and billed_b > 0:
            summary_has_estimated = True

        total_size += sz
        total_dl += dl
        total_ul += ul
        total_billed += billed_b
        total_confirmed_free += confirmed_free_b
        total_unknown_promo += unknown_promo_b
        total_discount += discount_b
        total_discount_waived += discount_waived_b
        if st in ("SEEDING", "LOCAL_CLEANED", "VERIFIED", "UPLOADED", "TRANSFERRED", "DOWNLOADED") and seed_sec > 0:
            seeding_cnt += 1
        if st in ("VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"):
            verified_cnt += 1
        if st == "LOCAL_CLEANED":
            local_cleaned_cnt += 1
        if st == "TORRENT_CLEANED":
            torrent_cleaned_cnt += 1
        if st in ("FAILED", "BLOCKED"):
            failed_cnt += 1

        sname = resolve_site_display_name(
            str(r.get("site_name") or ""),
            str(r.get("tracker_host") or ""),
            domain_map,
        )
        bucket = by_site.setdefault(sname, {
            "site_name": sname,
            "task_count": 0,
            "seeding_count": 0,
            "failed_count": 0,
            "total_size_bytes": 0,
            "downloaded_bytes": 0,
            "uploaded_bytes": 0,
            "estimated_pt_usage_bytes": 0,
            "billed_download_bytes": 0,
            "confirmed_free_bytes": 0,
            "unknown_promo_bytes": 0,
            "discount_download_bytes": 0,
            "discount_waived_bytes": 0,
            "has_estimated_billing": False,
            "seed_time_sum_sec": 0,
        })
        bucket["task_count"] += 1
        if seed_sec > 0 and st != "TORRENT_CLEANED":
            bucket["seeding_count"] += 1
        if st in ("FAILED", "BLOCKED"):
            bucket["failed_count"] += 1
        bucket["total_size_bytes"] += sz
        bucket["downloaded_bytes"] += dl
        bucket["uploaded_bytes"] += ul
        bucket["estimated_pt_usage_bytes"] += billed_b
        bucket["billed_download_bytes"] += billed_b
        bucket["confirmed_free_bytes"] += confirmed_free_b
        bucket["unknown_promo_bytes"] += unknown_promo_b
        bucket["discount_download_bytes"] += discount_b
        bucket["discount_waived_bytes"] += discount_waived_b
        if is_est and billed_b > 0:
            bucket["has_estimated_billing"] = True
        bucket["seed_time_sum_sec"] += seed_sec

    sites: list[dict[str, Any]] = []
    for b in by_site.values():
        cnt = max(1, b["task_count"])
        b_dl = b["downloaded_bytes"]
        b_ul = b["uploaded_bytes"]
        # 仅按明确计费下载评估分享率风险；历史老种（无促销记录且无计费下载）归为中性 'historical'，绝不刷屏标红
        billed_dl = b["billed_download_bytes"]
        ratio = round(b_ul / b_dl, 3) if b_dl > 0 else 0.0
        billed_ratio = round(b_ul / billed_dl, 3) if billed_dl > 0 else (99.0 if b_ul > 0 else 0.0)
        if billed_dl > 0 and billed_ratio < 0.8:
            ratio_risk = "high"
        elif billed_dl > 0 and billed_ratio < 1.2:
            ratio_risk = "medium"
        elif billed_dl == 0 and b["unknown_promo_bytes"] > 0 and b["confirmed_free_bytes"] == 0:
            ratio_risk = "historical"
        else:
            ratio_risk = "safe"
        sites.append({
            "site_name": b["site_name"],
            "task_count": b["task_count"],
            "seeding_count": b["seeding_count"],
            "failed_count": b["failed_count"],
            "total_size_bytes": b["total_size_bytes"],
            "downloaded_bytes": b_dl,
            "uploaded_bytes": b_ul,
            "estimated_pt_usage_bytes": b["billed_download_bytes"],
            "billed_download_bytes": b["billed_download_bytes"],
            "confirmed_free_bytes": b["confirmed_free_bytes"],
            "free_download_bytes": b["confirmed_free_bytes"],
            "unknown_promo_bytes": b["unknown_promo_bytes"],
            "discount_download_bytes": b["discount_download_bytes"],
            "discount_waived_bytes": b["discount_waived_bytes"],
            "has_estimated_billing": bool(b["has_estimated_billing"]),
            "ratio": ratio,
            "avg_ratio": ratio,
            "conservative_ratio": billed_ratio,
            "ratio_risk": ratio_risk,
            "avg_seed_hours": round((b["seed_time_sum_sec"] / cnt) / 3600.0, 1),
            "total_seed_hours": round(b["seed_time_sum_sec"] / 3600.0, 1),
        })
    sites.sort(key=lambda x: (-x["uploaded_bytes"], -x["downloaded_bytes"], x["site_name"]))

    return {
        "summary": {
            "site_count": len(sites),
            "task_count": len(rows),
            "seeding_count": seeding_cnt,
            "verified_count": verified_cnt,
            "failed_count": failed_cnt,
            "local_cleaned_count": local_cleaned_cnt,
            "torrent_cleaned_count": torrent_cleaned_cnt,
            "total_size_bytes": total_size,
            "downloaded_bytes": total_dl,
            "uploaded_bytes": total_ul,
            "overall_ratio": round(total_ul / total_dl, 3) if total_dl > 0 else 0.0,
            "estimated_pt_usage_bytes": total_billed,
            "billed_download_bytes": total_billed,
            "confirmed_free_bytes": total_confirmed_free,
            "free_download_bytes": total_confirmed_free,
            "unknown_promo_bytes": total_unknown_promo,
            "discount_download_bytes": total_discount,
            "discount_waived_bytes": total_discount_waived,
            "has_estimated_billing": bool(summary_has_estimated),
            "logical_cleanup_bytes": int(cleanup_totals["logical_b"] or 0) if cleanup_totals else 0,
            "actual_freed_bytes": int(cleanup_totals["freed_b"] or 0) if cleanup_totals else 0,
            "cleanup_run_count": int(cleanup_totals["run_cnt"] or 0) if cleanup_totals else 0,
        },
        "sites": sites,
        "state_counts": state_counts,
        "days": days_int,
        "stats_since_ms": stats_since_ms,
        "real_115_writes": 0,
    }


def translate_error_message(raw_error: str, qb_status: str = "", local_paths: list[str] | None = None) -> str:
    """将 qB/MP/校验底层错误翻译为普通用户一眼看懂的大白话说明。"""
    err = str(raw_error or "").strip()
    low = err.lower()
    if "missingfiles" in low or "missing_files" in low:
        return "本地文件已不存在（可能已手动移动或删除），如云端已保存可直接清理该种子"
    if qb_status == "ERROR" or "任务状态异常 (error)" in low:
        paths = [p for p in (local_paths or []) if p]
        if paths and all(not Path(p).exists() for p in paths):
            return "本地文件已不存在（missingFiles），如已上传至 115 可直接在 qB 或空间清理中移除该种子"
        return "qBittorrent 报告任务异常（常见为本地文件被移动/删除、磁盘权限不足或路径失效），请检查下载目录或清理无效种子"
    if "媒体整理失败" in err:
        return "MoviePilot 自动整理未成功，请检查媒体识别或目标目录权限后点重试"
    if "sha1" in low and ("不匹配" in err or "mismatch" in low):
        return "本地文件与 115 云端 SHA1 指纹不一致，建议重新上传后再核验"
    if "403" in low or "429" in low or "风控" in err or "限流" in err:
        return "115 接口触发限流保护，已自动暂停核验，请稍后再试"
    if "strm" in low and ("不存在" in err or "未配置" in err):
        return "本地尚未生成对应的 .strm 文件，请等待 115 助手同步或检查 STRM 目录配置"
    return err or "处理遇到异常，可展开文件明细查看原因或点击重试"


STATE_GROUPS: dict[str, set[str]] = {
    "in_progress": {"DOWNLOADING", "DOWNLOADED", "TRANSFERRED", "UPLOADING"},
    "pending_verify": {"UPLOADED"},
    "done_seeding": {"VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"},
    "abnormal": {"FAILED", "BLOCKED"},
}


def _state_to_group(state: str) -> str:
    st = str(state or "").upper()
    for g, members in STATE_GROUPS.items():
        if st in members:
            return g
    return "in_progress"


def build_progress_steps(state: str, *, cleanup_eligible: bool = False) -> list[dict[str, str]]:
    """生成 4 步直观进度条：下载 -> 传 115 -> 核验完整 -> 可清理。"""
    st = str(state or "").upper()
    if st == "DOWNLOADING":
        statuses = ("active", "pending", "pending", "pending")
    elif st in ("DOWNLOADED", "TRANSFERRED", "UPLOADING"):
        statuses = ("done", "active", "pending", "pending")
    elif st == "UPLOADED":
        statuses = ("done", "done", "active", "pending")
    elif st == "VERIFIED":
        statuses = ("done", "done", "done", "done" if cleanup_eligible else "active")
    elif st in ("LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"):
        statuses = ("done", "done", "done", "done")
    elif st in ("FAILED", "BLOCKED"):
        statuses = ("error", "pending", "pending", "pending")
    else:
        statuses = ("pending", "pending", "pending", "pending")
    labels = ("下载", "传 115", "核验完整", "可清理")
    keys = ("download", "upload", "verify", "cleanup")
    return [{"key": k, "label": l, "status": s} for k, l, s in zip(keys, labels, statuses)]


def _task_replacement_evidence(store, task: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, Any]:
    """任务进度页只读识别资源库中的新版洗版记录，不改变空间清理门禁。

    规则：
    1. DOWNLOADING / SUBSCRIBED 或 qB 活跃下载中任务严禁触发洗版归档；
    2. 必须确实存在对应的旧文件记录；
    3. 剧集必须按 (tmdb_id, season, episode) 逐集精确匹配，禁止按整剧 tmdb_id 跨季误判。
    """
    task_state = str(task.get("state") or "").upper()
    qb_status = str(task.get("qb_status") or "").upper()
    if task_state in {"DOWNLOADING", "SUBSCRIBED"} or qb_status in _QB_ACTIVE_STATES:
        return {"matched": False}
    if not files:
        return {"matched": False}
    try:
        with store.read() as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
            ).fetchone()
            if exists is None:
                return {"matched": False}
            work_key = str(task.get("work_key") or "").strip()
            media_type = str(task.get("media_type") or "").strip().lower()
            tmdb_id = str(task.get("tmdb_id") or "").strip()
            title = str(task.get("title") or "").strip()
            year = str(task.get("year") or "").strip()
            file_ses = [(f, _extract_file_se(f)) for f in files]
            is_tv = media_type == "tv" or any(se is not None for _, se in file_ses)

            if is_tv:
                ep_files = [(f, se) for f, se in file_ses if se is not None]
                if not ep_files:
                    return {"matched": False}
                matched_cloud_path = ""
                for f, se in ep_files:
                    old_cpath = str(f.get("cloud_path") or "").strip()
                    if tmdb_id:
                        rows = db.execute(
                            "SELECT * FROM core_library_ledger WHERE media_type='tv' AND tmdb_id=? AND season=? AND episode=? ORDER BY updated_at DESC",
                            (tmdb_id, se[0], se[1]),
                        ).fetchall()
                    elif title:
                        rows = db.execute(
                            "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND season=? AND episode=? ORDER BY updated_at DESC",
                            (title, se[0], se[1]),
                        ).fetchall()
                    else:
                        rows = []
                    ep_replaced = ""
                    for row in rows:
                        cloud_path = str(row["cloud_path"] or "").strip()
                        strm_st = str(row["strm_status"] or "").lower()
                        if (
                            cloud_path
                            and cloud_path != old_cpath
                            and strm_st in {"present", "valid"}
                            and _se_matches(cloud_path, se)
                        ):
                            ep_replaced = cloud_path
                            break
                    if not ep_replaced:
                        return {"matched": False}
                    if not matched_cloud_path:
                        matched_cloud_path = ep_replaced
                return {
                    "matched": True,
                    "cloud_path": matched_cloud_path,
                    "work_key": work_key,
                    "reason": "同作品对应季集已有新版资源库和 STRM 记录，旧 PT 任务按洗版归档",
                }

            rows = []
            if work_key:
                rows = db.execute("SELECT * FROM core_library_ledger WHERE work_key=? ORDER BY updated_at DESC", (work_key,)).fetchall()
            if not rows and media_type and tmdb_id:
                rows = db.execute("SELECT * FROM core_library_ledger WHERE media_type=? AND tmdb_id=? ORDER BY updated_at DESC", (media_type, tmdb_id)).fetchall()
            if not rows and title:
                rows = db.execute(
                    "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND (?='' OR CAST(year AS TEXT)=?) ORDER BY updated_at DESC",
                    (title, year, year),
                ).fetchall()
            old_paths = {str(f.get("cloud_path") or "").strip() for f in files}
            for row in rows:
                cloud_path = str(row["cloud_path"] or "").strip()
                if cloud_path and cloud_path not in old_paths and str(row["strm_status"] or "").lower() in {"present", "valid"}:
                    return {
                        "matched": True,
                        "cloud_path": cloud_path,
                        "work_key": str(row["work_key"] or work_key),
                        "reason": "同作品已有新版资源库和 STRM 记录，旧 PT 任务按洗版归档",
                    }
    except Exception:
        pass
    return {"matched": False}


def list_pipeline_tasks(
    store,
    *,
    state: str = "",
    group: str = "",
    site: str = "",
    query: str = "",
    search: str = "",
    page: int = 1,
    page_size: int = 50,
    hide_archived: bool = False,
) -> dict[str, Any]:
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {
                "total": 0, "page": page, "page_size": page_size, "total_pages": 0,
                "items": [], "state_counts": {},
                "group_counts": {"all": 0, "in_progress": 0, "pending_verify": 0, "done_seeding": 0, "abnormal": 0},
                "real_115_writes": 0,
            }
        rows = [
            dict(r)
            for r in db.execute(
                """
                SELECT pt.*, tt.status AS qb_status
                FROM pt_pipeline_tasks pt
                LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
                ORDER BY pt.updated_at DESC, pt.pipeline_id ASC
                """
            ).fetchall()
        ]
        files_by_pid: dict[str, list[dict[str, Any]]] = {}
        for f in db.execute("SELECT * FROM pt_pipeline_files ORDER BY id ASC").fetchall():
            fd = dict(f)
            try:
                fd["verify_detail"] = json.loads(fd.get("verify_detail_json") or "{}")
            except Exception:
                fd["verify_detail"] = {}
            files_by_pid.setdefault(fd["pipeline_id"], []).append(fd)
        dismissed_ids = _load_dismissed_ids(db)
        real_cleaned_pids: set[str] = set()
        if _table_exists(db, "pt_cleanup_runs"):
            for run_row in db.execute(
                "SELECT detail_json FROM pt_cleanup_runs WHERE mode='live' ORDER BY created_at DESC LIMIT 200"
            ).fetchall():
                try:
                    details = json.loads(run_row["detail_json"] or "[]")
                except Exception:
                    details = []
                for d in details if isinstance(details, list) else []:
                    if isinstance(d, dict) and d.get("action") == "cleaned" and d.get("pipeline_id"):
                        real_cleaned_pids.add(str(d["pipeline_id"]))

    state_counts: dict[str, int] = {}
    group_counts = {"all": 0, "in_progress": 0, "pending_verify": 0, "done_seeding": 0, "abnormal": 0}
    in_progress_breakdown: dict[str, int] = {}
    archived_hidden_count = 0
    for r in rows:
        st = str(r.get("state") or "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1

    st_filter = str(state or "").strip().upper()
    grp_filter = str(group or "").strip().lower()
    site_filter = str(site or "").strip()
    q_lower = str(search or query or "").strip().lower()

    filtered: list[dict[str, Any]] = []
    for r in rows:
        st = str(r.get("state") or "").upper()
        files = files_by_pid.get(r["pipeline_id"], [])
        r["files"] = files
        r["total_files"] = len(files)
        r["ready_files"] = sum(1 for f in files if str(f.get("verify_status") or "") == "VERIFIED")
        r["cloud_verified_files"] = sum(
            1 for f in files
            if str(f.get("verify_status") or "") == "VERIFIED"
            and str((f.get("verify_detail") or {}).get("mode") or "") != "local_fast"
        )
        r["local_matched_files"] = sum(
            1 for f in files
            if str(f.get("verify_status") or "") == "LOCAL_MATCHED"
            or bool((f.get("verify_detail") or {}).get("local_fast_ready"))
        )
        r["seeding_hours"] = round(int(r.get("seeding_time_sec") or 0) / 3600.0, 1)
        # 任务进度页复用空间清理的最终门禁，避免两套状态逻辑产生冲突。
        try:
            evaluator = globals().get("_cleanup_evaluator")
            if not callable(evaluator):
                raise RuntimeError("清理门禁模块尚未加载")
            cleanup_eval = evaluator(store, str(r["pipeline_id"]), phase="full")
        except Exception as exc:
            cleanup_eval = {
                "eligible": False,
                "summary_reason": f"清理资格暂不可用：{exc}",
                "quick_action": "none",
                "blocked_reasons": [str(exc)],
            }
        r["cleanup_eligible"] = bool(cleanup_eval.get("eligible"))
        r["cleanup_summary_reason"] = str(cleanup_eval.get("summary_reason") or "")
        r["cleanup_blocked_reasons"] = list(cleanup_eval.get("blocked_reasons") or [])
        r["cleanup_gates"] = cleanup_eval.get("gates") or []
        r["verified_count"] = int(cleanup_eval.get("verified_count") or r["ready_files"] or 0)
        r["pending_count"] = int(cleanup_eval.get("pending_count") or 0)
        r["failed_count"] = int(cleanup_eval.get("failed_count") or 0)
        qb_missing = str(r.get("qb_status") or "").upper() in {"MISSING", "UNKNOWN", "ERROR"}
        qb_status = str(r.get("qb_status") or "").upper()
        pid_str = str(r["pipeline_id"])
        # 插件真实执行过清理（pt_cleanup_runs live cleaned）或人工忽略/归档的任务均属终态，不再被 qb_missing 拉回异常
        is_archived_state = (
            st in {"DISMISSED", "ARCHIVED"}
            or pid_str in dismissed_ids
            or (st == "TORRENT_CLEANED" and pid_str in real_cleaned_pids)
        )
        # 自愈：此前被旧版 task_converged 误将 TORRENT_CLEANED 写回 VERIFIED 的已清理项（qB 已缺失、有真实清理记录且非对账恢复）
        if (
            st == "VERIFIED"
            and qb_missing
            and "此前误标已清理" not in str(r.get("last_error") or "")
            and (
                pid_str in real_cleaned_pids
                or (bool(files) and all(int(f.get("local_cleaned") or 0) == 1 for f in files))
            )
        ):
            st = "TORRENT_CLEANED"
            r["state"] = "TORRENT_CLEANED"
            r["last_error"] = ""
            is_archived_state = True
            try:
                with store.write() as db:
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state='TORRENT_CLEANED', last_error='' WHERE pipeline_id=?",
                        (pid_str,),
                    )
            except StoreError:
                pass
        is_settled_state = st in {"VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED", "DISMISSED", "ARCHIVED"}
        dl_complete = (
            qb_status in {"COMPLETE", "SELECTION_COMPLETE"}
            or (
                qb_status == "PAUSED"
                and int(r.get("total_bytes") or 0) > 0
                and int(r.get("downloaded_bytes") or 0) >= int(r.get("total_bytes") or 0)
            )
        )
        # 已完成/已核验/做种中/已清理任务，或已下载完仅暂停做种的任务，绝不被拖回「进行中」
        qb_active = (not is_settled_state) and (not dl_complete) and (qb_status in _QB_ACTIVE_STATES or st in {"DOWNLOADING", "SUBSCRIBED"})
        projection_ids = [
            (str(f.get("cloud_fileid") or "").strip(), str(f.get("cloud_pickcode") or "").strip())
            for f in files
        ]
        file_ids = [item[0] for item in projection_ids]
        pickcodes = [item[1] for item in projection_ids]
        strm_paths_nonempty = [str(f.get("strm_path") or "").strip() for f in files if str(f.get("strm_path") or "").strip()]
        cloud_paths_nonempty = [str(f.get("cloud_path") or "").strip() for f in files if str(f.get("cloud_path") or "").strip()]
        source_paths = {str(f.get("local_src_path") or "").strip() for f in files if f.get("local_src_path")}
        upload_pending = any(str(f.get("upload_status") or "").upper() in {"WAITING", "PENDING", "UNKNOWN", ""} for f in files)
        verify_pending = any(str(f.get("verify_status") or "").upper() == "PENDING" for f in files)
        cross_episode_polluted = any(
            (
                (str(f.get("strm_path") or "").strip() and not _se_matches(str(f.get("strm_path") or ""), _extract_file_se(f)))
                or (str(f.get("cloud_path") or "").strip() and not _se_matches(str(f.get("cloud_path") or ""), _extract_file_se(f)))
            )
            for f in files
        )
        duplicated_paths = (
            not qb_active and len(files) > 1 and len(source_paths) > 1
            and (
                (len(strm_paths_nonempty) > len(set(strm_paths_nonempty)))
                or (len(cloud_paths_nonempty) > len(set(cloud_paths_nonempty)))
            )
        )
        duplicated_projection = (
            (not qb_active and cross_episode_polluted)
            or duplicated_paths
            or (
                not qb_active and len(files) > 1 and len(source_paths) > 1
                and not upload_pending and not verify_pending
                and all(int(f.get("cloud_size") or 0) > 0 for f in files)
                and (
                    any(value and file_ids.count(value) > 1 for value in file_ids)
                    or any(value and pickcodes.count(value) > 1 for value in pickcodes)
                )
            )
        )
        if duplicated_projection:
            for f in files:
                f["cloud_fileid"] = ""
                f["cloud_pickcode"] = ""
                f["cloud_size"] = 0
                f["cloud_sha1"] = ""
                detail = f.get("verify_detail") if isinstance(f.get("verify_detail"), dict) else {}
                f["verify_detail"] = {**detail, "needs_reverify": True}
        r["needs_reverify"] = bool(duplicated_projection)
        r["data_quality_reason"] = (
            "检测到多个文件复用同一云端文件证据，必须重新核验"
            if duplicated_projection else ""
        )
        replacement = {"matched": False} if (qb_active or is_archived_state) else _task_replacement_evidence(store, r, files)
        r["replacement_evidence"] = replacement
        r["replacement_archived"] = bool(replacement.get("matched"))
        if r["replacement_archived"]:
            r["last_error"] = ""
            archive_note = "该作品已被更高版本洗版替换，资源库与STRM已指向新版，旧PT记录已自动归档"
            for f in files:
                detail = f.get("verify_detail") if isinstance(f.get("verify_detail"), dict) else {}
                f["verify_detail"] = {
                    **detail,
                    "replacement_archived": True,
                    "replacement_note": archive_note,
                    "reasons": [],
                }
        # F07：只读任务列表查询严禁自动修改数据库状态或抹去原 last_error；
        # 仅在前端展示层判断归档/分组，收敛写库交由显式核验/对账流程完成。
        task_converged = False
        healed_from_abnormal = False

        grp = _state_to_group(st)
        if qb_active:
            # 下载状态优先于上传/核验计数，下载未完成绝不归入异常。
            grp = "in_progress"
        elif is_archived_state:
            # 已忽略/已清理归档任务不再被 qb_missing 拉回「有异常」。
            grp = "done_seeding"
        elif duplicated_projection:
            grp = "pending_verify"
        elif r["cleanup_eligible"] or task_converged or healed_from_abnormal:
            grp = "done_seeding"
        elif r["replacement_archived"]:
            grp = "done_seeding"
        elif st in ("FAILED", "BLOCKED"):
            grp = "abnormal"
        elif len(files) > 0 and qb_missing and r["ready_files"] == 0:
            # qB 已删种且完全缺少已就绪云端/STRM 证据（且非正常归档/洗版）归为异常
            grp = "abnormal"
        elif st in ("VERIFIED", "LOCAL_CLEANED", "SEEDING"):
            # 已核验/做种中任务不得仅因 ready_files==0 被误算进「有异常」
            grp = "done_seeding"
        # hide_archived=True（前端任务进度默认）：已清理终态（TORRENT_CLEANED 且非异常）与已忽略/归档任务
        # 彻底从「全部」与「保种中·已完成」隐藏，点「忽略/移除」后刷新不再出现。
        is_hidden_archived = (
            hide_archived
            and grp != "abnormal"
            and (
                is_archived_state
                or st in {"TORRENT_CLEANED", "DISMISSED", "ARCHIVED"}
                or pid_str in dismissed_ids
            )
        )
        if is_hidden_archived:
            archived_hidden_count += 1
            continue

        group_counts["all"] = group_counts.get("all", 0) + 1
        group_counts[grp] = group_counts.get(grp, 0) + 1
        if grp == "in_progress":
            in_progress_breakdown[st] = in_progress_breakdown.get(st, 0) + 1
        if st_filter and st != st_filter:
            continue
        if site_filter and str(r.get("site_name") or "") != site_filter:
            continue
        if q_lower:
            hay = f"{r.get('title','')} {r.get('info_hash','')} {r.get('tmdb_id','')} {r.get('site_name','')}".lower()
            if q_lower not in hay:
                continue
        if grp_filter and grp_filter != "all" and grp != grp_filter:
            continue
        r["friendly_group"] = grp
        r["progress_steps"] = build_progress_steps(r["state"], cleanup_eligible=r["cleanup_eligible"] or r["replacement_archived"] or task_converged)
        if grp == "abnormal":
            r["progress_steps"] = build_progress_steps("FAILED")
        local_paths = [str(f.get("local_src_path") or "") for f in files if f.get("local_src_path")]
        r["untransferred_files"] = _detect_untransferred_files(r, files, now_ms=int(time() * 1000))
        r["untransferred_count"] = len(r["untransferred_files"])
        if r["untransferred_count"] > 0:
            sample_names = [u["name"] for u in r["untransferred_files"][:3]]
            more_tip = f" 等 {r['untransferred_count']} 个文件" if r["untransferred_count"] > 3 else ""
            r["untransferred_warning"] = (
                f"检测到 {r['untransferred_count']} 个已下载视频文件未被 MP 整理/上传（可能漏整理）："
                f"{'、'.join(sample_names)}{more_tip}"
            )
            untr_map = {u["file_key"]: u["reason"] for u in r["untransferred_files"]}
            for f in files:
                fk = str(f.get("file_key") or "")
                if fk in untr_map:
                    f["untransferred"] = True
                    f["untransferred_reason"] = untr_map[fk]
        else:
            r["untransferred_warning"] = ""
        if task_converged or is_archived_state or r["replacement_archived"]:
            r["friendly_error"] = ""
        elif r["needs_reverify"]:
            r["friendly_error"] = r["data_quality_reason"]
        elif grp == "abnormal":
            file_reasons: list[str] = []
            for f in files:
                det = f.get("verify_detail") if isinstance(f.get("verify_detail"), dict) else {}
                for rsn in (det.get("reasons") or []):
                    txt = str(rsn or "").strip()
                    if txt and txt not in file_reasons:
                        file_reasons.append(txt)
            translated = translate_error_message(
                str(r.get("last_error") or ""),
                str(r.get("qb_status") or ""),
                local_paths,
            ) if (r.get("last_error") or local_paths) else ""
            r["friendly_error"] = (
                translated
                or ("；".join(file_reasons[:2]) if file_reasons else "")
                or r["cleanup_summary_reason"]
                or "任务异常，请展开文件明细查看具体原因后点重试或忽略移除"
            )
        elif st in ("FAILED", "BLOCKED") or r.get("last_error"):
            r["friendly_error"] = translate_error_message(
                str(r.get("last_error") or ""),
                str(r.get("qb_status") or ""),
                local_paths,
            )
        else:
            r["friendly_error"] = ""
        filtered.append(r)

    total = len(filtered)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "items": filtered[start:start + page_size],
        "state_counts": state_counts,
        "group_counts": group_counts,
        "in_progress_breakdown": in_progress_breakdown,
        "archived_hidden_count": archived_hidden_count,
        "real_115_writes": 0,
    }


def list_failed_tasks(store, *, limit: int = 50) -> dict[str, Any]:
    data = list_pipeline_tasks(store, state="FAILED", page=1, page_size=100)
    blocked = list_pipeline_tasks(store, state="BLOCKED", page=1, page_size=100)
    items = list(data["items"]) + list(blocked["items"])
    items.sort(key=lambda r: -int(r.get("updated_at") or 0))
    items = items[: max(1, int(limit or 50))]
    return {"total": len(items), "items": items, "real_115_writes": 0}


def retry_pipeline_task(store, pipeline_id: str, *, now: int | None = None) -> dict[str, Any]:
    """重置失败/阻塞任务的错误并增加重试计数，供下一轮校验或采集安全重跑。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError(f"未找到任务: {pid}")
        files = db.execute("SELECT id, upload_status, verify_status FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchall()
        has_uploaded = any(f["upload_status"] == "SUCCESS" for f in files)
        next_state = "UPLOADED" if has_uploaded else "DOWNLOADED"
        db.execute(
            """
            UPDATE pt_pipeline_files
            SET verify_status=CASE WHEN verify_status='FAILED' THEN 'PENDING' ELSE verify_status END,
                state=CASE WHEN state='FAILED' AND upload_status='SUCCESS' THEN 'UPLOADED'
                           WHEN state='FAILED' THEN 'DOWNLOADED' ELSE state END,
                updated_at=?
            WHERE pipeline_id=?
            """,
            (stamp, pid),
        )
        db.execute(
            """
            UPDATE pt_pipeline_tasks
            SET state=?, retry_count=retry_count+1, last_error='', updated_at=?
            WHERE pipeline_id=?
            """,
            (next_state, stamp, pid),
        )
        dismissed_ids = _load_dismissed_ids(db)
        if pid in dismissed_ids:
            dismissed_ids.discard(pid)
            _save_dismissed_ids(db, dismissed_ids, stamp)
        updated = dict(db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone())
    return {"task": updated, "real_115_writes": 0}


def dismiss_pipeline_task(store, pipeline_id: str, *, now: int | None = None) -> dict[str, Any]:
    """手动忽略/清除已处理或不再关心的异常任务记录，将其移出「有异常」列表。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError(f"未找到任务: {pid}")
        db.execute(
            """
            UPDATE pt_pipeline_tasks
            SET state='TORRENT_CLEANED', last_error='', updated_at=?
            WHERE pipeline_id=?
            """,
            (stamp, pid),
        )
        dismissed_ids = _load_dismissed_ids(db)
        dismissed_ids.add(pid)
        _save_dismissed_ids(db, dismissed_ids, stamp)
        updated = dict(db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone())
    return {"task": updated, "dismissed": True, "real_115_writes": 0}


def dismiss_abnormal_tasks(store, *, now: int | None = None) -> dict[str, Any]:
    """一键忽略全部已删种/本地文件缺失类异常任务，移出「有异常」列表。"""
    stamp = int(time() * 1000) if now is None else int(now)
    abnormal = list_pipeline_tasks(store, group="abnormal", page=1, page_size=10000)
    missing_markers = ("missingfiles", "missing_files", "已不存在", "不存在", "已删除", "任务状态异常 (error)")
    target_ids: list[str] = []
    for item in abnormal.get("items") or []:
        st = str(item.get("state") or "").upper()
        qb_st = str(item.get("qb_status") or "").upper()
        if st in {"DISMISSED", "ARCHIVED", "DOWNLOADING", "SUBSCRIBED"} or qb_st in _QB_ACTIVE_STATES:
            continue
        files = item.get("files") or []
        local_paths = [str(f.get("local_src_path") or "").strip() for f in files if str(f.get("local_src_path") or "").strip()]
        all_local_missing = bool(local_paths) and all(not Path(p).exists() for p in local_paths)
        err_text = f"{item.get('last_error') or ''} {item.get('friendly_error') or ''}".lower()
        is_deleted_or_missing = (
            qb_st in {"MISSING", "UNKNOWN", "ERROR"}
            or st == "TORRENT_CLEANED"
            or item.get("torrent_task_id") is None
            or all_local_missing
            or any(m in err_text for m in missing_markers)
        )
        if is_deleted_or_missing:
            target_ids.append(str(item["pipeline_id"]))

    if target_ids:
        with store.write() as db:
            for pid in target_ids:
                db.execute(
                    """
                    UPDATE pt_pipeline_tasks
                    SET state='TORRENT_CLEANED', last_error='', updated_at=?
                    WHERE pipeline_id=?
                    """,
                    (stamp, pid),
                )
            dismissed_ids = _load_dismissed_ids(db)
            dismissed_ids.update(target_ids)
            _save_dismissed_ids(db, dismissed_ids, stamp)
    return {
        "dismissed_count": len(target_ids),
        "pipeline_ids": target_ids,
        "real_115_writes": 0,
    }


def _detect_untransferred_files(
    task: dict[str, Any],
    files: list[dict[str, Any]],
    *,
    now_ms: int | None = None,
    stale_seconds: int = 600,
) -> list[dict[str, Any]]:
    """检测已完成下载但未被 MP 整理且未上传的视频文件（如西部世界 S03E04 源文件存在 nlink=1 但 link/115 均缺失）。"""
    st = str(task.get("state") or "").upper()
    if st in {"VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED", "DISMISSED", "ARCHIVED", "DOWNLOADING", "SUBSCRIBED"}:
        return []
    qb_status = str(task.get("qb_status") or "").upper()
    total_bytes = int(task.get("total_bytes") or 0)
    downloaded_bytes = int(task.get("downloaded_bytes") or 0)
    dl_complete = (
        qb_status in {"COMPLETE", "SELECTION_COMPLETE"}
        or (total_bytes > 0 and downloaded_bytes >= total_bytes)
        or st in {"DOWNLOADED", "TRANSFERRED", "UPLOADING", "UPLOADED"}
    )
    if not dl_complete or not files:
        return []

    has_sibling_progressed = any(
        bool(str(f.get("transfer_dest_path") or "").strip())
        or bool(str(f.get("cloud_path") or "").strip())
        or str(f.get("upload_status") or "").upper() == "SUCCESS"
        or str(f.get("verify_status") or "").upper() == "VERIFIED"
        for f in files
    )
    now_val = int(time() * 1000) if now_ms is None else int(now_ms)
    updated_at = int(task.get("updated_at") or task.get("created_at") or 0)
    is_stale = updated_at > 0 and (now_val - updated_at) >= max(0, int(stale_seconds)) * 1000

    untransferred: list[dict[str, Any]] = []
    for f in files:
        if str(f.get("upload_status") or "").upper() == "SUCCESS":
            continue
        if str(f.get("verify_status") or "").upper() == "VERIFIED":
            continue
        if int(f.get("local_cleaned") or 0) == 1:
            continue
        if str(f.get("transfer_dest_path") or "").strip():
            continue
        if str(f.get("cloud_path") or "").strip():
            continue
        if str(f.get("strm_path") or "").strip():
            continue
        src_path = str(f.get("local_src_path") or "").strip()
        src_exists = False
        nlink: int | None = None
        if src_path:
            try:
                p = Path(src_path)
                if p.is_file():
                    src_exists = True
                    nlink = int(p.stat().st_nlink)
            except OSError:
                pass
        # 强证据：(1) 源文件存在且 nlink==1（未被硬链整理）；或 (2) 同任务其他文件已整理/上传而此文件无任何整理/上传记录；或 (3) 已完成超阈值仍无整理记录
        if (src_exists and nlink == 1) or has_sibling_progressed or is_stale:
            fname = PurePosixPath(src_path or str(f.get("file_key") or "")).name
            if src_exists and nlink == 1:
                reason = "源文件已下载完成(nlink=1)，但未被 MP 硬链整理且未上传 115"
            elif has_sibling_progressed:
                reason = "同任务其他文件已整理/上传，但此文件无 MP 整理与 115 上传记录"
            else:
                reason = "下载完成超过 10 分钟仍无 MP 整理记录"
            untransferred.append({
                "file_id": int(f.get("id") or 0),
                "file_key": str(f.get("file_key") or ""),
                "name": fname,
                "local_src_path": src_path,
                "exists": src_exists,
                "nlink": nlink,
                "size": int(f.get("size") or 0),
                "reason": reason,
            })
    return untransferred


def _default_mp_transfer_runner(task: dict[str, Any], file_info: dict[str, Any]) -> tuple[bool, str]:
    """调用 MoviePilot 原生 TransferChain().manual_transfer 对漏整理的单个本地源文件执行补整理。"""
    src_path = str(file_info.get("local_src_path") or "").strip()
    if not src_path or not Path(src_path).is_file():
        return False, f"本地源文件不存在或不可访问: {src_path or '(空)'}"
    try:
        from app.chain.transfer.facade import TransferChain
        from app.schemas.file import FileItem
        from app.schemas.types import MediaSource, MediaType
    except Exception as exc:
        return False, f"MoviePilot 原生 TransferChain 不可用: {exc}"

    p = Path(src_path)
    try:
        fsize = int(p.stat().st_size)
    except OSError:
        fsize = int(file_info.get("size") or 0)
    fileitem = FileItem(
        storage="local",
        type="file",
        path=src_path,
        name=p.name,
        basename=p.stem,
        extension=p.suffix.lstrip("."),
        size=fsize,
    )
    tmdb_id = str(task.get("tmdb_id") or "").strip()
    media_type_raw = str(task.get("media_type") or "").strip().lower()
    mtype = None
    if media_type_raw == "tv":
        mtype = getattr(MediaType, "TV", None)
    elif media_type_raw == "movie":
        mtype = getattr(MediaType, "MOVIE", None)
    se = _extract_season_episode(p.name)
    season = se[0] if (se is not None and media_type_raw == "tv") else None
    try:
        chain = TransferChain()
        ok, msg = chain.manual_transfer(
            fileitem=fileitem,
            media_source=MediaSource.TMDB if tmdb_id else None,
            media_id=tmdb_id or None,
            mtype=mtype,
            season=season,
            force=True,
            background=False,
            downloader=str(task.get("downloader") or "") or None,
            download_hash=str(task.get("info_hash") or "") or None,
        )
        return bool(ok), str(msg or "")
    except Exception as exc:
        return False, f"调用 MP 补整理异常: {exc}"


def retransfer_untransferred_files(
    store,
    pipeline_id: str,
    *,
    transfer_runner=None,
    file_keys: list[str] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """检测并触发 MoviePilot 原生补整理，解决已下载完成但被 MP 漏整理的单个视频文件。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)
    with store.read() as db:
        row = db.execute(
            """
            SELECT t.*, tt.status AS qb_status
            FROM pt_pipeline_tasks t
            LEFT JOIN torrent_tasks tt ON tt.id = t.torrent_task_id
            WHERE t.pipeline_id=?
            """,
            (pid,),
        ).fetchone()
        if row is None:
            raise ValueError(f"未找到任务: {pid}")
        task = dict(row)
        files = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? ORDER BY id ASC",
                (pid,),
            ).fetchall()
        ]

    untransferred = _detect_untransferred_files(task, files, now_ms=stamp, stale_seconds=0)
    if file_keys:
        allowed = {str(k) for k in file_keys}
        untransferred = [u for u in untransferred if u["file_key"] in allowed]

    runner = transfer_runner or _default_mp_transfer_runner
    results: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    for u in untransferred:
        ok, msg = runner(task, u)
        if ok:
            succeeded += 1
        else:
            failed += 1
        results.append({
            "file_key": u["file_key"],
            "name": u["name"],
            "local_src_path": u["local_src_path"],
            "ok": bool(ok),
            "message": str(msg or ("补整理已触发完成" if ok else "补整理失败")),
        })

    if succeeded > 0:
        try:
            with store.write() as db:
                db.execute(
                    "UPDATE pt_pipeline_tasks SET updated_at=? WHERE pipeline_id=?",
                    (stamp, pid),
                )
        except StoreError:
            pass

    return {
        "pipeline_id": pid,
        "detected": len(untransferred),
        "triggered": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
        "real_115_writes": 0,
    }
