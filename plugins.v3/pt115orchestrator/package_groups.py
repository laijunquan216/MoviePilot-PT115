"""对单个已封存快照中的完整目录树做离线归组。"""

from collections import defaultdict, deque
from dataclasses import dataclass, field
import re
import unicodedata


@dataclass(frozen=True)
class Member:
    snapshot_id: int
    object_id: int
    parent_provider_id: str = field(repr=False)
    name: str = field(repr=False)
    kind: str = "file"
    provider_id: str = field(default="", repr=False)


@dataclass(frozen=True)
class Assignment:
    member: Member
    status: str
    candidates: tuple[int, ...] = ()
    # 仅为文件名线索，未标记不能推断实际语言或非强制。
    tags: tuple[str, ...] = ()


_VIDEOS = {"mkv", "mp4", "avi", "mov", "webm"}
_SUBTITLES = {"srt", "ass", "ssa", "vtt", "sup"}
_AUDIO = {"aac", "ac3", "eac3", "dts", "flac", "m4a", "mka", "wav"}
_TAGS = {"zh", "zho", "chs", "cht", "zh-hans", "zh-hant", "简体", "繁体",
         "en", "eng", "ja", "jpn", "forced", "强制"}


def _split(member: Member) -> tuple[str, str]:
    name = unicodedata.normalize("NFKC", member.name).casefold()
    stem, _, ext = name.rpartition(".")
    return stem, ext


def group_subtitles(members: tuple[Member, ...], primary_ids: frozenset[int]) -> tuple[Assignment, ...]:
    """调用方须提供完整目录及已筛出的普通主视频 ID，排除样片与原盘。

    检查所有可能的点分标签切分，防止把标题末尾当语言。碟号和季集号
    始终留在主体中，不做前缀匹配。结果按对象 ID 排序，每个成员一条。
    """
    return _group_attachments(members, primary_ids, _SUBTITLES, {})


def _group_attachments(members: tuple[Member, ...], primary_ids: frozenset[int],
                       extensions: set[str], carriers: dict[int, str]) -> tuple[Assignment, ...]:
    """受保护的载体只提供复核线索，绝不提升为普通主视频。"""
    ids = {m.object_id for m in members}
    if len(ids) != len(members) or not primary_ids <= ids or len({m.snapshot_id for m in members}) > 1:
        raise ValueError("快照或成员集合不一致")
    videos: dict[tuple[str, str], list[int]] = {}
    ordered = sorted(members, key=lambda m: m.object_id)
    for m in ordered:
        if not m.parent_provider_id or m.kind not in ("file", "dir"):
            raise ValueError("缺少目录或成员类型证据")
        if m.object_id in primary_ids or m.object_id in carriers:
            stem, ext = _split(m)
            image = ext == "iso" and m.object_id in carriers
            if m.kind != "file" or not stem or (ext not in _VIDEOS and not image):
                raise ValueError("不支持的主视频成员")
            videos.setdefault((m.parent_provider_id, stem), []).append(m.object_id)

    results = []
    for m in ordered:
        stem, ext = _split(m)
        if m.object_id in primary_ids:
            results.append(Assignment(m, "primary"))
        elif m.kind != "file" or ext not in extensions:
            results.append(Assignment(m, "separate"))
        else:
            candidates = []
            tags: tuple[str, ...] = ()
            suffix: tuple[str, ...] = ()
            while stem:
                matches = videos.get((m.parent_provider_id, stem))
                if matches:
                    candidates.extend(matches)
                    tags = suffix
                stem, _, token = stem.rpartition(".")
                if token not in _TAGS:
                    break
                suffix = (token, *suffix)
            # 碟号后还有未知后缀时，仅用于阻止其他候选被误认成唯一命中。
            if len(candidates) == 1 and carriers.get(candidates[0]) == "disc_uncertain":
                candidates.clear()
            if len(candidates) == 1:
                status = "protected_candidate" if candidates[0] in carriers else "matched"
                results.append(Assignment(m, status, tuple(candidates), tags))
            elif candidates:
                results.append(Assignment(m, "ambiguous", tuple(sorted(candidates))))
            else:
                results.append(Assignment(m, "unmatched"))
    return tuple(results)


