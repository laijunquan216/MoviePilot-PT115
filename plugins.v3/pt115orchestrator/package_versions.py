"""只消费本次模拟已有的身份和证据，不回写模拟决定。"""
from collections import defaultdict

from . import package_cross as cross
from . import package_duplicates as dup

SOURCES = {"ffprobe": "媒体探测", "index": "115索引元数据", "filename": "文件名推断",
           "directory": "目录推断", "mp_path": "MP路径推断"}
DIMENSIONS = ("height", "source", "bit_depth", "dynamic_range", "codec", "video_bps",
              "audio_tracks", "audio_codec", "channels", "audio", "subtitles",
              "external_subtitles", "edition", "size_bytes")


def evidence(row: dict, preferences: dict) -> dict:
    quality = row["quality"]
    result = {}
    for field in DIMENSIONS:
        parts = {label: values for name, label in SOURCES.items()
                 if (values := quality["sources"].get(name, {}).get(field))}
        if field == "external_subtitles":
            labels = row["traits"].get(field)
            if labels:
                parts["外挂文件名推断"] = labels
        values = list(dict.fromkeys(v for group in parts.values() for v in group))
        source = "冲突" if field in quality["conflicts"] else "、".join(parts) or "未知"
        result[field] = dict(value=values or "未知", source=source, details=parts)
    points = row.get("suggestion", {}).get("points", {})
    if preferences and not points:
        rules = dup.screen.policy({"preferences": preferences})
        points = dup.screen.evaluate((row.get("task"), row["object_id"]), quality, row["traits"], rules)["points"]
    result["preferences"] = dict(value=points or "未知", source="用户偏好" if preferences or points else "未知")
    return result


def measured(row: dict) -> tuple | None:
    probe = row["quality"]["sources"].get("ffprobe", {})
    values = []
    for field in ("height", "video_bps"):
        options = probe.get(field, [])
        if len(options) != 1 or type(options[0]) is not int or options[0] <= 0:
            return None
        values.append(options[0])
    return tuple(values)


def compare(report: dict, works: dict, gaps: set) -> dict:
    groups = defaultdict(list)
    for row in report["items"]:
        key = dup.identity(row)
        if key:
            groups[key[:2]].append(row)
    prefs = report.get("policy", {}).get("preferences", {})
    results = {}
    for row in report["items"]:
        key = (dup.identity(row) or ())[:2]
        package = [p for p in groups[key] if p is not row]
        results[row["object_id"]] = advise(row, package, works.get(key, []), prefs,
                                           row["object_id"] in gaps)
    return results


def advise(row: dict, package: list, library: list, prefs: dict, gap: bool) -> dict:
    cross_result = row.get("cross", {})
    dupes = row["duplicates"]
    exact = set(cross_result.get("exact_keys", []))
    exact.update(f'pkg-{h["object_id"]}' for h in dupes["hits"] if h["kind"] == "exact")
    suspects = set(cross_result.get("suspect_keys", []))
    suspects.update(f'pkg-{h["object_id"]}' for h in dupes.get("pending", []))
    tv = row["media_type"] == "tv"
    numbers = cross.episodes(row) if tv else set()
    invalid = not (dup.identity(row) and row["year"] and row["media_type"] in ("movie", "tv"))
    invalid |= tv and not numbers
    matches = {}
    covered = set()
    coverage_unknown = invalid or gap or not cross_result
    for peer, alias, indexed in (
            [(p, f'pkg-{p["object_id"]}', False) for p in package] +
            [(p, p["alias"], True) for p in library]):
        if not peer["year"] or peer["year"] != row["year"]:
            invalid = True
            continue
        if tv:
            other = cross.episodes(peer)
            if indexed:
                coverage_unknown |= not other
                covered.update(numbers & other)
            if not other or (other != numbers and (numbers & other or alias in exact)):
                invalid = True
            if other != numbers:
                continue
        if alias not in exact:
            matches[alias] = peer

    data = evidence(row, prefs)
    measured_rank = measured(row)
    grade = "待核验" if any(data[k]["details"] for k in DIMENSIONS[:-1]) else "质量未知"
    if measured_rank and not row["quality"]["conflicts"]:
        grade = "分辨率与码率已探测"
    coverage = ""
    if tv and numbers:
        def describe(group: set) -> str:
            return "、".join(f"S{s}E{e}" for s, e in sorted(group)) or "无"
        coverage = ("，库覆盖未知" if coverage_unknown or suspects else
                    f"，库已覆盖 {describe(covered)}，缺集 {describe(numbers - covered)}")

    def result(action: str, relation: str, reason: str, *, manual_review: bool | None = None) -> dict:
        risk = "禁止覆盖或删除，附件及未测维度需人工核验"
        if manual_review is None:
            manual_review = (
                action in ("review", "upgrade", "coexist")
                or bool(row.get("target", {}).get("conflicts"))
                or bool(dupes.get("issues"))
                or invalid
                or bool(suspects)
                or gap
            )
        return dict(action=action, relation=relation, grade=grade, reason=reason + coverage,
                    review_reason=reason + "，" + risk, risk=risk, evidence=data,
                    manual_review=bool(manual_review),
                    peers=sorted(exact | suspects | matches.keys()))

    if exact:
        note = "，身份或范围冲突需复核" if invalid or suspects else ""
        return result("skip", "完全重复", "SHA1 与大小一致，保留独立对象" + note,
                      manual_review=bool(invalid or suspects or dupes.get("issues")))
    if invalid or suspects or any(h["kind"] == "work_hint" for h in dupes["hits"]):
        return result("review", "疑似相同", "身份、年份或季集范围待核，不参与排序")
    if gap or not cross_result:
        return result("review", "覆盖未知", "索引或摘要证据不完整")
    candidates = [row, *matches.values()]
    if any(p["quality"]["conflicts"] for p in candidates):
        return result("review", "证据冲突", "质量来源冲突，无法比较")
    if not matches:
        if row["target"]["included"] and cross_result["action"] in ("add", "episode"):
            action = "episode" if tv and cross_result["action"] == "episode" else "add"
            return result(action, "补集" if action == "episode" else "独立新增", "未命中相同版本，保留独立新增")
        return result("review", "独立候选", cross_result["reason"])
    relation = "同集异版" if tv else "同作品异版"
    differences = [k for k in DIMENSIONS[:-1]
                   if any(not cross._quality_value_equal(row["traits"].get(k), p["traits"].get(k))
                          for p in matches.values())]
    if data["preferences"]["value"] != "未知":
        prefs = data["preferences"]["value"]
    if differences:
        reason = "存在差异或单侧线索，保留各版待核 " + "、".join(differences)
        if prefs:
            reason += "，按已有偏好复核 " + "、".join(prefs)
        if (set(differences) - {"height", "video_bps"} or package or prefs
                or any(not measured(p) for p in candidates)):
            return result("coexist", relation, reason)
    cross_comparable = cross_result.get("action") in ("upgrade", "keep")
    if (measured_rank and not package and not prefs
            and (not row.get("version_review") or cross_comparable)
            and (not row.get("suggestion", {}).get("protected") or cross_comparable)
            and not row.get("protected")
            and not row["target"]["conflicts"] and not dupes["issues"]
            and all(measured(p) and not p["traits"].get("edition")
                    and not p["quality"]["external_subtitles"] for p in candidates)):
        best = max(measured(p) for p in matches.values())
        if measured_rank != best:
            action = "upgrade" if measured_rank > best else "keep"
            return result(action, relation, "仅比较实测分辨率及同分辨率码率，其他维度待核，保留旧版")
    return result("review", relation, "证据不足以判优，保留各版待核")
