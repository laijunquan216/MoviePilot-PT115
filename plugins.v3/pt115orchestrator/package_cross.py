"""双库封存比较。只收紧已有模拟计入，不签发写入资格。"""
from collections import defaultdict
import json
from pathlib import Path
import sqlite3

from . import package_duplicates as dup

FIELDS = (*dup.media.quality.FIELDS, "external_subtitles", "subtitle_files")


def evidence(row: dict) -> dict:
    sources = row["quality"]["sources"]
    result = {}
    for key in FIELDS:
        values = row["traits"].get(key, [])
        if key == "size_bytes":
            values = sources["index"].get(key, [])
        if key == "subtitle_files":
            values = [len(row["quality"]["external_subtitles"])]
        state = ("冲突" if key in row["quality"]["conflicts"] else "未知" if not values
                 else "索引已知" if key in ("size_bytes", "subtitle_files") else "名称推断")
        result[key] = [state, values]
    return result


def episodes(row: dict) -> set:
    numbers = row.get("episodes") or [row["episode"]]
    if (type(row["season"]) is not int or not numbers
            or not all(type(n) is int and n > 0 for n in numbers)
            or any(b != a+1 for a, b in zip(numbers, numbers[1:]))):
        return set()
    return {(row["season"], n) for n in numbers}


def _quality_value_equal(left, right) -> bool:
    """比较版本特征时忽略同一组无序证据的排列差异。

    115索引和媒体探测可能以不同顺序返回音轨、字幕或编码标签。
    顺序本身不是版本差异，只有集合内容变化才应触发共存或人工复核。
    """
    if isinstance(left, (list, tuple, set, frozenset)) or isinstance(right, (list, tuple, set, frozenset)):
        def normalize(value):
            if isinstance(value, (list, tuple, set, frozenset)):
                return tuple(sorted((repr(item) for item in value)))
            return (repr(value),)
        return normalize(left) == normalize(right)
    return left == right


def compare_versions(row: dict, peers: list) -> tuple[str, str]:
    traits = row["traits"]
    fields = ("audio", "audio_codec", "audio_tracks", "channels", "dynamic_range",
              "subtitles", "external_subtitles", "bit_depth", "source", "codec")
    if any(p["quality"]["conflicts"] or not p["traits"].get("height") for p in peers):
        return "review", "库内质量证据不足或冲突"
    if any(p["traits"].get("edition") or "原盘" in p["traits"].get("source", []) for p in peers):
        return "review", "库内特殊版本复核"
    if any(p["quality"]["external_subtitles"] for p in [row, *peers]):
        return "review", "外挂字幕需单独核对"
    if any(not _quality_value_equal(traits.get(k), p["traits"].get(k))
           for k in fields for p in peers):
        return "coexist", "编码、音轨、字幕或画面特征不同，建议共存待核"
    # 只有分辨率并列的候选才能继续比较码率。
    for field in ("height", "video_bps"):
        values = [p["traits"].get(field) for p in peers]
        if traits.get(field) and all(values):
            best = max(values)
            if traits[field] > best:
                return "upgrade", "新版分辨率或码率更高，建议升级并保留旧版"
            if traits[field] < best:
                return "keep", "旧版分辨率或码率更高，建议保留"
            peers = [p for p in peers if p["traits"][field] == best]
    return "review", "同作品不同文件，质量证据不足以排序"