@dataclass(frozen=True)
class Protection:
    reason: str
    anchor_id: int  # 快照内整组共用的对象 ID，可能是目标目录自身


@dataclass(frozen=True)
class EpisodeHint:
    """来源为冻结文件名。SP 不假定等价于第零季，不提供剧集组。"""
    snapshot_id: int
    object_id: int
    kind: str
    season: int | None = None
    episodes: tuple[int, ...] = ()


_NUMBER_MARK = re.compile(r"(?<![a-z0-9])(?:s[0-9]|sp[0-9]|e[0-9])")
_NUMBER_TOKEN = re.compile(
    r"(?:sp(?P<special>[0-9]{1,4})|s(?P<season>[0-9]{1,2})"
    r"e(?P<first>[0-9]{1,4})(?:(?P<span>-?)e(?P<last>[0-9]{1,4}))?)"
    r"(?=$|[ ._()\[\]-])"
)


def _episode_hint(member: Member) -> EpisodeHint | None:
    stem, _ = _split(member)
    mark = _NUMBER_MARK.search(stem)
    if not mark:
        return None
    source = member.snapshot_id, member.object_id
    review = EpisodeHint(*source, "review")
    match = _NUMBER_TOKEN.match(stem, mark.start())
    if not match or _NUMBER_MARK.search(stem, match.end()):
        return review
    # 不把省略 E 的区间、分隔列表或不完整尾标截成单集。
    if re.match(r"[ ._]*[-+&,~]+[ ._]*(?:[0-9]|e\b|$)", stem[match.end():]):
        return review
    if match["special"]:
        number = int(match["special"])
        return EpisodeHint(*source, "sp", None, (number,)) if number else review
    season, first = int(match["season"]), int(match["first"])
    if not first:
        return review
    numbers = (first,)
    if match["last"]:
        last = int(match["last"])
        if last <= first:
            return review
        if match["span"]:
            if last - first >= 100:
                return review
            numbers = tuple(range(first, last + 1))
        else:
            numbers = (first, last)
    return EpisodeHint(*source, "season", season, numbers)


@dataclass(frozen=True)
class MovieVersionHint:
    """冻结名称中的版本线索。空集合表示未知，多项需复核，不能作为版本键。"""
    snapshot_id: int
    object_id: int
    cuts: tuple[str, ...]
    transfers: tuple[str, ...]

    @property
    def reasons(self) -> tuple[str, ...]:
        reasons = []
        if not self.cuts:
            reasons.append("cut_unknown")
        elif len(self.cuts) > 1:
            reasons.append("cut_conflict")
        if not self.transfers:
            reasons.append("transfer_unknown")
        elif len(self.transfers) > 1:
            # 修复与重制可能同时成立，不能据此认定为同一母版。
            reasons.append("transfer_ambiguous")
        return tuple(reasons)


def _marker(expression: str) -> re.Pattern[str]:
    return re.compile(r"(?:^| )(?:" + expression + r")(?= |$)")


_CUT_MARKERS = {
    "director": _marker(r"director['’]?s cut|导演剪辑版|导演版"),
    "extended": _marker(r"extended (?:cut|edition)|加长版"),
    "theatrical": _marker(r"theatrical (?:cut|version)|院线版"),
}
_TRANSFER_MARKERS = {
    "remastered": _marker(r"remastered|重制版"),
    "restored": _marker(r"restored|(?:[248]k)?修复版"),
}


def _version_markers(stem: str, patterns: dict[str, re.Pattern[str]]) -> tuple[str, ...]:
    return tuple(sorted(label for label, pattern in patterns.items() if pattern.search(stem)))


