"""对封存视频逐项给出模拟建议，评分只表达用户偏好。"""
from .package_policy import Assessment, ScoreInput, _pair_relation, _score, normalize_weights

FIELDS = ("height", "source", "dynamic_range", "codec", "audio", "subtitles")
DEFAULTS = dict(min_height=0, max_bytes=0, multiple=False, protect=True, upgrade=False,
                mp_group="", preferences={})


def mp_order(name: str) -> list[str]:
    from app.sdk.services import RuleHelper

    group, = [g for g in RuleHelper.get_rule_groups() if g.name == name]
    if group.category or group.media_type:
        raise ValueError
    heights = {"4K": "2160", "1080P": "1080", "720P": "720"}
    return [heights[token.strip()] for token in group.rule_string.split(">")]


def policy(raw: dict) -> dict:
    if type(raw) is not dict or raw.keys() - DEFAULTS.keys():
        raise ValueError
    result = DEFAULTS | raw
    for field in ("multiple", "protect", "upgrade"):
        if type(result[field]) is not bool:
            raise ValueError
    for field in ("min_height", "max_bytes"):
        if type(result[field]) is not int or not 0 <= result[field] < 2**53:
            raise ValueError
    prefs = result["preferences"]
    name = result["mp_group"]
    if type(prefs) is not dict or prefs.keys() - set(FIELDS) or not isinstance(name, str) or len(name) > 128:
        raise ValueError
    if name:
        if prefs.get("height"):
            raise ValueError
        prefs = dict(prefs, height=mp_order(name))
    for values in prefs.values():
        if (type(values) is not list or not 1 <= len(values) <= 16
                or any(not isinstance(v, str) or not 1 <= len(v.strip()) <= 32 for v in values)
                or len(set(values)) != len(values)):
            raise ValueError
    result["preferences"] = prefs
    return result


def version_tags(traits: dict) -> list[str]:
    """只使用固定词表和有界数值，禁止将原始发布名带入模拟路径。"""
    tags = [v for v in ("director", "extended", "redux", "repack", "theatrical",
                        "restored", "remastered", "特别版", "IMAX", "unrated")
            if v in traits.get("edition", [])]
    tags.extend(v for v in ("HDR", "HDR10", "HDR10+", "Dolby Vision")
                if v in traits.get("dynamic_range", []))
    tags.extend(v for v in ("AV1", "VC-1", "H.265") if v in traits.get("codec", []))
    tags.extend(f"{n}bps" for n in traits.get("video_bps", []) if type(n) is int and 0 < n < 10**16)
    audio = traits.get("audio", [])
    if "多音轨" in audio or len(audio) > 1 or any(n > 1 for n in traits.get("audio_tracks", [])):
        tags.append("多音轨")
    return tags


def evaluate(key: tuple, quality: dict, traits: dict, rules: dict) -> dict:
    prefs = rules["preferences"]
    utilities = {}
    for field, order in prefs.items():
        values = set(map(str, traits.get(field, [])))
        if field == "subtitles":
            values.update(traits.get("external_subtitles", []))
        if values:
            utilities[field] = max((len(order)-i for i, v in enumerate(order) if v in values),
                                   default=0) / len(order)
    score = _score(key, ScoreInput(Assessment((), ()), utilities),
                   normalize_weights(dict.fromkeys(prefs, 1), None), None)
    height = next(iter(traits.get("height", [])), None)
    size = quality["sources"]["index"].get("size_bytes", [None])[0]
    missing, failed, special = [], [], []
    if not height:
        missing.append("分辨率未知")
    elif height < rules["min_height"]:
        failed.append(f'{height}p 低于 {rules["min_height"]}p')
    if not size:
        missing.append("文件大小未知")
    elif rules["max_bytes"] and size > rules["max_bytes"]:
        failed.append(f'{size} 字节超过 {rules["max_bytes"]} 字节')
    if quality["conflicts"]:
        missing.append("质量冲突 " + "、".join(quality["conflicts"]))
    if score.unknown_weight:
        missing.append("偏好项未知 " + "、".join(sorted(prefs.keys() - utilities.keys())))
    if "原盘" in traits.get("source", []):
        special.append("原盘")
    tags = version_tags(traits)
    special.extend(tags)
    if set(traits.get("edition", [])) - set(tags):
        special.append("未知版本")
    if "edition" in quality["conflicts"]:
        special.append("版本线索冲突")
    if quality["external_subtitles"]:
        special.append("附带外挂字幕")
    return dict(score=score, points={k: round(v, 4) for k, v in utilities.items()},
                failed=failed, missing=missing, special=special, tags=tags)