def decide(row: dict, exact: list, peers: list, suspected: bool, incomplete: bool) -> dict:
    target, traits = row["target"], row["traits"]
    tv = row["media_type"] == "tv"
    numbers = episodes(row) if tv else set()
    matches = [p for p in peers if not tv or numbers & episodes(p)]
    partial = tv and (any(not episodes(p) for p in peers) or any(episodes(p) != numbers for p in matches))
    if tv and any(p["alias"] in exact and episodes(p) != numbers for p in peers):
        partial = True
    variant = [p for p in matches if p["alias"] not in exact and p.get("content_known", True)]
    uncertain = not dup.identity(row) or row.get("nfo_status") == "conflict" or (tv and not numbers)
    year_conflict = any(p["year"] != row["year"] for p in peers)
    conflict = any("占用" in c or "重名" in c for c in target["conflicts"])
    if exact:
        action, reason = "skip", "完全重复跳过，独立对象大小及内容摘要一致，附件另核"
    elif uncertain:
        action, reason = "review", "身份、年份或季集不确定"
    elif conflict:
        action, reason = "review", "模拟路径冲突，禁止覆盖"
    elif traits.get("edition") or row.get("version_review") or "原盘" in traits.get("source", []):
        action, reason = "review", "特殊版本或包内版本复核"
    elif suspected or partial or year_conflict:
        action, reason = "review", "疑似同作品、年份冲突或季集范围不完整"
    elif incomplete:
        action, reason = "review", "内容元数据覆盖不完整或大小冲突"
    elif not traits.get("height") or row["quality"]["conflicts"]:
        action, reason = "review", "质量证据不足或冲突"
    elif matches:
        action, reason = compare_versions(row, matches)
    elif any(h["kind"] == "exact" for h in row["duplicates"]["hits"]):
        action, reason = "skip", "包内完全重复，保留原件"
    elif not target["included"]:
        action, reason = "review", "原模拟保护或目标条件未通过"
    elif tv and peers:
        action, reason = "episode", "补充库内缺集"
    else:
        action, reason = "add", "快照未命中，独立新增"
    included = action in ("add", "episode") and target["included"]
    manual = action in ("review", "upgrade", "coexist") or bool(
        target["conflicts"] or row["duplicates"]["issues"] or suspected or partial
        or uncertain or year_conflict or traits.get("edition") or incomplete)
    if manual:
        included = False
        if exact:
            reason += "，身份或版本证据仍需复核"
    label = dict(add="建议入库", episode="建议入库", skip="完全重复", review="等待人工确认",
                 upgrade="建议升级", keep="已有更优版本", coexist="建议共存")[action]
    suggestion = row["suggestion"]
    reasons = [r for r in suggestion["reasons"][1:] if not r.startswith("库覆盖不全")]
    suggestion.update(label=label, reasons=[reason, *reasons], manual_review=manual, review=manual,
                      protected=not included, separate_add=False)
    target.update(included=included, bytes=target["bytes"] if included else 0,
                  cross_library="未完成跨库核验" if incomplete and not exact else "双库快照已比对")
    row["version_review"] = bool(row.get("version_review") or (manual and (
        variant or traits.get("edition") or suspected or partial)))
    return dict(action=action, decision=label, reason=reason, exact_keys=exact,
                work_keys=[p["alias"] for p in peers], version_match=int(bool(variant)),
                version_keys=[p["alias"] for p in variant],
                episode_match=int(tv and bool(matches)), quality_evidence=evidence(row),
                versions={p["alias"]: evidence(p) for p in matches},
                size=next(iter(row["quality"]["sources"]["index"].get("size_bytes", [])), None))


def apply(db: sqlite3.Connection, report: dict, sources: list, roots: dict) -> tuple[dict, set]:
    content, works, hints = defaultdict(list), defaultdict(list), defaultdict(set)
    sizes, occupied, gaps = defaultdict(set), set(), set()
    identified = {}
    blocked_parents = set()
    for role, path, kind, size, digest, alias, raw in db.execute("""
            SELECT role,path,kind,size,sha1,l.alias,automatic FROM library l
            LEFT JOIN library_identity i ON l.alias=i.alias ORDER BY l.rowid"""):
        relative = Path(path).relative_to(roots[role]["path"])
        for prefix in ("", Path(roots[role]["path"]).name, "电影" if role == "movie" else "电视剧"):
            location = dup.sim.normalized(str(Path("影视资源") / prefix / relative))
            occupied.add(location)
            if kind == "file":
                blocked_parents.add(location)
        if kind != "file":
            continue
        if digest and size is not None:
            content[digest.lower(), size].append(alias)
            sizes[digest.lower()].add(size)
        elif raw:
            gaps.add(role)
        if raw:
            peer = json.loads(raw)
            peer.update(alias=alias, traits=dup.traits(peer["quality"]),
                        content_known=bool(digest and size is not None))
            key = dup.identity(peer)
            if key:
                works[key[:2]].append(peer)
                identified[alias] = key[:2]
            else:
                hint = dup.pending_key(peer)
                if hint:
                    hints[hint].add(alias)
                for name in (peer.get("title"), peer.get("file_title")):
                    if name:
                        hints[role, dup.media.title_key(name)].add(alias)
    files = {f["object_id"]: f for f in sources}
    sim = report["simulation"]
    count = total = 0
    incomplete_ids = set()
    for row in report["items"]:
        src = files.get(row["object_id"])
        valid = src is not None and not dup.cmp._issue(src)
        digest = src["sha1"].lower() if valid else ""
        hits = content.get((digest, src["size"]), []) if valid else []
        key = dup.identity(row)
        role = row["media_type"]
        pending = set(hints.get(dup.pending_key(row), ()))
        for title in (row["title"], (row.get("recommendation") or {}).get("title")):
            if title:
                pending.update(hints.get((role, dup.media.title_key(title)), ()))
        pending.update(alias for alias in hits if alias in identified and key and identified[alias] != key[:2])
        incomplete = not valid or role in gaps or bool(sizes[digest] - {src["size"]})
        if incomplete:
            incomplete_ids.add(row["object_id"])
        target = row["target"]
        path = Path(target["path"])
        if target["path"] and (target["path"] in occupied or any(
                str(parent) in blocked_parents for parent in path.parents)):
            target["conflicts"].append("库内目标已占用")
        row["cross"] = decide(row, hits, works.get(key[:2], []) if key else [], bool(pending), incomplete)
        row["cross"]["suspect_keys"] = sorted(pending)
        count += int(target["included"])
        total += target["bytes"]
    report["library_covered"] = True
    sim.update(library_covered=True, count=count, bytes=str(total))
    return works, incomplete_ids