@dataclass(frozen=True)
class GroupedMember:
    assignment: Assignment
    review: Protection | None = None

    @property
    def role(self) -> str:
        if self.assignment.member.kind == "dir":
            return "directory"
        if self.assignment.status == "primary":
            return "primary"
        ext = _split(self.assignment.member)[1]
        if ext in _SUBTITLES:
            return "subtitle"
        if ext in _AUDIO:
            return "audio"
        return "other"

    @property
    def episode_hint(self) -> EpisodeHint | None:
        if self.review or self.assignment.status != "primary":
            return None
        return _episode_hint(self.assignment.member)

    @property
    def movie_version_hint(self) -> MovieVersionHint | None:
        """仅供另有电影身份依据的调用方核对，季集疑点也不自动解释为电影。"""
        if self.review or self.assignment.status != "primary" or self.episode_hint:
            return None
        member = self.assignment.member
        stem, _ = _split(member)
        stem = re.sub(r"[ ._()\[\]-]+", " ", stem)
        return MovieVersionHint(member.snapshot_id, member.object_id,
                                _version_markers(stem, _CUT_MARKERS),
                                _version_markers(stem, _TRANSFER_MARKERS))


_SAMPLE = re.compile(r"(?:^|[. _-])(?:samples?|样片)(?:$|[. _-])")
_EXTRA = re.compile(r"(?:^|[. _-])(?:extras?|featurettes?|trailers?|花絮|预告片?)(?:$|[. _-])")
_DISC = re.compile(r"(?:^|[. _-])(cd|disc|disk)[ _-]*([0-9]+)(?:[ ._-]*of[ ._-]*([0-9]+))?")


def _disc_reason(numbers: list[tuple[int, int | None]]) -> str:
    seen = {n for n, _ in numbers}
    totals = {total for _, total in numbers if total is not None}
    if not min(seen) or len(seen) != len(numbers) or len(totals) > 1:
        return "disc_conflict"
    total = next(iter(totals), None)
    if total is not None and max(seen) > total:
        return "disc_conflict"
    if len(seen) != max(seen) or (total is not None and total > len(seen)):
        return "disc_missing"
    return "disc_unverified"


def _classify(siblings: list[Member]) -> dict[int, Protection]:
    """仅按同父目录的名称线索保护，不推断作品身份或原盘完整性。"""
    protected = {}
    sets: dict[tuple[str, str, str], list[tuple[int, int, int | None]]] = defaultdict(list)
    for m in siblings:
        stem, ext = _split(m)
        directory = m.kind == "dir"
        label = unicodedata.normalize("NFKC", m.name).casefold() if directory else stem
        if directory and label.strip() in {"bdmv", "stream", "video_ts"}:
            reason = "disc_tree"
        elif not directory and ext == "iso":
            reason = "iso"
        elif _SAMPLE.search(label):
            reason = "sample"
        elif _EXTRA.search(label):
            reason = "extra"
        else:
            reason = ""
        if directory or ext in _VIDEOS or ext == "iso":
            match = _DISC.search(label)
            if match and reason in ("", "iso"):
                if match.end() != len(label):
                    protected[m.object_id] = Protection("disc_uncertain", m.object_id)
                    continue
                title = label[:match.start()].rstrip(". _-")
                marker, number, total = match.groups()
                if max(len(number), len(total or "")) <= 6:
                    kind = "dir" if directory else "iso" if ext == "iso" else "video"
                    sets[title, marker, kind].append((m.object_id, int(number), int(total) if total else None))
                    continue
                reason = "disc_conflict"
        if reason:
            protected[m.object_id] = Protection(reason, m.object_id)
    for parts in sets.values():
        review = Protection(_disc_reason([(n, t) for _, n, t in parts]), min(i for i, _, _ in parts))
        for key, _, _ in parts:
            protected[key] = review
    return protected


