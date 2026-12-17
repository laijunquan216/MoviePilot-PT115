"""同版本电影的离线建议。所有成员留在原包，不生成执行动作。"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Mapping

from .package_capacity import CapacityGroup, CapacityReport, Limits, VersionKey, WorkKey, assess_capacity
from .package_identity import compare
from .package_policy import (GroupKey, HardPolicy, QualityFacts, ScoreComparison, ScoreInput,
                             Score, _score_rows, assess_quality, score_movie_pair)

if TYPE_CHECKING:
    from .package_compare import GroupEvidence, MoviePair


@dataclass(frozen=True)
class MovieFacts:
    sizes: Mapping[tuple[int, int], int | None]
    utilities: Mapping[str, int | float]
    # 上游须明确提供保护核对结果，未知不能当作已排除。
    protections: frozenset[str] | None
    measured: tuple[QualityFacts, ...] = ()
    filename: QualityFacts = QualityFacts()


@dataclass(frozen=True)
class Recommendation:
    pair: "MoviePair"
    comparison: ScoreComparison
    proposed: GroupKey | None
    capacity: CapacityReport
    reasons: tuple[str, ...]

    @property
    def recommended(self) -> GroupKey | None:
        return None if self.reasons else self.proposed


def recommend_movie_pair(pair: "MoviePair", facts: Mapping[GroupKey, MovieFacts], *,
                         scope_id: int, account_generation: int,
                         weights: Mapping[str, int | float], hard: HardPolicy = HardPolicy(),
                         target_bytes: int | None = None, limits: Limits = Limits()
                         ) -> Recommendation:
    """仅接收 compare_movie_groups 已确认可比的同空间两组，按独立批次模拟。

    调用方核实空间、代次及证据时效。容量报告保留超限时的拟选量，不回退选次优组。
    """
    left, right = pair.sources
    if (pair.status != "comparable" or pair.reasons or not left or not right
            or not left.candidates or not right.candidates
            or (left.cut, left.transfer) != (right.cut, right.transfer)):
        raise ValueError("需要同版本电影证据")
    work = compare(left.candidates + right.candidates).work_key
    if not work or work[1] != "movie":
        raise ValueError("电影身份不一致")
    groups = {(g.snapshot_id, g.anchor_id): g for g in pair.content.groups}
    rows, capacity_groups, reasons = _prepare(
        groups, facts, scope_id, account_generation, work, (left.cut, left.transfer), hard)
    result = score_movie_pair(pair, rows, weights=weights, target_bytes=target_bytes)
    if pair.content.status in ("exact_group", "same_objects"):
        # 同内容的质量差异需要先核查证据，不能借高分消解。
        reasons.add("duplicate_group")
    proposed = _choose(result.scores, reasons)
    report = _capacity(capacity_groups, proposed, limits, reasons)
    return Recommendation(pair, result, proposed, report, tuple(sorted(reasons)))


def _prepare(groups: Mapping[GroupKey, "GroupEvidence"], facts: Mapping[GroupKey, MovieFacts],
             scope_id: int, account_generation: int, work: WorkKey, version: VersionKey,
             hard: HardPolicy) -> tuple[dict[GroupKey, ScoreInput], dict[GroupKey, CapacityGroup], set[str]]:
    if set(groups) != set(facts) or any(type(n) is not int for key in facts for n in key):
        raise ValueError("候选证据与组合不匹配")

    reasons = set()
    rows = {}
    capacity_groups = {}
    attachments = []
    for key, group in groups.items():
        if group.reasons or [f.object_id for role, f in group.members
                             if role == "primary"] != [group.anchor_id]:
            raise ValueError("主体或归组证据无效")
        attachments.append(sorted((role, f.group_id or f.object_id)
                                  for role, f in group.members if role != "primary"))
        row = facts[key]
        item = CapacityGroup(group, scope_id, account_generation, work,
                             version, True, row.sizes)
        capacity_groups[key] = item
        size = assess_capacity((item,)).batch
        if row.protections is None:
            reasons.add("protection_unknown")
        assessment = assess_quality(hard, measured=row.measured, filename=row.filename,
                                    protections=(frozenset({"protection_unknown"})
                                                 if row.protections is None else row.protections))
        if row.protections:
            reasons.add("protected")
        if any(c.status == "unknown" for c in assessment.checks):
            reasons.add("hard_unknown")
        rows[key] = ScoreInput(assessment, row.utilities,
                               None if size.unknown_objects else size.selected_known_bytes)

    if any(item != attachments[0] for item in attachments[1:]):
        reasons.add("attachment_difference")
    return rows, capacity_groups, reasons


def _capacity(capacity_groups: Mapping[GroupKey, CapacityGroup], proposed: GroupKey | None,
              limits: Limits, reasons: set[str]) -> CapacityReport:
    report = assess_capacity(tuple(replace(item, selected=key == proposed)
                                   for key, item in capacity_groups.items()), limits)
    for subtotal in (*report.versions, *report.works, report.batch):
        if subtotal.status in ("exceeded", "unknown"):
            reasons.add("capacity_" + subtotal.status)
    return report


@dataclass(frozen=True)
class MovieSelection:
    scores: tuple[Score, ...]
    proposed: GroupKey | None
    capacity: CapacityReport
    reasons: tuple[str, ...]

    @property
    def recommended(self) -> GroupKey | None:
        return None if self.reasons else self.proposed


def _select_movies(groups: Mapping[GroupKey, "GroupEvidence"], facts: Mapping[GroupKey, MovieFacts],
                   space: tuple[int, int], work: WorkKey, version: VersionKey, hard: HardPolicy,
                   weights: Mapping[str, int | float], target_bytes: int | None, limits: Limits,
                   duplicate: bool) -> MovieSelection:
    rows, capacities, reasons = _prepare(groups, facts, *space, work, version, hard)
    scores = _score_rows(rows, weights, target_bytes)
    if duplicate:
        reasons.add("duplicate_group")
    proposed = _choose(scores, reasons)
    report = _capacity(capacities, proposed, limits, reasons)
    return MovieSelection(scores, proposed, report, tuple(sorted(reasons)))


def _choose(scores: tuple[Score, ...], reasons: set[str]) -> GroupKey | None:
    eligible = [s for s in scores if s.assessment.meets_requirements]
    proposed = None
    if not eligible:
        reasons.add("no_verified_candidate")
    if scores[0].lower is None:
        reasons.add("unscored")
    elif not reasons:
        # 只有下界严格超过所有其他合格组上界才能胜出。低分组之间重叠不影响首选。
        best = max(eligible, key=lambda s: s.lower)
        for other in eligible:
            if other is best or other.upper < best.lower:
                continue
            if best.lower == best.upper == other.lower == other.upper:
                reasons.add("tie")
            else:
                reasons.add("overlap")
        if not reasons:
            proposed = best.key
    return proposed
