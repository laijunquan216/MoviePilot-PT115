"""只读模拟的容量核算。输入为已核对范围、身份和归属的组合，无空间释放估算。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping, Iterable

if TYPE_CHECKING:
    from .package_compare import GroupEvidence

WorkKey = tuple[str, str, str]  # 来源、类型、原生 ID
VersionKey = tuple[str, str]  # 剪辑、修复版本
ObjectKey = tuple[int, int, int]  # 增强空间、账号代次、内部对象 ID
RevisionSize = tuple[int, int | None]


@dataclass(frozen=True)
class CapacityGroup:
    group: "GroupEvidence"
    scope_id: int
    account_generation: int
    work: WorkKey
    version: VersionKey
    selected: bool
    # (对象 ID, 修订 ID) → 封存大小，缺项视为未知。
    sizes: Mapping[tuple[int, int], int | None]


@dataclass(frozen=True)
class Limits:
    per_version: int | None = None
    per_work: int | None = None
    batch: int | None = None


@dataclass(frozen=True)
class Capacity:
    work: WorkKey | None
    version: VersionKey | None
    logical_known_bytes: int
    logical_unknown_count: int
    selected_known_bytes: int
    unknown_objects: tuple[ObjectKey, ...]
    conflicting_objects: tuple[ObjectKey, ...]
    limit_bytes: int | None

    @property
    def status(self) -> str:
        # 已知下界就超限时仍单列未核实的对象。
        if self.limit_bytes is not None and self.selected_known_bytes > self.limit_bytes:
            return "exceeded"
        if self.unknown_objects or self.conflicting_objects:
            return "unknown"
        return "within" if self.limit_bytes is not None else "unlimited"


@dataclass(frozen=True)
class CapacityReport:
    versions: tuple[Capacity, ...]
    works: tuple[Capacity, ...]
    batch: Capacity

    @property
    def needs_review(self) -> bool:
        return any(row.status in ("unknown", "exceeded")
                   for row in (*self.versions, *self.works, self.batch))


def _positive(value: int) -> bool:
    return type(value) is int and value > 0


def _check_bytes(value: int | None) -> None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("容量须为非负整数字节数")


def _resolve(values: set[RevisionSize]) -> tuple[int | None, bool]:
    if len({rev for rev, _ in values}) > 1 or len({n for _, n in values if n is not None}) > 1:
        return None, True
    if len(values) != 1:  # 至少一处缺证，不借另一份快照补齐。
        return None, False
    return next(iter(values))[1], False


def validate_limits(limits: Limits) -> None:
    for limit in (limits.per_version, limits.per_work, limits.batch):
        _check_bytes(limit)


def assess_capacity(groups: tuple[CapacityGroup, ...], limits: Limits = Limits()) -> CapacityReport:
    """每层独立取并集。源逻辑量按快照成员计，拟选量按空间内对象计。"""
    groups = tuple(groups)
    validate_limits(limits)

    spaces = {}
    seen = set()
    logical: dict[tuple[int, ObjectKey], set[RevisionSize]] = {}
    selected_members: set[tuple[int, ObjectKey]] = set()
    versions: dict[tuple[WorkKey, VersionKey], list[CapacityGroup]] = {}
    works: dict[WorkKey, list[CapacityGroup]] = {}
    for row in groups:
        group = row.group
        snap = group.snapshot_id
        space = (row.scope_id, row.account_generation)
        if (not all(map(_positive, (*space, snap, group.anchor_id)))
                or spaces.setdefault(snap, space) != space
                or type(row.selected) is not bool or not group.members
                or (snap, group.anchor_id) in seen):
            raise ValueError("组合为空、重复或空间绑定无效")
        seen.add((snap, group.anchor_id))
        for key, width in ((row.work, 3), (row.version, 2)):
            if (not isinstance(key, tuple) or len(key) != width
                    or any(not isinstance(s, str) or not s.strip() for s in key)):
                raise ValueError("作品或版本键无效")
        refs = set()
        for role, file in group.members:
            ref = file.object_id, file.revision_id
            if (not all(map(_positive, ref)) or snap not in file.snapshot_ids
                    or role.startswith("pending_") or ref in refs):
                raise ValueError("成员未归属、重复或快照不匹配")
            refs.add(ref)
            size = row.sizes.get(ref)
            _check_bytes(size)
            obj = (*space, file.object_id)
            value = (file.revision_id, size)
            logical.setdefault((snap, obj), set()).add(value)
            if row.selected:
                selected_members.add((snap, obj))
        if any(not isinstance(k, tuple) or len(k) != 2 or not all(map(_positive, k))
               or k not in refs for k in row.sizes):
            raise ValueError("大小证据与组合修订不匹配")
        versions.setdefault((row.work, row.version), []).append(row)
        works.setdefault(row.work, []).append(row)

    # 跨组冲突也必须反映到各自小计，不能由迭代顺序决定采用哪个值。
    source = {key: _resolve(values)[0] for key, values in logical.items()}
    selected: dict[ObjectKey, set[RevisionSize]] = {}
    for snap, obj in selected_members:
        selected.setdefault(obj, set()).update(logical[snap, obj])
    chosen = {key: _resolve(values) for key, values in selected.items()}

    def subtotal(rows: Iterable[CapacityGroup], limit: int | None, work: WorkKey | None = None,
                 version: VersionKey | None = None) -> Capacity:
        members = set()
        objects = set()
        for row in rows:
            for _, file in row.group.members:
                obj = (row.scope_id, row.account_generation, file.object_id)
                members.add((row.group.snapshot_id, obj))
                if row.selected:
                    objects.add(obj)
        unknown = []
        conflicts = []
        total = 0
        for obj in objects:
            size, conflict = chosen[obj]
            if size is None:
                (conflicts if conflict else unknown).append(obj)
            else:
                total += size
        return Capacity(work, version, sum(source[k] or 0 for k in members),
                        sum(source[k] is None for k in members), total,
                        tuple(sorted(unknown)), tuple(sorted(conflicts)), limit)

    return CapacityReport(
        tuple(subtotal(versions[w, v], limits.per_version, w, v) for w, v in sorted(versions)),
        tuple(subtotal(works[w], limits.per_work, w) for w in sorted(works)),
        subtotal(groups, limits.batch))