def suggest(current: dict, hits: list[dict], peers: dict, rules: dict, issues: set,
            identified: bool, covered: bool) -> dict:
    special = set(current["special"])
    missing = list(current["missing"])
    failed = current["failed"]
    holds = sorted(issues)
    if not identified:
        holds.append("身份待确认")
    coverage = [] if covered else ["库覆盖不全，未命中不证明唯一"]
    versions = []
    exact = False
    for hit in hits:
        if hit["kind"] == "exact":
            exact = True
            continue
        if "differences" not in hit:
            holds.append("存在计划占用、在途或索引线索")
            continue
        peer = peers[hit["task"], hit["object_id"]]
        relation = _pair_relation(current["score"], peer["score"]).relation
        hit.update(relation=relation, points=peer["points"])
        versions.append((hit["scope"], relation))
        if peer["missing"]:
            missing.append("对方证据不足")
        if peer["failed"]:
            holds.append("对方未达门槛，需核对版本")
        if peer["special"]:
            holds.append("对方版本受保护")
        for field in ("audio", "audio_codec", "audio_tracks", "channels", "dynamic_range", "bit_depth",
                      "subtitles", "external_subtitles", "edition"):
            if field in hit["differences"]:
                left, right = hit["differences"][field]
                if set(left or []) - set(right or []):
                    special.add("可能独有 " + field)
                if set(right or []) - set(left or []):
                    holds.append("对方可能独有 " + field)

    # 特征本身只禁止覆盖。仅当前比较范围无命中时允许独立新增。
    tags = current.get("tags", [])
    separate = bool(tags and not hits and not holds and not missing and not failed
                    and special == set(tags))
    reasons = sorted(set(coverage + holds + missing + failed) | special)

    def answer(label: str, reason: str) -> dict:
        manual = bool(holds or missing or (special and not separate) or exact or failed or label != "建议入库")
        return dict(manual_review=manual, label=label, reasons=[reason, *reasons], points=current["points"],
                    separate_add=separate, version_tags=tags, overwrite_forbidden=True,
                    unique_content=any(r.startswith("可能独有 ") for r in special),
                    protected=bool(special or (failed and not versions and not exact)),
                    review=bool(coverage or manual))

    if not identified or issues:
        return answer("等待人工确认", "身份或文件证据需核验")
    if exact:
        return answer("完全重复", "主文件 SHA1 与大小相同，附件另核")
    if separate:
        return answer("建议入库", "当前范围无命中，独立新增并禁止覆盖")
    if special:
        return (answer("保留特殊版本", "特殊或独有内容原位保留") if rules["protect"]
                else answer("等待人工确认", "特殊版本改为人工审核"))
    if failed:
        return answer("质量不符合要求", "无已知替代，保护原件" if not versions else "未达门槛，保留原件")
    if missing:
        return answer("信息不足", "无法可靠比较")
    if holds:
        return answer("等待人工确认", "存在未解决的比较项")
    if not versions or rules["multiple"]:
        return answer("建议入库", "允许多版本" if versions else "符合门槛且当前范围无命中")
    if any(r == "second_higher" and s == "library" for s, r in versions):
        return answer("已有更优版本", "正式库偏好得分更高")
    if not all(r == "first_higher" for _, r in versions):
        return answer("等待人工确认", "未设置偏好、同分或其他包候选不低于本项")
    if any(s == "library" for s, _ in versions):
        return (answer("建议升级", "优于全部已知版本，保留旧版") if rules["upgrade"] and covered
                else answer("等待人工确认", "升级建议未开启或库覆盖不足"))
    return answer("建议入库", "偏好得分高于其他包内候选")
