"""资源包质量硬条件与同版本评分。只处理离线证据，不读取媒体或生成处置动作。"""

from dataclasses import dataclass
from fractions import Fraction
from math import isfinite
from typing import TYPE_CHECKING, Mapping
import re

if TYPE_CHECKING:
    from .package_compare import MoviePair


@dataclass(frozen=True)
class HardPolicy:
    min_height: int | None = None
    required_audio: frozenset[str] = frozenset()
    required_subtitles: frozenset[str] = frozenset()
    allowed_sources: frozenset[str] = frozenset()
    allowed_ranges: frozenset[str] = frozenset()


@dataclass(frozen=True)
class QualityFacts:
    """调用方负责绑定当前修订。实测轨道须为完整集合，未探明用 None。"""

    height: int | None = None
    audio: frozenset[str] | None = None
    subtitles: frozenset[str] | None = None
    source: str | None = None
    dynamic_range: str | None = None


@dataclass(frozen=True)
class Check:
    field: str
    status: str
    reason: str


@dataclass(frozen=True)
class Assessment:
    checks: tuple[Check, ...]
    protections: tuple[str, ...]

    @property
    def needs_review(self) -> bool:
        return bool(self.protections) or any(c.status == "unknown" for c in self.checks)

    @property
    def meets_requirements(self) -> bool:
        """只说明硬条件，不能代替保护审核或版本可比性核对。"""
        return all(c.status == "met" for c in self.checks)


def _label(value: object) -> bool:
    return (isinstance(value, str) and value not in ("unknown", "und", "none")
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value) is not None)


def _labels(value: object) -> bool:
    return isinstance(value, frozenset) and all(_label(item) for item in value)


def _height(value: object) -> bool:
    return type(value) is int and value > 0


def assess_quality(policy: HardPolicy, *, measured: tuple[QualityFacts, ...] = (),
                   filename: QualityFacts = QualityFacts(),
                   protections: frozenset[str] = frozenset()) -> Assessment:
    """文件名只提供线索，轨道线索可为子集。来源须有独立核验证据。

    保护原因由上游归组和版本比较提供，独立保留。仅评估启用的条件。
    """
    if not _labels(protections):
        raise ValueError("保护原因无效")
    checks = []
    for field, rule, valid in (
        ("height", policy.min_height, _height),
        ("audio", policy.required_audio, _labels),
        ("subtitles", policy.required_subtitles, _labels),
        ("source", policy.allowed_sources, _label),
        ("dynamic_range", policy.allowed_ranges, _label),
    ):
        if field == "height":
            if rule is None:
                continue
            if not _height(rule):
                raise ValueError("最低高度无效")
        else:
            if not _labels(rule):
                raise ValueError("质量条件无效")
            if not rule:
                continue

        hint = getattr(filename, field)
        values = [getattr(row, field) for row in measured if getattr(row, field) is not None]
        tracks = field in ("audio", "subtitles")
        if (hint is not None and not valid(hint)) or not all(map(valid, values)):
            checks.append(Check(field, "unknown", "invalid_evidence"))
        elif not values:
            checks.append(Check(field, "unknown", "missing" if hint is None else "filename_only"))
        elif len(set(values)) > 1:
            checks.append(Check(field, "unknown", "measurement_conflict"))
        else:
            value = values[0]
            if hint is not None and (not hint.issubset(value) if tracks else hint != value):
                checks.append(Check(field, "unknown", "filename_conflict"))
                continue
            if tracks:
                met = rule <= value
            elif field == "height":
                met = value >= rule
            else:
                met = value in rule
            checks.append(Check(field, "met" if met else "violated", "verified"))
    return Assessment(tuple(checks), tuple(sorted(protections)))


_METRICS = ("height", "source", "codec", "bitrate", "dynamic_range", "audio", "subtitles")
GroupKey = tuple[int, int]  # 快照及组锚点


@dataclass(frozen=True)
class ScoreInput:
    assessment: Assessment
    # 由同一策略映射的已核实效用，缺项表示未知。容量始终由字节数计算。
    utilities: Mapping[str, int | float]
    size_bytes: int | None = None


@dataclass(frozen=True)
class Contribution:
    field: str
    weight: Fraction
    utility: Fraction | None
    share: Fraction | None


