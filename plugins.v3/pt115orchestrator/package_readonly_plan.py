"""145 项只读索引到可审计整理计划的端到端只读业务转换。

严格遵守只读边界：
- 不发起任何 115 网络读取或写入（writes=0, file_content_reads=0）。
- 复用 package_identity / package_duplicates / package_cross / package_versions / package_preflight。
- 旧刮削附件（NFO/海报/背景/STRM）默认忽略且不删除，正片按逐项证据生成可审计计划。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
import re
import sqlite3
from time import time

from . import package_cross as cross
from . import package_duplicates as dup
from . import package_identity as identity_mod
from . import package_preflight as preflight_mod
from . import package_quality as quality_mod
from . import package_titles as titles_mod
from . import package_versions as versions_mod
from .package_groups import _AUDIO, _SUBTITLES, _VIDEOS

_IGNORED_METADATA = {"nfo", "jpg", "jpeg", "png", "webp", "bmp", "gif", "tbn", "strm"}
_EXTRA_VIDEOS = {"ts", "m2ts", "flv", "wmv", "rmvb", "iso"}
_VIDEO_EXTS = _VIDEOS | _EXTRA_VIDEOS
_ATTACHMENT_EXTS = _SUBTITLES | _AUDIO
_SHA1_RE = re.compile(r"^[a-fA-F0-9]{40}$")
_DEFAULT_TARGETS = {
    "movie": "/PT115测试/媒体库/电影",
    "tv": "/PT115测试/媒体库/电视剧",
}


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _parse_sha1(value: object) -> str | None:
    if isinstance(value, str) and _SHA1_RE.fullmatch(value.strip()):
        return value.strip().lower()
    return None


def _file_role(name: str) -> str:
    ext = PurePosixPath(name).suffix.lstrip(".").lower()
    if ext in _VIDEO_EXTS:
        return "video"
    if ext in _IGNORED_METADATA:
        return "ignored_metadata"
    if ext in _ATTACHMENT_EXTS:
        return "attachment"
    return "other"


def _infer_media_type(path: str, clue: dict, override: dict | None = None) -> str | None:
    if override and override.get("media_type") in ("movie", "tv"):
        return override["media_type"]
    if clue["seasons"] or clue["episodes"] or "/电视剧/" in path or "/剧集/" in path:
        return "tv"
    if "/电影/" in path:
        return "movie"
    return None


def _build_quality(path: str, name: str, size: int | None, override: dict | None = None) -> dict:
    parent_name = PurePosixPath(path).parent.name
    fn_hints = quality_mod.hints(name)
    dir_hints = quality_mod.hints(parent_name) if parent_name else {}
    sources: dict[str, dict] = {
        "index": {"size_bytes": [size]} if size is not None else {},
        "filename": fn_hints,
        "directory": dir_hints,
    }
    if override and isinstance(override.get("ffprobe"), dict):
        sources["ffprobe"] = dict(override["ffprobe"])
    conflicts: list[str] = []
    if override and override.get("quality_conflicts"):
        conflicts.extend(str(c) for c in override["quality_conflicts"])
    # 仅文件名与目录对单值分辨率产生明确矛盾时记录质量冲突。
    fn_heights = set(fn_hints.get("height", ()))
    dir_heights = set(dir_hints.get("height", ()))
    if fn_heights and dir_heights and fn_heights != dir_heights:
        conflicts.append("height")
    external_subtitles = list(override.get("external_subtitles") or []) if override else []
    return {
        "sources": sources,
        "conflicts": sorted(set(conflicts)),
        "external_subtitles": external_subtitles,
    }


def _relative_to_root(path: str) -> str:
    parts = [p for p in PurePosixPath(path).parts if p != "/"]
    if len(parts) > 3:
        return "/".join(parts[3:])
    return parts[-1] if parts else path


def _resolve_identity(
    path: str,
    clue: dict,
    media_type: str | None,
    override: dict | None,
) -> tuple[bool, str | None, str | None, str, int | None, int | None, int | None, list[int], list[str]]:
    title = (
        (override or {}).get("title")
        or clue.get("cn_name")
        or clue.get("en_name")
        or clue.get("original_title")
        or PurePosixPath(path).stem
    )
    year = (override or {}).get("year")
    if year is None and len(clue["years"]) == 1:
        year = clue["years"][0]
    season = (override or {}).get("season")
    if season is None and len(clue["seasons"]) == 1:
        season = clue["seasons"][0]
    episodes_list: list[int] = list((override or {}).get("episodes") or [])
    episode = (override or {}).get("episode")
    if not episodes_list and episode is not None:
        episodes_list = [episode]
    elif not episodes_list and clue["episodes"]:
        episodes_list = list(clue["episodes"])
    if episode is None and len(episodes_list) == 1:
        episode = episodes_list[0]

    candidates: list[identity_mod.Candidate] = []
    if override and override.get("candidates"):
        for cand in override["candidates"]:
            if isinstance(cand, identity_mod.Candidate):
                candidates.append(cand)
            elif isinstance(cand, dict):
                candidates.append(identity_mod.Candidate(
                    name=str(cand.get("name") or title),
                    source=cand.get("source"),
                    media_type=cand.get("media_type"),
                    native_id=str(cand["native_id"]) if cand.get("native_id") is not None else None,
                    year=cand.get("year"),
                ))
    elif override and override.get("tmdb_id") is not None:
        candidates.append(identity_mod.Candidate(
            name=str(title),
            source=override.get("source", "tmdb"),
            media_type=media_type,
            native_id=str(override["tmdb_id"]),
            year=year,
        ))
    elif clue["tmdb_ids"]:
        for tid in clue["tmdb_ids"]:
            candidates.append(identity_mod.Candidate(
                name=str(title),
                source="tmdb",
                media_type=media_type,
                native_id=str(tid),
                year=year,
            ))

    if not candidates:
        reasons = ["no_candidate"]
        if media_type not in ("movie", "tv"):
            reasons.append("type_unknown")
        if year is None:
            reasons.append("year_unknown")
        return False, media_type, None, str(title), year, season, episode, episodes_list, sorted(set(reasons))

    checked = identity_mod.compare(tuple(candidates))
    if checked.work_key is None:
        return False, media_type, None, str(title), year, season, episode, episodes_list, list(checked.reasons)
    _, resolved_type, resolved_id = checked.work_key
    reasons: list[str] = []
    if year is None:
        reasons.append("year_unknown")
    if resolved_type == "tv" and (season is None or not episodes_list):
        reasons.append("episode_unknown")
    confirmed = not reasons
    return confirmed, resolved_type, resolved_id, str(title), year, season, episode, episodes_list, reasons


def _propose_target(
    row: dict,
    target_roots: dict[str, str],
    override: dict | None,
) -> tuple[str, list[str]]:
    if override and override.get("target"):
        return str(override["target"]), []
    if row["file_role"] != "video":
        return "", []
    if not row["identity_confirmed"] or row["media_type"] not in ("movie", "tv") or not row["tmdb_id"]:
        return "", ["身份待确认"]
    media_type = row["media_type"]
    root = target_roots.get(media_type, _DEFAULT_TARGETS[media_type]).rstrip("/")
    title = row["title"]
    year = row["year"]
    ext = PurePosixPath(row["name"]).suffix
    base = f"{title} ({year})"
    if media_type == "tv":
        season = row["season"]
        episode = row["episode"]
        if season is None or episode is None:
            return "", ["身份待确认"]
        return f"{root}/{base}/Season {season}/{title} - S{season:02d}E{episode:02d}{ext}", []
    height = row["traits"].get("height", [])
    suffix = f" - {height[0]}p" if height else ""
    return f"{root}/{base}/{base}{suffix}{ext}", []


def _normalize_record(raw: dict, role: str, identities: dict[str, dict], target_roots: dict[str, str]) -> dict:
    object_id = raw.get("id", raw.get("object_id", raw.get("provider_id")))
    provider_id = str(raw.get("provider_id") or object_id)
    path = str(raw.get("path") or raw.get("original_path") or "")
    name = str(raw.get("name") or PurePosixPath(path).name)
    size = _parse_int(raw.get("size"))
    sha1 = _parse_sha1(raw.get("sha1"))
    file_role = _file_role(name)
    override = identities.get(str(object_id)) or identities.get(provider_id)
    rel_path = _relative_to_root(path)
    clue = titles_mod.clues(Path(rel_path))
    inferred_type = _infer_media_type(path, clue, override)
    confirmed, media_type, tmdb_id, title, year, season, episode, episodes_list, id_reasons = _resolve_identity(
        path, clue, inferred_type, override,
    )
    quality = _build_quality(path, name, size, override)
    traits = dup.traits(quality)
    if override and isinstance(override.get("traits"), dict):
        traits.update(override["traits"])
    record = {
        "object_id": object_id,
        "provider_id": provider_id,
        "alias": f"{'lib' if role == 'library' else 'pkg'}-{object_id}",
        "role": role,
        "file_role": file_role,
        "path": path,
        "relative_path": rel_path,
        "name": name,
        "size": size,
        "sha1": sha1,
        "content_known": bool(sha1 and size is not None),
        "has_pickcode": bool(raw.get("has_pickcode")),
        "identity_confirmed": confirmed,
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "title": title,
        "title_key": identity_mod.title_key(title),
        "year": year,
        "season": season,
        "episode": episode,
        "episodes": episodes_list,
        "identity_reasons": id_reasons,
        "path_clues": clue,
        "quality": quality,
        "traits": traits,
        "override": override or {},
        "version_review": bool((override or {}).get("version_review", False)),
        "protected": bool((override or {}).get("protected", False)),
    }
    target_path, target_issues = _propose_target(record, target_roots, override)
    record["target"] = {
        "path": target_path,
        "conflicts": list(target_issues),
        "included": bool(target_path and not target_issues),
        "bytes": size or 0,
        "cross_library": "双库快照已比对",
    }
    record["suggestion"] = {
        "label": "建议入库" if record["target"]["included"] else "等待人工确认",
        "reasons": ["初始评估"],
        "manual_review": not record["target"]["included"],
        "review": not record["target"]["included"],
        "protected": record["protected"],
        "points": {},
    }
    return record


def _suspected_signature(row: dict) -> tuple | None:
    if row["file_role"] != "video":
        return None
    pending = dup.pending_key(row)
    if pending is not None:
        return ("movie", *pending)
    if row["title_key"] and len(row["title_key"]) >= 2 and not row["title_key"].isdecimal():
        if row["media_type"] == "tv":
            return ("tv", row["title_key"], row["year"])
        if row["year"]:
            return (row["media_type"] or "movie", row["title_key"], row["year"])
    return None


def convert_readonly_index(
    package_items: list[dict],
    library_items: list[dict],
    *,
    identities: dict[str, dict] | None = None,
    allowed_prefixes: tuple[str, ...] = ("/PT115测试/媒体库/", "/影视资源/"),
    target_roots: dict[str, str] | None = None,
    realtime_source_verified: bool = False,
    target_authorized: bool = False,
) -> dict:
    """将只读索引（待处理资源包 + 现有媒体库）转换为逐项可审计整理计划。"""
    id_map = {str(k): v for k, v in (identities or {}).items()}
    roots = dict(_DEFAULT_TARGETS)
    if target_roots:
        roots.update(target_roots)

    pkg_files_raw = [x for x in package_items if x.get("kind", "file") == "file"]
    lib_files_raw = [x for x in library_items if x.get("kind", "file") == "file"]

    pkg_rows = [_normalize_record(x, "package", id_map, roots) for x in pkg_files_raw]
    lib_rows = [_normalize_record(x, "library", id_map, roots) for x in lib_files_raw]

    # 1. 建立 SHA1+大小精确索引、同 SHA1 大小冲突索引、正式库作品/疑似索引与已占用路径。
    sha1_sizes: dict[str, set[int]] = defaultdict(set)
    lib_exact: dict[tuple[str, int], list[dict]] = defaultdict(list)
    pkg_exact: dict[tuple[str, int], list[dict]] = defaultdict(list)
    lib_works: dict[tuple[str, str], list[dict]] = defaultdict(list)
    pkg_works: dict[tuple[str, str], list[dict]] = defaultdict(list)
    lib_suspects: dict[tuple, list[dict]] = defaultdict(list)
    pkg_suspects: dict[tuple, list[dict]] = defaultdict(list)
    occupied_paths: set[str] = set()

    for row in lib_rows:
        if row["path"]:
            occupied_paths.add(row["path"])
        if row["sha1"] and row["size"] is not None:
            sha1_sizes[row["sha1"]].add(row["size"])
            lib_exact[(row["sha1"], row["size"])].append(row)
        work_key = dup.identity(row)
        if work_key:
            lib_works[work_key[:2]].append(row)
        sig = _suspected_signature(row)
        if sig:
            lib_suspects[sig].append(row)

    target_counts = Counter(row["target"]["path"] for row in pkg_rows if row["target"]["path"])
    for row in pkg_rows:
        if row["sha1"] and row["size"] is not None:
            sha1_sizes[row["sha1"]].add(row["size"])
            pkg_exact[(row["sha1"], row["size"])].append(row)
        work_key = dup.identity(row)
        if work_key:
            pkg_works[work_key[:2]].append(row)
        sig = _suspected_signature(row)
        if sig:
            pkg_suspects[sig].append(row)

    # 2. 逐项完成查重、跨库比较、版本建议和预检行构造。
    preflight_inputs: list[dict] = []
    output_items: list[dict] = []

    for row in pkg_rows:
        oid = row["object_id"]
        sha1, size = row["sha1"], row["size"]
        size_conflict = bool(sha1 and len(sha1_sizes[sha1]) > 1)
        incomplete = not row["content_known"] or size_conflict

        lib_exact_peers = lib_exact.get((sha1, size), []) if (sha1 and size is not None and not size_conflict) else []
        pkg_exact_peers = [p for p in (pkg_exact.get((sha1, size), []) if (sha1 and size is not None and not size_conflict) else [])
                           if p["object_id"] != oid]
        exact_aliases = [p["alias"] for p in lib_exact_peers]

        hits: list[dict] = []
        issues: set[str] = set(row["identity_reasons"])
        if size_conflict:
            issues.add("size_conflict")
        if not row["content_known"]:
            issues.add("content_incomplete")
        for peer in lib_exact_peers:
            hits.append({"scope": "library", "task": 0, "object_id": peer["object_id"], "kind": "exact"})
        for peer in pkg_exact_peers:
            hits.append({"scope": "internal", "task": 0, "object_id": peer["object_id"], "kind": "exact"})

        work_key = dup.identity(row)
        lib_work_peers = list(lib_works.get(work_key[:2], [])) if work_key else []
        pkg_work_peers = [p for p in pkg_works.get(work_key[:2], []) if p["object_id"] != oid] if work_key else []

        exact_lib_ids = {p["object_id"] for p in lib_exact_peers}
        exact_pkg_ids = {p["object_id"] for p in pkg_exact_peers}
        work_lib_ids = {p["object_id"] for p in lib_work_peers}
        work_pkg_ids = {p["object_id"] for p in pkg_work_peers}

        for peer in lib_work_peers:
            if peer["object_id"] not in exact_lib_ids:
                hits.append({
                    "scope": "library", "task": 0, "object_id": peer["object_id"],
                    "kind": "episode" if row["media_type"] == "tv" else "work",
                    "differences": dup.differences(row["traits"], peer["traits"]),
                })
        for peer in pkg_work_peers:
            if peer["object_id"] not in exact_pkg_ids:
                hits.append({
                    "scope": "internal", "task": 0, "object_id": peer["object_id"],
                    "kind": "episode" if row["media_type"] == "tv" else "work",
                    "differences": dup.differences(row["traits"], peer["traits"]),
                })

        sig = _suspected_signature(row)
        lib_suspect_peers = [
            p for p in (lib_suspects.get(sig, []) if sig else [])
            if p["object_id"] not in exact_lib_ids and p["object_id"] not in work_lib_ids
        ]
        pkg_suspect_peers = [
            p for p in (pkg_suspects.get(sig, []) if sig else [])
            if p["object_id"] != oid and p["object_id"] not in exact_pkg_ids and p["object_id"] not in work_pkg_ids
        ]
        pending_list = [
            {
                "scope": "internal", "task": 0, "object_id": p["object_id"],
                "differences": dup.differences(row["traits"], p["traits"]),
            }
            for p in pkg_suspect_peers
        ]
        suspect_aliases = sorted(p["alias"] for p in lib_suspect_peers)
        if pending_list or suspect_aliases:
            issues.add("同名同年版本待核")

        dup_summary = dup.summarize(hits, issues, not bool(work_key))
        dup_summary.update(pending=pending_list, keeper=dup.keeper(0, oid, hits) if isinstance(oid, int) else None)
        row["duplicates"] = dup_summary

        # 目标占用与批内重名检测
        target_path = row["target"]["path"]
        if target_path and target_counts[target_path] > 1:
            row["target"]["conflicts"].append("包内目标重名")
        if target_path and target_path in occupied_paths:
            row["target"]["conflicts"].append("库内目标已占用")

        suspected_flag = bool(suspect_aliases or pending_list)
        extra_preflight_conflicts: list[str] = list(row["target"]["conflicts"])
        if size_conflict:
            extra_preflight_conflicts.append("size_conflict")

        if row["file_role"] == "ignored_metadata":
            cross_result = {
                "action": "skip",
                "decision": "忽略旧元数据",
                "reason": "默认忽略旧刮削附件，不删除源对象，未来统一交MP重刮削",
                "exact_keys": exact_aliases,
                "work_keys": [],
                "suspect_keys": [],
                "version_match": 0,
                "version_keys": [],
                "episode_match": 0,
            }
            advice = {
                "action": "skip",
                "relation": "忽略旧元数据",
                "grade": "附件不参与视频排序",
                "reason": "默认忽略旧刮削附件，不删除源对象，未来统一交MP重刮削",
                "review_reason": "旧刮削附件不参与默认目标，禁止删除源对象",
                "risk": "禁止覆盖或删除源对象",
                "manual_review": False,
                "peers": sorted(set(exact_aliases) | {f"pkg-{p['object_id']}" for p in pkg_exact_peers}),
            }
            extra_preflight_conflicts.append("ignored_metadata")
            preflight_row = {
                "object_id": oid,
                "target": target_path,
                "version_advice": advice,
                "conflicts": extra_preflight_conflicts,
                "existing_library": bool(lib_exact_peers),
                "manual_review": False,
                "realtime_source_verified": realtime_source_verified,
                "target_authorized": target_authorized,
                "write_authorized": False,
                "actual_eligible": False,
            }
        elif row["file_role"] == "attachment":
            cross_result = {
                "action": "review",
                "decision": "外挂附件待核",
                "reason": "外挂字幕或音轨随正片核验后处理",
                "exact_keys": exact_aliases,
                "work_keys": [],
                "suspect_keys": [],
                "version_match": 0,
                "version_keys": [],
                "episode_match": 0,
            }
            advice = {
                "action": "review",
                "relation": "外挂附件",
                "grade": "附件待关联",
                "reason": "外挂字幕或音轨随正片核验后处理",
                "review_reason": "需确认归属正片后随片整理",
                "risk": "禁止覆盖或删除源对象",
                "manual_review": True,
                "peers": sorted(set(exact_aliases) | {f"pkg-{p['object_id']}" for p in pkg_exact_peers}),
            }
            extra_preflight_conflicts.append("attachment_followup")
            preflight_row = {
                "object_id": oid,
                "target": target_path,
                "version_advice": advice,
                "conflicts": extra_preflight_conflicts,
                "existing_library": bool(lib_exact_peers),
                "manual_review": True,
                "realtime_source_verified": realtime_source_verified,
                "target_authorized": target_authorized,
                "write_authorized": False,
                "actual_eligible": False,
            }
        else:
            cross_result = cross.decide(row, exact_aliases, lib_work_peers, suspected_flag, incomplete)
            cross_result["suspect_keys"] = suspect_aliases
            row["cross"] = cross_result
            advice = versions_mod.advise(row, pkg_work_peers, lib_work_peers, {}, incomplete)
            extra_preflight_conflicts = list(dict.fromkeys([*extra_preflight_conflicts, *row["target"]["conflicts"]]))
            preflight_row = {
                "object_id": oid,
                "target": target_path,
                "version_advice": advice,
                "conflicts": extra_preflight_conflicts,
                "protected": row["protected"] or row["suggestion"].get("protected", False),
                "version_review": row["version_review"],
                "existing_library": bool(lib_exact_peers or (target_path and target_path in occupied_paths)),
                "suspected_duplicate": suspected_flag,
                "identity_confirmed": row["identity_confirmed"],
                "manual_review": bool(row["suggestion"].get("manual_review") or advice.get("manual_review")),
                "realtime_source_verified": realtime_source_verified,
                "target_authorized": target_authorized,
                "write_authorized": False,
                "actual_eligible": False,
            }

        row["cross"] = cross_result
        row["version_advice"] = advice
        preflight_inputs.append(preflight_row)
        output_items.append(row)

    # 3. 运行统一的只读预检门禁，确保逐项 conflict_reason / manual_review / actual_eligible 可审计。
    preflight_map = preflight_mod.build(preflight_inputs, allowed_prefixes=allowed_prefixes)
    preflight_summary = preflight_mod.summarize(preflight_map)

    auditable_items: list[dict] = []
    version_actions: dict[str, int] = {
        action: 0 for action in ("add", "episode", "skip", "review", "upgrade", "keep", "coexist")
    }
    for row in output_items:
        oid_key = str(row["object_id"])
        pf = preflight_map[oid_key]
        action = row["version_advice"].get("action", "review")
        if action in version_actions:
            version_actions[action] += 1
        auditable_items.append({
            "object_id": row["object_id"],
            "provider_id": row["provider_id"],
            "file_role": row["file_role"],
            "name": row["name"],
            "size": row["size"],
            "sha1": row["sha1"],
            "media_type": row["media_type"],
            "title": row["title"],
            "year": row["year"],
            "season": row["season"],
            "episode": row["episode"],
            "identity_confirmed": row["identity_confirmed"],
            "identity_reasons": row["identity_reasons"],
            "target": row["target"]["path"],
            "duplicates": {
                "kinds": row["duplicates"]["kinds"],
                "count": row["duplicates"]["count"],
                "exact_library": list(row["cross"].get("exact_keys", [])),
                "exact_package": [h["object_id"] for h in row["duplicates"]["hits"]
                                  if h["kind"] == "exact" and h["scope"] == "internal"],
                "suspected_library": list(row["cross"].get("suspect_keys", [])),
                "suspected_package": [p["object_id"] for p in row["duplicates"]["pending"]],
                "issues": row["duplicates"]["issues"],
            },
            "cross": row["cross"],
            "version_advice": row["version_advice"],
            "preflight": pf,
            "conflict_reason": pf["conflict_reason"],
            "manual_review": pf["manual_review"],
            "actual_eligible": pf["actual_eligible"],
            "allowed": pf["allowed"],
        })

    indexed_counts = {
        "total_files": len(pkg_rows) + len(lib_rows),
        "package_files": len(pkg_rows),
        "library_files": len(lib_rows),
        "video_files": sum(1 for r in pkg_rows if r["file_role"] == "video"),
        "ignored_metadata_files": sum(1 for r in pkg_rows if r["file_role"] == "ignored_metadata"),
        "attachment_files": sum(1 for r in pkg_rows if r["file_role"] == "attachment"),
        "other_files": sum(1 for r in pkg_rows if r["file_role"] == "other"),
        "sha1_known": sum(1 for r in pkg_rows + lib_rows if r["sha1"]),
    }
    summary = {
        "total_items": len(auditable_items),
        "version_actions": version_actions,
        "exact_duplicates": sum(
            1 for item in auditable_items
            if item["duplicates"]["exact_library"] or item["duplicates"]["exact_package"]
        ),
        "suspected_duplicates": sum(
            1 for item in auditable_items
            if item["duplicates"]["suspected_library"] or item["duplicates"]["suspected_package"]
        ),
        "version_coexist": version_actions["coexist"],
        "conflicts": sum(1 for item in auditable_items if item["preflight"]["conflicts"]),
        "manual_review": preflight_summary["manual_review"],
        "actual_eligible": preflight_summary["actual_eligible"],
        "allowed": preflight_summary["allowed"],
        "execution_forbidden": preflight_summary["execution_forbidden"],
        "preflight_summary": preflight_summary,
    }
    return {
        "schema": "readonly-index-plan:v1",
        "readonly": True,
        "writes": 0,
        "file_content_reads": 0,
        "indexed_counts": indexed_counts,
        "summary": summary,
        "items": auditable_items,
    }


REVIEW_STATUSES = ("pending", "approved", "needs_revision")
VALID_ACTIONS = ("add", "episode", "skip", "review", "upgrade", "keep", "coexist")
VALID_FILE_ROLES = ("video", "ignored_metadata", "attachment", "other")

_REVIEW_DDL = """
CREATE TABLE IF NOT EXISTS pkg_readonly_reviews (
    object_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
)
"""


def load_readonly_reviews(db: sqlite3.Connection) -> dict[str, dict]:
    """从插件 SQLite 读取本地人工复核状态，表未创建时返回空映射。"""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pkg_readonly_reviews'"
    ).fetchone()
    if not exists:
        return {}
    return {
        str(row["object_id"]): {
            "status": row["status"],
            "note": row["note"],
            "updated_at": row["updated_at"],
        }
        for row in db.execute(
            "SELECT object_id, status, note, updated_at FROM pkg_readonly_reviews"
        ).fetchall()
    }


def save_readonly_review(
    store,
    object_id: int | str,
    status: str,
    note: str = "",
    *,
    now: int | None = None,
) -> dict:
    """在插件本地 SQLite 持久化人工复核状态；仅保存审核元数据，不触发任何写入或执行。"""
    oid = str(object_id).strip()
    if not oid or len(oid) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", oid):
        raise ValueError("无效的对象标识")
    if status not in REVIEW_STATUSES:
        raise ValueError("复核状态必须为 pending、approved 或 needs_revision")
    if not isinstance(note, str) or len(note) > 200 or any(ord(c) < 32 and c not in "\t " for c in note):
        raise ValueError("复核备注长度不能超过 200 且不得包含控制字符")
    if re.search(r"(?i)passkey|password|token=|cookie=|bearer\s+", note):
        raise ValueError("复核备注不得包含凭据或敏感信息")
    stamp = int(time() * 1000) if now is None else int(now)
    clean_note = note.strip()
    with store.write() as db:
        db.execute(_REVIEW_DDL)
        db.execute(
            """
            INSERT INTO pkg_readonly_reviews(object_id, status, note, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(object_id) DO UPDATE SET
              status=excluded.status,
              note=excluded.note,
              updated_at=excluded.updated_at
            """,
            (oid, status, clean_note, stamp),
        )
    return {
        "object_id": oid,
        "status": status,
        "note": clean_note,
        "updated_at": stamp,
        "allowed": False,
        "writes": 0,
    }


def _indexed_files_by_role(db: sqlite3.Connection, role: str) -> list[dict]:
    rows = db.execute(
        """
        SELECT o.id, o.provider_id, o.kind, o.original_path, p.path, p.parent_provider_id,
               p.name, v.size,
               CASE WHEN v.sha1_source IN ('mp_u115_fileitem','host_u115_open_list','host_u115_open_detail')
                    AND NOT EXISTS(SELECT 1 FROM cloud_native_checks x WHERE x.revision_id=v.id AND x.outcome='mismatch')
                    THEN v.sha1 END AS sha1,
               v.sha1_source, v.pickcode IS NOT NULL AS has_pickcode
        FROM cloud_objects o
        JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        JOIN cloud_revisions v ON v.id=p.revision_id
        WHERE o.kind='file' AND EXISTS (
            SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
            WHERE m.object_id=o.id AND r.active=1 AND r.role=?
              AND (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/')
        )
        ORDER BY o.id ASC
        """,
        (role,),
    ).fetchall()
    return [dict(row) for row in rows]


def empty_readonly_plan(page: int = 1, page_size: int = 50) -> dict:
    return {
        "schema": "readonly-index-plan:v1",
        "readonly": True,
        "writes": 0,
        "file_content_reads": 0,
        "indexed_counts": {
            "total_files": 0, "package_files": 0, "library_files": 0,
            "video_files": 0, "ignored_metadata_files": 0,
            "attachment_files": 0, "other_files": 0, "sha1_known": 0,
        },
        "summary": {
            "total_items": 0,
            "version_actions": {a: 0 for a in VALID_ACTIONS},
            "exact_duplicates": 0,
            "suspected_duplicates": 0,
            "version_coexist": 0,
            "conflicts": 0,
            "manual_review": 0,
            "actual_eligible": 0,
            "allowed": 0,
            "execution_forbidden": 0,
            "preflight_summary": {
                "total": 0, "allowed": 0, "passed": 0, "manual_review": 0,
                "actual_eligible": 0, "execution_forbidden": 0,
                "actions": {}, "execution_statuses": {}, "conflict_counts": {},
            },
        },
        "review_counts": {status: 0 for status in REVIEW_STATUSES},
        "filters": {"action": "", "file_role": "", "review_status": "", "manual_review_only": False},
        "page": page,
        "page_size": page_size,
        "filtered_total": 0,
        "items": [],
    }


def query_readonly_plan(
    db: sqlite3.Connection,
    *,
    action: str = "",
    file_role: str = "",
    review_status: str = "",
    manual_review_only: bool = False,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """基于本地云端索引 SQLite 产出可筛选、分页且带本地人工复核状态的只读整理计划。"""
    if action and action not in VALID_ACTIONS:
        raise ValueError("无效的版本动作筛选")
    if file_role and file_role not in VALID_FILE_ROLES:
        raise ValueError("无效的文件角色筛选")
    if review_status and review_status not in REVIEW_STATUSES:
        raise ValueError("无效的人工复核状态筛选")
    if page < 1 or not 1 <= page_size <= 200:
        raise ValueError("分页参数超出范围")

    pkg_items = _indexed_files_by_role(db, "package")
    lib_items = _indexed_files_by_role(db, "library")
    plan = convert_readonly_index(pkg_items, lib_items)
    reviews = load_readonly_reviews(db)

    review_counts = {status: 0 for status in REVIEW_STATUSES}
    enriched: list[dict] = []
    for item in plan["items"]:
        saved = reviews.get(str(item["object_id"])) or {"status": "pending", "note": "", "updated_at": None}
        status_val = saved["status"] if saved["status"] in REVIEW_STATUSES else "pending"
        review_counts[status_val] += 1
        enriched_item = dict(
            item,
            review_status=status_val,
            review_note=saved["note"],
            review_updated_at=saved["updated_at"],
        )
        enriched.append(enriched_item)

    filtered = [
        item for item in enriched
        if (not action or item["version_advice"].get("action") == action)
        and (not file_role or item["file_role"] == file_role)
        and (not review_status or item["review_status"] == review_status)
        and (not manual_review_only or bool(item["manual_review"]))
    ]
    start = (page - 1) * page_size
    plan.update(
        review_counts=review_counts,
        filters={
            "action": action,
            "file_role": file_role,
            "review_status": review_status,
            "manual_review_only": bool(manual_review_only),
        },
        page=page,
        page_size=page_size,
        filtered_total=len(filtered),
        items=filtered[start:start + page_size],
    )
    return plan