def group_tree(root: Member, members: tuple[Member, ...]) -> tuple[GroupedMember, ...]:
    """输入封存目标目录和全部后代。目标仅供上下文，不计入成员。

    字幕与外音仅可自动归属普通视频。受保护的目录整树继承同一复核项，
    包括嵌套 STREAM 和同目录附件。调用方须先核验范围及封存状态。
    """
    if root.kind != "dir":
        raise ValueError("目标必须是目录")
    children: dict[str, list[Member]] = defaultdict(list)
    providers = set()
    objects = set()
    for m in (root, *members):
        if (m.snapshot_id != root.snapshot_id or not m.provider_id or not m.name.strip()
                or m.provider_id in providers or m.object_id in objects or m.kind not in ("dir", "file")):
            raise ValueError("目录树成员证据不一致")
        providers.add(m.provider_id)
        objects.add(m.object_id)
        if m is not root:
            children[m.parent_provider_id].append(m)
    if root.parent_provider_id in providers:
        raise ValueError("目标目录父链循环")

    queue = deque([(root, _classify([root]).get(root.object_id))])
    result = []
    while queue:
        parent, inherited = queue.popleft()
        rows = children.get(parent.provider_id, [])
        protected = {} if inherited else _classify(rows)
        pool = []
        primary = set()
        carriers = {}
        for m in rows:
            review = inherited or protected.get(m.object_id)
            if m.kind == "dir":
                queue.append((m, review))
            stem, ext = _split(m)
            if review:
                if (not inherited and m.kind == "file" and stem.strip()
                        and (ext in _VIDEOS or ext == "iso")
                        and review.reason in {"iso", "disc_missing", "disc_conflict", "disc_unverified", "disc_uncertain"}):
                    carriers[m.object_id] = review.reason
                else:
                    result.append(GroupedMember(Assignment(m, "separate"), review))
                    continue
            elif m.kind == "file" and stem.strip() and ext in _VIDEOS:
                primary.add(m.object_id)
            pool.append(m)
        assignments = _group_attachments(tuple(pool), frozenset(primary), _SUBTITLES | _AUDIO,
                                         carriers)
        for assignment in assignments:
            review = protected.get(assignment.member.object_id)
            if assignment.status == "protected_candidate":
                review = protected[assignment.candidates[0]]
            result.append(GroupedMember(assignment, review))
    if len(result) != len(members):
        raise ValueError("目录树存在循环或不可达成员")
    return tuple(sorted(result, key=lambda row: row.assignment.member.object_id))


def simulation_members(groups: tuple[GroupedMember, ...], selected: tuple[int, ...] = ()) -> dict:
    """仅投影本快照的对象号。原盘结构保留整组待核，不推断可执行性。"""
    files = {g.assignment.member.object_id for g in groups if g.assignment.member.kind == "file"}
    if (any(type(i) is not int for i in selected) or len(set(selected)) != len(selected)
            or not set(selected) <= files):
        raise ValueError("附件选择与快照不一致")
    chosen = set(selected)
    result = {k: [] for k in ("primary", "subtitle", "audio", "disc", "selected",
                               "sample", "extra", "review", "ignored")}
    for g in groups:
        a = g.assignment
        oid = a.member.object_id
        if oid not in files:
            continue
        reason = g.review.reason if g.review else ""
        ext = _split(a.member)[1]
        if reason in ("sample", "extra"):
            key = reason
        elif reason == "disc_tree" and ext in {"m2ts", "mpls", "clpi", "bdmv", "ssif", "vob", "ifo", "bup"}:
            key = "disc"
        elif g.role == "primary":
            key = "primary"
        elif oid in chosen:
            key = "selected"
        elif reason and (ext in _VIDEOS or ext == "iso"):
            key = "review"
        elif g.role in ("subtitle", "audio"):
            key = g.role if a.status == "matched" else "review"
        else:
            key = "ignored"
        result[key].append(oid)
    return result
