"""资源包离线作品身份核对。只比较已提供的候选，不做识别或内容查重。"""

from dataclasses import dataclass, field
import re
import unicodedata

from .package_groups import GroupedMember


@dataclass(frozen=True)
class Candidate:
    """内部候选。来源为规范小写标识，原生 ID 由适配层提供，保持原样。"""

    name: str = field(repr=False)
    source: str | None = None
    media_type: str | None = None
    native_id: str | None = field(default=None, repr=False)
    year: int | None = None

    @property
    def name_key(self) -> str:
        """仅供检索线索，不能用作作品键。"""
        return " ".join(unicodedata.normalize("NFKC", self.name).casefold().split())


@dataclass(frozen=True)
class IdentityResult:
    work_key: tuple[str, str, str] | None = field(repr=False)
    reasons: tuple[str, ...]


def compare(candidates: tuple[Candidate, ...]) -> IdentityResult:
    """核对整个候选集合。仅一致时返回作品键，不能据此判定版本或集号相同。"""
    if not candidates:
        return IdentityResult(None, ("no_candidate",))

    reasons = set()
    ids_by_source: dict[str, set[str]] = {}
    types, years = set(), set()
    for item in candidates:
        if item.media_type not in ("movie", "tv"):
            reasons.add("type_unknown")
        else:
            types.add(item.media_type)
        value = item.native_id
        if item.source in ("tmdb", "douban"):
            ids = ids_by_source.setdefault(item.source, set())
            if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,31}", value):
                ids.add(value)
            else:
                reasons.add("id_unknown")
        else:
            reasons.add("source_unknown")
        if item.year is not None:
            if type(item.year) is not int or not 1000 <= item.year <= 9999:
                reasons.add("year_invalid")
            else:
                years.add(item.year)

    if len(ids_by_source) > 1:
        reasons.add("source_unmapped")
    if any(len(values) > 1 for values in ids_by_source.values()):
        reasons.add("id_conflict")
    if len(types) > 1:
        reasons.add("type_conflict")
    if len(years) > 1:
        reasons.add("year_conflict")
    if reasons:
        return IdentityResult(None, tuple(sorted(reasons)))
    source, ids = ids_by_source.popitem()
    return IdentityResult((source, types.pop(), ids.pop()), ())


@dataclass(frozen=True)
class EpisodeSet:
    """一份明确的编号解释。季 0 专指 SP，集号逐项列出，不推断区间。"""

    group: str | None = field(repr=False)
    season: int | None
    episodes: tuple[int, ...]


@dataclass(frozen=True)
class EpisodeEvidence:
    """单个文件的全部作品候选和可能的编号解释。"""

    candidates: tuple[Candidate, ...]
    alternatives: tuple[EpisodeSet, ...]


@dataclass(frozen=True)
class EpisodeComparison:
    """只描述集号覆盖关系。待审时保留可证明的交集。"""

    relation: str
    reasons: tuple[str, ...] = ()
    shared: tuple[int, ...] = ()


def _numbering(item: EpisodeEvidence, reasons: set[str]) -> EpisodeSet | None:
    options = set()
    if not item.alternatives:
        reasons.add("numbering_unknown")
    for option in item.alternatives:
        group, season, numbers = option.group, option.season, option.episodes
        if not isinstance(group, str) or not group or group.strip() != group:
            reasons.add("group_unknown")
            continue
        if type(season) is not int or season < 0:
            reasons.add("season_unknown")
            continue
        if (not isinstance(numbers, tuple) or not numbers
                or any(type(n) is not int or n <= 0 for n in numbers)
                or len(set(numbers)) != len(numbers)):
            reasons.add("episodes_invalid")
            continue
        options.add(EpisodeSet(group, season, tuple(sorted(numbers))))
    if len(options) > 1:
        reasons.add("numbering_ambiguous")
    return options.pop() if len(options) == 1 else None


def compare_episodes(left: EpisodeEvidence, right: EpisodeEvidence) -> EpisodeComparison:
    """同剧且编号体系一致时比较两个文件。不可用两两比较传递合并作品。"""
    identity = compare(left.candidates + right.candidates)
    reasons = set(identity.reasons)
    if not left.candidates or not right.candidates:
        reasons.add("no_candidate")
    if identity.work_key and identity.work_key[1] != "tv":
        reasons.add("not_series")

    first = _numbering(left, reasons)
    second = _numbering(right, reasons)
    if first and second and first.group != second.group:
        reasons.add("group_unmapped")
    if reasons or first is None or second is None:
        return EpisodeComparison("review", tuple(sorted(reasons)))
    if first.season != second.season:
        return EpisodeComparison("disjoint")
    if first.episodes == second.episodes:
        return EpisodeComparison("equal", shared=first.episodes)
    shared = tuple(sorted(set(first.episodes).intersection(second.episodes)))
    if shared:
        return EpisodeComparison("review", ("partial_overlap",), shared)
    return EpisodeComparison("disjoint")


@dataclass(frozen=True)
class MemberEvidence:
    """独立提供的单文件证据，绑定同一实例内的冻结成员。"""

    snapshot_id: int
    object_id: int
    evidence: EpisodeEvidence


@dataclass(frozen=True)
class HintCheck:
    """仅核对名称线索，不确认作品、母版或内容相同。"""

    status: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class MovieEvidence:
    """同一实例中独立提供的电影候选和版本标记。缺项不得从名称补齐。"""

    snapshot_id: int
    object_id: int
    candidates: tuple[Candidate, ...]
    cut: str | None = None
    transfer: str | None = None