@dataclass(frozen=True)
class Score:
    key: GroupKey
    assessment: Assessment
    contributions: tuple[Contribution, ...]
    unknown_weight: Fraction
    lower: Fraction | None
    upper: Fraction | None


@dataclass(frozen=True)
class ScoreComparison:
    scores: tuple[Score, Score]
    relation: str


def _number(value: int | float) -> Fraction:
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)) or value < 0:
        raise ValueError("评分参数须为非负有限数")
    # 按十进制配置精确比较，避免浮点误差把相接区间拆开。
    return Fraction(str(value))


def _size_utility(size: int, target: int) -> Fraction:
    return Fraction(max(0, target - abs(size - target)), target)


def _score(key: GroupKey, row: ScoreInput, weights: dict[str, Fraction],
           target: int | None) -> Score:
    if set(row.utilities).difference(_METRICS):
        raise ValueError("评分项无效")
    known = {name: _number(value) for name, value in row.utilities.items()}
    if any(value > 1 for value in known.values()):
        raise ValueError("效用超出范围")
    for check in row.assessment.checks:
        if check.status == "unknown":
            known.pop(check.field, None)
    size = row.size_bytes
    if size is not None:
        if type(size) is not int or size < 0:
            raise ValueError("组合容量无效")
        if target is not None:
            known["size"] = _size_utility(size, target)

    total = sum(weights.values(), Fraction())
    unknown = lower = Fraction()
    parts = []
    for field, weight in weights.items():
        if not weight:
            continue
        utility = known.get(field)
        share = None
        if utility is None:
            unknown += weight
        else:
            share = utility * weight / total
            lower += share
        parts.append(Contribution(field, weight, utility, share))
    return Score(key, row.assessment, tuple(parts), unknown,
                 lower if total else None, lower + unknown / total if total else None)


def score_movie_pair(pair: "MoviePair", rows: Mapping[GroupKey, ScoreInput], *,
                     weights: Mapping[str, int | float], target_bytes: int | None = None
                     ) -> ScoreComparison:
    """只报告分数关系。硬条件、保护及附件差异须在推荐前另行处理。"""
    if (pair.status != "comparable" or pair.reasons
            or pair.content.status not in ("different_review", "same_objects", "exact_group")):
        raise ValueError("电影版本不可比较")
    keys = [(group.snapshot_id, group.anchor_id) for group in pair.content.groups]
    if keys != [(s.snapshot_id, s.object_id) for s in pair.sources if s is not None]:
        raise ValueError("版本证据与组合不匹配")
    keys.sort()
    if len(set(keys)) != 2 or set(rows) != set(keys) or any(
            type(n) is not int or n <= 0 for key in rows for n in key):
        raise ValueError("评分与组合不匹配")
    left, right = _score_rows(rows, weights, target_bytes)
    return _pair_relation(left, right)


def _score_rows(rows: Mapping[GroupKey, ScoreInput], weights: Mapping[str, int | float],
                target_bytes: int | None) -> tuple[Score, ...]:
    normalized = normalize_weights(weights, target_bytes)
    return tuple(_score(key, rows[key], normalized, target_bytes) for key in sorted(rows))


def normalize_weights(weights: Mapping[str, int | float], target_bytes: int | None) -> dict[str, Fraction]:
    """评分和草稿摘要共用同一组字段、精度与缺省权重。"""
    if not isinstance(weights, Mapping):
        raise ValueError("权重配置无效")
    weights = dict(weights)
    fields = (*_METRICS, "size")
    if set(weights).difference(fields):
        raise ValueError("权重项无效")
    normalized = {field: _number(weights.get(field, 0)) for field in fields}
    validate_size_target(normalized["size"], target_bytes)
    return normalized


def validate_size_target(weight: Fraction, target_bytes: int | None) -> None:
    if target_bytes is not None and (type(target_bytes) is not int or target_bytes <= 0):
        raise ValueError("容量目标无效")
    if weight and target_bytes is None:
        raise ValueError("缺少容量目标")


def _pair_relation(left: Score, right: Score) -> ScoreComparison:
    if left.lower is None:
        relation = "unscored"
    elif left.lower == left.upper == right.lower == right.upper:
        relation = "tie"
    elif left.lower > right.upper:
        relation = "first_higher"
    elif right.lower > left.upper:
        relation = "second_higher"
    else:
        relation = "overlap"
    return ScoreComparison((left, right), relation)