def _same_member(row: GroupedMember, source: MemberEvidence | MovieEvidence) -> bool:
    member = row.assignment.member
    for actual, expected in ((source.snapshot_id, member.snapshot_id),
                             (source.object_id, member.object_id)):
        if (type(actual) is not int or type(expected) is not int
                or actual <= 0 or actual != expected):
            return False
    return True


def check_episode_hint(row: GroupedMember, source: MemberEvidence) -> HintCheck:
    """同一成员、唯一剧集身份和编号解释齐备时才核对文件名。"""
    if not _same_member(row, source):
        return HintCheck("review", ("member_mismatch",))

    evidence = source.evidence
    identity = compare(evidence.candidates)
    reasons = set(identity.reasons)
    if identity.work_key and identity.work_key[1] != "tv":
        reasons.add("not_series")
    numbering = _numbering(evidence, reasons)
    hint = row.episode_hint
    if hint is None:
        reasons.add("hint_missing")
    elif hint.kind == "sp":
        reasons.add("special_unmapped")
    elif hint.kind != "season":
        reasons.add("hint_ambiguous")
    if reasons or numbering is None or hint is None:
        return HintCheck("review", tuple(sorted(reasons)))

    if hint.season != numbering.season:
        return HintCheck("review", ("season_conflict",))
    if hint.episodes != numbering.episodes:
        overlap = set(hint.episodes).intersection(numbering.episodes)
        return HintCheck("review", ("partial_overlap" if overlap else "episodes_conflict",))
    return HintCheck("consistent")


def check_movie_hint(row: GroupedMember, source: MovieEvidence) -> HintCheck:
    """核对单个冻结成员的剪辑与修复标记，不能据此合并版本。"""
    if not _same_member(row, source):
        return HintCheck("review", ("member_mismatch",))
    hint = row.movie_version_hint
    if hint is None:
        return HintCheck("review", ("member_ineligible",))

    identity = compare(source.candidates)
    reasons = set(identity.reasons)
    if identity.work_key and identity.work_key[1] != "movie":
        reasons.add("not_movie")
    reasons.update(hint.reasons)
    for label, markers, value in (("cut", hint.cuts, source.cut),
                                  ("transfer", hint.transfers, source.transfer)):
        if not isinstance(value, str) or not value.strip():
            reasons.add(f"{label}_evidence_unknown")
        elif markers and value not in markers:
            reasons.add(f"{label}_mismatch")
    if reasons:
        return HintCheck("review", tuple(sorted(reasons)))
    return HintCheck("consistent")


def title_key(value: str | None) -> str:
    key = Candidate(value or "").name_key.replace("’", "'")
    return re.sub(r"\s*[:·]\s*", " ", key).replace("'", "")


def rank_search(base: dict, rows: list[dict], history: dict, nfo_id: str | None = None,
                nfo_kind: str = "movie") -> dict:
    """搜索行是备选项。只有独立证据之间的矛盾才是身份冲突。"""
    ranked = []
    labels = ("typed_id", f"{nfo_kind}_nfo", "chinese", "original", "year", "type",
              "episode", "parent_filename", "mp_history")
    for row in rows:
        mid, kind = row["tmdb_id"], row["media_type"]
        names = {title_key(row.get(k)) for k in ("title", "original_title", "en_title")} - {""}
        same_type = kind == base.get("media_type")
        cn = title_key(base.get("cn_name") or base.get("title"))
        chinese = bool(re.search("[一-鿿]", cn)) and cn in names
        aliases = {title_key(base.get(k)) for k in ("en_name", "original_title", "title")}
        alias = bool((aliases - ({cn} if chinese else set())) & names)
        past = history.get((mid, kind), [])
        conflicts = []
        if base.get("media_type") and not same_type:
            conflicts.append("type_conflict")
        if base.get("tmdb_id") and mid != base["tmdb_id"]:
            conflicts.append("id_conflict")
        if nfo_id and (kind != nfo_kind or mid != nfo_id):
            conflicts.append("nfo_conflict")
        if base.get("year") and base["year"] != row["year"]:
            conflicts.append("year_conflict")
        if row.get("episode_match") is False:
            conflicts.append("number_conflict")
        if not (chinese or alias):
            conflicts.append("title_conflict")
        flags = (same_type and mid == base.get("tmdb_id"), kind == nfo_kind and mid == nfo_id,
                 chinese, alias,
                 row["year"] == base.get("year"), same_type, row.get("episode_match"),
                 bool(names.intersection(base.get("shared_names", []))),
                 bool(past) and all(title_key(p["title"]) in names and p["year"] == row["year"] for p in past))
        basis = [key for key, flag in zip(labels, flags) if flag]
        ranked.append(dict(row, basis=basis, conflicts=conflicts))

    def score(row):
        return tuple(key in row["basis"] for key in labels)

    ranked.sort(key=lambda r: (r["media_type"], r["tmdb_id"], r["title"], r["year"]))
    ranked.sort(key=score, reverse=True)
    valid = [r for r in ranked if not r["conflicts"]]
    if not valid:
        return dict(candidates=ranked, recommendation=None, conflicts=["search_mismatch"])
    best = valid[0]
    if any(score(other) == score(best) for other in valid[1:]):
        return dict(candidates=ranked, recommendation=None, conflicts=["search_ambiguous"])
    return dict(candidates=ranked, recommendation=best, conflicts=[])
