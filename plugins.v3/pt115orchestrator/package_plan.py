"""手动模拟电影组的本地占用。证据只接受内部来源，不提供执行权限。"""

from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from pathlib import Path
import hashlib
import hmac
from itertools import pairwise, zip_longest
import json
import re
import sqlite3
from types import MappingProxyType
from typing import Callable, Iterator, Literal, Mapping, NamedTuple

from .package_db_evidence import _database_snapshot, _encode
from .cloud_index import bounded_int, identifier
from .cloud_scan import CoverageError, now_ms
from .package_capacity import CapacityGroup, Limits, assess_capacity, validate_limits
from .package_policy import GroupKey, HardPolicy, _number, _size_utility, assess_quality, normalize_weights, validate_size_target
from .package_identity import Candidate, MovieEvidence, check_movie_hint, compare
from .package_policy import QualityFacts, _height, _label, _labels, _METRICS
from .package_claims import ClaimKey, claim_fingerprint, movie_claims
from .package_compare import (_review_snapshot, LIBRARY_FRESH_MS, FileComparison, GroupEvidence, FrozenFile, FrozenMovie,
                              LibraryCoverage, LibraryMemberReview, LibraryMovieEvidence, LibraryMovieReview,
                              LibraryRef, MovieCompetition, MovieDraftItem,
                              MovieDraftPreview, MovieQuality, PackageRef, TimedMovieEvidence,
                              _MEMBERSHIP_CONFLICT, _orphan_replacement_sql, _unresolved_correction_sql,
                              _checked_libraries, _checked_movie_draft, _current_movie_manifest,
                              _check_directory_times, _draft_digest, _file_rows, _group_members, _inside_library, _issue, _revision_issue, _latest_library_scan, _library_scan_gap, _membership_changed,
                              _library_groups, _movie_candidates, _rank_movies, _read_packages, _unpaired,
                              _review_library_rows, _scan_version, check_final_scan_version)
from .package_scope import RootProof, package_position, require_scope
from .package_groups import group_tree
from .package_snapshot import _INVALID_MEMBER_PATH, _package_read_guard, _snapshot_job, _tree_members, checked_manifest, released_manifest, verify_manifest
from .package_readonly_plan import convert_readonly_index
from .store import Store

Selection = tuple[tuple[PackageRef, TimedMovieEvidence], ...]
LEGACY_REPORT = "movie-plan-report:v1"
REPORT_VERSION = "movie-plan-report:v2"
CHOICE_VERSION = "movie-choice-evidence:v1"
ARCHIVE_VERSION = "movie-choice-archive:v1"
ARCHIVE_LIMIT = 16 * 1024 * 1024
LIBRARY_SEAL_MEMBER_LIMIT = 10000
DRAFT_MS = 30 * 60 * 1000


class ClaimConflict(ValueError):
    """其他有效计划已占用至少一个键。"""


_MOVIE_POLICY_FORMAT = "movie-policy-v1"


def _policy_input(hard: HardPolicy, weights: Mapping[str, int | float],
                  target_bytes: int | None, limits: Limits) -> str:
    """固定内部策略参数。只绑定配置，不据此证明选中组已通过推荐。"""
    if type(hard) is not HardPolicy or type(limits) is not Limits:
        raise ValueError("电影策略类型无效")
    assess_quality(hard)
    validate_limits(limits)
    normalized = normalize_weights(weights, target_bytes)
    config = {
        "format": _MOVIE_POLICY_FORMAT,
        "hard": {key: sorted(value) if isinstance(value, frozenset) else value
                 for key, value in asdict(hard).items()},
        "weights": {field: (weight.numerator, weight.denominator)
                    for field, weight in normalized.items()},
        "target_bytes": target_bytes,
        "limits": asdict(limits),
    }
    return _encode_movie_policy(config)


def _encode_movie_policy(config: dict) -> str:
    return json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _input_hash(selected: Selection, keys: tuple[ClaimKey, ...], policy_digest: str,
                coverage: tuple[LibraryCoverage, ...]) -> str:
    sources = [(asdict(ref), asdict(evidence))
               for ref, evidence in sorted(selected, key=lambda pair: pair[0].snapshot_id)]
    payload = ["movie-draft-v4", policy_digest, sources, [asdict(key) for key in keys],
               [asdict(root) for root in coverage]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class PackageRootCoverage:
    """已核验根内的目录数。推荐比较包含未选入草稿的候选。"""
    root_id: int
    compared_targets: int
    drafted_targets: int
    omitted_sealed_targets: int
    never_sealed_targets: int
    unsealed_rescan_targets: int
    unsnapshotted_positions: int | None


@dataclass(frozen=True)
class MoviePlanReport:
    draft: MovieDraftPreview
    coverage: tuple[LibraryCoverage, ...]
    policy_digest: str
    report_digest: str
    evidence_expires_at: int
    # 仅当前事务的本地占用观测，不参与冻结摘要，也不说明云端路径可用。
    target_claimed: bool | None = None
    # 按去重后的键计数，含自身计划及尚未释放的过期占用。
    claimed_content_count: int = 0
    claimed_version_count: int = 0
    # 仅预览统计已核验授权内未参与比较的历史封存目录，不表示仍有效或内容重复。
    omitted_sealed_targets: int | None = None
    # 仅覆盖已创建快照的目录。重扫未封存与历史封存遗漏可能重叠。
    never_sealed_targets: int | None = None
    unsealed_rescan_targets: int | None = None
    # 当前一级目录位置在本次授权下没有快照。索引本身不记录发现时的授权版本。
    unsnapshotted_positions: int | None = None
    # 同空间已验证根证明中未纳入对照的正式库根。只计数，不读取未授权库内容。
    unchecked_library_roots: int | None = None
    # 同空间已验证但没有任何候选参与比较的资源包根。
    unchecked_package_roots: int | None = None
    package_coverage: tuple[PackageRootCoverage, ...] = ()
    # 仅推荐预览，含拟选组在内的全部候选去重内容占用。缺证或未检查为未知。
    candidate_claimed_content_count: int | None = None

    @property
    def package_scan_status(self) -> str:
        """仅反映当前索引和本地快照的覆盖，不能证明云端内容完整。"""
        if self.unchecked_package_roots is None:
            return "unknown"
        if self.unchecked_package_roots:
            return "unchecked_roots"
        gaps = (self.omitted_sealed_targets, self.never_sealed_targets,
                self.unsealed_rescan_targets, self.unsnapshotted_positions)
        if any(gaps):
            return "scan_gaps"
        return "unknown" if None in gaps else "scans_covered"

    @property
    def library_scan_status(self) -> str:
        """只描述本地扫描证据，不代表已排除内容重复或版本冲突。"""
        if self.unchecked_library_roots is None:
            return "unknown"
        if self.unchecked_library_roots:
            return "unchecked_roots"
        if not self.coverage:
            return "no_library_roots"
        return "scan_gaps" if any(root.gaps for root in self.coverage) else "scans_covered"


def _position_gaps(db: sqlite3.Connection, grant: int, root_id: int, proofs: tuple[RootProof, ...],
                   remaining: int) -> int | None:
    root = next(p for p in proofs if p.root_id == root_id)
    rows = db.execute("""
        SELECT p.id FROM cloud_memberships m
        JOIN cloud_objects o ON o.id=m.object_id AND o.scope_id=? AND o.kind='dir'
        JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        WHERE m.root_id=? AND p.parent_provider_id=?
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot s WHERE s.grant_id=?
                          AND s.position_id=p.id AND s.target_id=o.provider_id)
        LIMIT ?
    """, (root.scope_id, root_id, root.chain[-1], grant, remaining + 1)).fetchall()
    if len(rows) > remaining:
        return None
    for row in rows:
        try:
            package_position(db, root, proofs, row[0])
        except (PermissionError, ValueError):
            return None
    return len(rows)


def _with_package_history(db: sqlite3.Connection, report: MoviePlanReport,
                          checked: Selection, proofs: tuple[RootProof, ...],
                          started: int, deadline: int, *, choice: bool = False) -> MoviePlanReport:
    # 仅从本事务已核验的快照取授权，避免扩展到未提供证明的其他根。
    included: dict[tuple[int, int], set[str]] = {}
    drafted = {item.snapshot_id for item in report.draft.items}
    drafted_targets: set[tuple[int, str]] = set()
    details: list[PackageRootCoverage] = []
    for ref, _ in checked:
        grant, target = db.execute("""
            SELECT grant_id,target_id FROM pkg_snapshot
            WHERE id=? AND package_id IS NOT NULL AND sealed_at IS NOT NULL
        """, (ref.snapshot_id,)).fetchone()
        included.setdefault((ref.root_id, grant), set()).add(target)
        if ref.snapshot_id in drafted:
            drafted_targets.add((grant, target))
    omitted = never = rescans = 0
    gaps: int | None = 0
    for (root_id, grant), targets in sorted(included.items()):
        count = None
        # 整份报告最多复核一页发现结果，超限不返回部分计数。
        if gaps is not None:
            count = _position_gaps(db, grant, root_id, proofs, 200 - gaps)
            gaps = None if count is None else gaps + count
        total, missing, pending = db.execute("""
            SELECT count(last_seal), count(*) - count(last_seal),
                   count(CASE WHEN last_seal < latest THEN 1 END)
            FROM (
                SELECT max(id) AS latest,
                       max(CASE WHEN sealed_at IS NOT NULL THEN id END) AS last_seal
                FROM pkg_snapshot WHERE grant_id=? AND package_id IS NOT NULL
                GROUP BY target_id
            )
        """, (grant,)).fetchone()
        details.append(PackageRootCoverage(
            root_id, len(targets), sum((grant, target) in drafted_targets for target in targets),
            total - len(targets), missing, pending, count))
        never += missing
        rescans += pending
        omitted += total - len(targets)
    if not started <= now_ms() < deadline:
        if choice:
            raise ValueError("核验期间时间回退或候选证据已过期")
        raise ValueError("核验期间时间回退或证据已过期")
    covered = {root.root_id for root in report.coverage}
    scope_id = report.draft.keys[0].scope_id
    unchecked = sum(1 for root in proofs if root.scope_id == scope_id
                    and root.role == "library" and root.root_id not in covered)
    participating = {ref.root_id for ref, _ in checked}
    unchecked_packages = sum(1 for root in proofs if root.scope_id == scope_id
                             and root.role == "package" and root.root_id not in participating)
    return replace(report, unchecked_library_roots=unchecked, package_coverage=tuple(details),
                   unchecked_package_roots=unchecked_packages,
                   omitted_sealed_targets=omitted, never_sealed_targets=never,
                   unsealed_rescan_targets=rescans, unsnapshotted_positions=gaps)


def _checked_inputs(db: sqlite3.Connection, selected: Selection, proofs: tuple[RootProof, ...],
                    libraries: tuple[LibraryRef, ...], started: int, enabled: bool, admin: bool,
                    max_members: int, target_path: str | None = None
                    ) -> tuple[MovieDraftPreview, tuple[LibraryCoverage, ...], int]:
    draft = _checked_movie_draft(db, selected, proofs, started, enabled, admin, max_members,
                                 include_items=True, target_path=target_path)
    space = draft.keys[0].scope_id, draft.keys[0].account_generation
    # 无授权库时仍可做包内模拟。漏报已授权根则拒绝，缺口只作为待审证据。
    _, _, coverage = _checked_libraries(db, space, proofs, libraries, started, enabled, admin,
                                        max_members, require_all=True, allow_empty=True)
    return draft, coverage, _deadline(selected, coverage)


def _deadline(selected: Selection, coverage: tuple[LibraryCoverage, ...]) -> int:
    deadline = min(evidence.expires_at for _, evidence in selected)
    for root in coverage:
        if root.updated_at is not None and "stale" not in root.gaps:
            if "invalid_time" in root.gaps:
                raise ValueError("正式库扫描时间无效")
            # 整根扫描恰好满 24 小时仍有效，下一毫秒覆盖标记变化。
            deadline = min(deadline, root.updated_at + LIBRARY_FRESH_MS + 1)
    return deadline


def _root_rows(versions: set[tuple[int, int]], proofs: tuple[RootProof, ...]) -> list[tuple[int, int, str, str]]:
    roots = {proof.root_id: proof for proof in proofs}
    return [(root, version, roots[root].storage, json.dumps(roots[root].chain, separators=(",", ":")))
            for root, version in sorted(versions)]


def _saved_roots(db: sqlite3.Connection, plan_id: int) -> list[tuple[int, int, str, str]]:
    return [tuple(row) for row in db.execute("""
        SELECT root_id,auth_version,storage,chain FROM pkg_root_evidence WHERE plan_id=? ORDER BY root_id
    """, (plan_id,))]


def _report_digest(member_digest: str | None, coverage: tuple[LibraryCoverage, ...],
                   proofs: tuple[RootProof, ...], policy_digest: str) -> str:
    if member_digest is None:
        raise ValueError("缺少逐成员报告摘要")
    roots = {proof.root_id: proof for proof in proofs}
    # 时效由缺口和期限表达，扫描时间及内部行号只留在核验记录中。
    records = []
    for root in coverage:
        proof = roots[root.root_id]
        records.append((proof.storage, proof.account_fingerprint, root.account_generation,
                        proof.chain, root.auth_version, root.level, sorted(root.gaps), root.digest))
    payload = [REPORT_VERSION, member_digest, policy_digest, sorted(records)]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("ascii")).hexdigest()


def preview_movie_plan(store: Store, selected: Selection, proofs: tuple[RootProof, ...], *, target_path: str | None = None,
                       enabled: bool = False, admin: bool = False, max_members: int = 10000,
                       weights: Mapping[str, int | float] = MappingProxyType({}),
                       hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                       limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = ()) -> MoviePlanReport:
    """只读报告仅说明核验时的输入及覆盖，不能证明策略通过、库内无重复或占用成功。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包计划预览未启用或权限不足")
    policy = _policy_input(hard, weights, target_bytes, limits)
    policy_digest = hashlib.sha256(policy.encode("ascii")).hexdigest()
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            started = now_ms()
            report = _preview_report(db, selected, proofs, libraries, started, enabled, admin,
                                     max_members, policy_digest, target_path, check_sources=True)
            for ref, _ in selected:
                _check_directory_times(db, ref.snapshot_id, started)
            report = _with_package_history(db, report, selected, proofs, started, report.evidence_expires_at)
        if not started <= now_ms() < report.evidence_expires_at:
            raise ValueError("核验期间时间回退或证据已过期")
        return report


# 仅用于只读存档复核，逐项绑定计划、快照和重新判为待审的成员。
_ReviewMembers = frozenset[tuple[int, int, int]]


def _preview_report(db: sqlite3.Connection, selected: Selection, proofs: tuple[RootProof, ...],
                    libraries: tuple[LibraryRef, ...], started: int, enabled: bool, admin: bool,
                    max_members: int, policy_digest: str,
                    target_path: str | None = None, review_members: _ReviewMembers = frozenset(),
                    *, check_sources: bool = False) -> MoviePlanReport:
    draft, coverage, deadline = _checked_inputs(
        db, selected, proofs, libraries, started, enabled, admin, max_members, target_path)
    return _make_report(db, draft, coverage, proofs, policy_digest, started, deadline, enabled, admin,
                        review_members, check_sources=check_sources)


def _claim_counts(db: sqlite3.Connection, keys: tuple[ClaimKey, ...]) -> dict[str, int]:
    batches: dict[tuple[int, int, str], list[str]] = {}
    for key in keys:
        batches.setdefault((key.scope_id, key.account_generation, key.kind), []).append(key.fingerprint)
    counts = {"content": 0, "version": 0}
    for binding, fingerprints in batches.items():
        kind = binding[2]
        for offset in range(0, len(fingerprints), 200):
            batch = fingerprints[offset:offset + 200]
            marks = ",".join("?" for _ in batch)
            count = db.execute(f"""
                SELECT count(*) FROM pkg_claim WHERE scope_id=? AND account_generation=?
                    AND kind=? AND released_at IS NULL AND fingerprint IN ({marks})
            """, (*binding, *batch)).fetchone()[0]
            counts[kind] = counts.get(kind, 0) + count
    return counts


def _candidate_claimed_content(db: sqlite3.Connection, competition: MovieCompetition,
                               rows: list[sqlite3.Row]) -> int | None:
    digests = {(row["object_id"], row["revision_id"]): row["sha1"]
               for row in rows if _issue(row) is None}
    try:
        groups = tuple(zip(competition.groups, competition.sources, strict=True))
        keys = movie_claims(competition.space, groups, digests)
    except ValueError:
        # 未选组也可能待审，不能将无法构建完整键集解释为零占用。
        return None
    return _claim_counts(db, tuple(key for key in keys if key.kind == "content"))["content"]


def _check_plan_disputes(db: sqlite3.Connection, pid: int, created: int) -> None:
    # V29 起任何异议变更都应释放旧计划。同毫秒无法证明撤回先于建计划，保守拒绝。
    schema_version = db.execute("PRAGMA user_version").fetchone()[0]
    if db.execute(f"""
        WITH sources AS (
            SELECT snapshot_id FROM pkg_plan_source WHERE plan_id=?1
            UNION ALL SELECT snapshot_id FROM pkg_choice_dependency WHERE plan_id=?1
        )
        SELECT 1 FROM pkg_correction c WHERE snapshot_id IN (SELECT snapshot_id FROM sources)
        GROUP BY snapshot_id,object_id
        HAVING {_unresolved_correction_sql(schema_version)} OR max(recorded_at)>=?2
        {_orphan_replacement_sql(schema_version)}
        LIMIT 1
    """, (pid, created)).fetchone():
        raise PermissionError("活动计划来源存在未撤回或无法确认在建计划前已撤回的身份异议")


def _check_dependency_members(db: sqlite3.Connection, sid: int, root: int, target_path: str,
                              created: int, pid: int, review_members: _ReviewMembers) -> None:
    """首次预留与活动复核均检查完整清单，包括未参与评分的目录。"""
    # 与 V24 迁移一致，成员位置即使同名重开也须重新计算推荐。
    if not isinstance(target_path, str) or not target_path.startswith("/") or target_path.endswith("/"):
        raise PermissionError("活动计划推荐依赖目标路径无效")
    mismatches = db.execute(f"""
        SELECT m.object_id, p.since,
            (NOT ({_INVALID_MEMBER_PATH}) AND p.id IS NOT NULL AND p.since<=? AND p.revision_id=m.revision_id
             AND b.object_id IS NOT NULL AND (m.kind<>'dir' OR p.since<=b.last_seen)) AS bound,
            (p.parent_provider_id IS NOT m.parent_provider_id OR p.name<>m.name
             OR p.path<>?||'/'||m.relative_path) AS moved
        FROM pkg_member m
        JOIN pkg_snapshot s ON s.id=m.snapshot_id
        LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
        LEFT JOIN cloud_memberships b ON b.root_id=? AND b.object_id=m.object_id
        WHERE m.snapshot_id=? AND (NOT bound OR moved OR b.last_seen IS NULL OR p.since>b.last_seen)
    """, (created, target_path, root, sid))
    for object_id, since, bound, moved in mismatches:
        # 仅实际移位的待审成员允许沿用旧根观测。同毫秒无法排除建档后再次移位。
        if not bound or not moved or since >= created or (pid, sid, object_id) not in review_members:
            raise PermissionError("活动计划推荐依赖成员归属或位置已失效")


def _check_source_positions(db: sqlite3.Connection, pid: int, cutoff: int) -> None:
    """同位置成员须有根观测覆盖，待审文件仍允许记录移位。"""
    if db.execute(f"""
        SELECT 1 FROM pkg_plan_source x
        JOIN pkg_member m ON m.snapshot_id=x.snapshot_id
        JOIN pkg_snapshot s ON s.id=x.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id
        LEFT JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=g.root_id AND c.target_id=s.target_id
        LEFT JOIN cloud_memberships b ON b.root_id=g.root_id AND b.object_id=m.object_id
        LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
        WHERE x.plan_id=? AND (c.id IS NULL OR typeof(c.target_path)<>'text'
            OR c.target_path NOT LIKE '/%' OR c.target_path LIKE '%/' OR {_INVALID_MEMBER_PATH}
            OR p.since IS NULL OR p.since>?
            OR ((b.last_seen IS NULL OR p.since>b.last_seen) AND (
                m.kind='dir' OR (p.parent_provider_id IS m.parent_provider_id
                    AND p.name=m.name AND p.path=c.target_path||'/'||m.relative_path)
                OR EXISTS (
                    SELECT 1 FROM pkg_decision d WHERE d.plan_id=x.plan_id
                    AND d.snapshot_id=m.snapshot_id AND d.object_id=m.object_id
                    AND d.disposition='proposed'
                )
            ))) LIMIT 1
    """, (pid, cutoff)).fetchone():
        raise ClaimConflict("选中来源成员位置时间无效或扫描绑定异常")


def _check_active_claims(db: sqlite3.Connection, first: ClaimKey, proofs: tuple[RootProof, ...],
                         enabled: bool, admin: bool, review_members: _ReviewMembers = frozenset(),
                         *, check_sources: bool = False) -> None:
    has_corrections = db.execute("PRAGMA user_version").fetchone()[0] >= 29
    # 活动电影计划至少占用主体内容和版本。即使已到期，显式释放前仍须完整持有。
    plans = db.execute("""
        SELECT p.id, count(c.released_at), sum(c.kind='content'), sum(c.kind='version'),
               max(c.scope_id<>p.scope_id OR c.account_generation<>p.account_generation)
        FROM pkg_plan p LEFT JOIN pkg_claim c ON c.plan_id=p.id
        WHERE p.scope_id=? AND p.account_generation=? AND p.released_at IS NULL
          AND p.report_version=?
        GROUP BY p.id
    """, (first.scope_id, first.account_generation, REPORT_VERSION))
    for pid, released, contents, versions, mismatch in plans:
        if released or not contents or not versions or mismatch:
            raise ClaimConflict("活动计划占用不完整")
        plan = db.execute("SELECT * FROM pkg_plan WHERE id=?", (pid,)).fetchone()
        _, roots_ok, manifests = _history_members(db, plan, proofs, enabled, admin)
        if not roots_ok:
            raise ClaimConflict("活动计划占用与冻结根证据不符")
        _check_source_positions(db, pid, plan["created_at"])
        if has_corrections:
            _check_plan_disputes(db, pid, plan["created_at"])
        # 失效触发器缺失时仍复核已选来源的清单外成员，不改变历史读取。
        if db.execute("""
            SELECT 1 FROM pkg_plan_source x
            JOIN pkg_source_extra e ON e.snapshot_id=x.snapshot_id
            WHERE x.plan_id=? LIMIT 1
        """, (pid,)).fetchone():
            raise PermissionError("活动计划来源存在清单外成员")
        # 同一授权下各推荐包的位置可独立失效，逐快照核对当前授权及目标绑定。
        for sid, root, version in db.execute("""
            SELECT d.snapshot_id,g.root_id,g.auth_version
            FROM pkg_choice_dependency d LEFT JOIN pkg_snapshot s ON s.id=d.snapshot_id
            LEFT JOIN pkg_scope g ON g.id=s.grant_id WHERE d.plan_id=?
        """, (pid,)):
            job = _snapshot_job(db, root, proofs, auth_version=version, snapshot_id=sid,
                                enabled=enabled, admin=admin)
            if (job["scope_id"], job["account_generation"]) != (first.scope_id, first.account_generation):
                raise PermissionError("活动计划推荐依赖授权不匹配")
            # 复用 V26 的清单外成员判据，避免失效触发器缺失时沿用旧推荐。
            if db.execute("SELECT 1 FROM pkg_source_extra WHERE snapshot_id=? LIMIT 1", (sid,)).fetchone():
                raise PermissionError("活动计划推荐依赖存在清单外成员")
            _check_dependency_members(db, sid, root, job["target_path"], plan["created_at"],
                                      pid, review_members)
        # checked_manifest 也用于历史观察。活动占用要求选中来源和未选推荐依赖均为最新，重扫开始即失效。
        if db.execute("""
            SELECT 1 FROM (
                SELECT snapshot_id FROM pkg_plan_source WHERE plan_id=?1
                UNION ALL
                SELECT snapshot_id FROM pkg_choice_dependency WHERE plan_id=?1
            ) x JOIN pkg_snapshot s ON s.id=x.snapshot_id
            JOIN pkg_snapshot newer ON newer.grant_id=s.grant_id
                AND newer.target_id=s.target_id AND newer.id>s.id
            LIMIT 1
        """, (pid,)).fetchone():
            raise ClaimConflict("活动计划来源已被替代")
        # 按单计划成员上限重建选中内容。未命中其他包的文件也须从原修订取摘要。
        expected = set()
        rows = db.execute(f"""
            SELECT frozen.* FROM pkg_decision d
            LEFT JOIN ({_FROZEN_FILES}) frozen
              ON frozen.snapshot_id=d.snapshot_id AND frozen.object_id=d.object_id
            WHERE d.plan_id=? AND d.disposition='proposed' LIMIT 10001
        """, (pid, pid))
        for index, row in enumerate(rows):
            if (index >= 10000 or row["status"] not in ("exact", "no_package_match")
                    or not _valid_frozen_file(row)):
                raise ClaimConflict("活动计划占用缺少有效文件证据")
            expected.add(claim_fingerprint("content", row["sha1"].lower(), row["verified_size"]))
        if len(expected) != contents or any(key not in expected for key, in db.execute("""
            SELECT fingerprint FROM pkg_claim WHERE plan_id=? AND kind='content'
        """, (pid,))):
            raise ClaimConflict("活动计划占用内容不符")
        # 路径占用可选，只有原报告摘要能区分未指定目标与占用丢失。
        # 全局预览及普通新增在同一事务逐计划复核，计数不跨计划或报告回调传递。
        counts = {} if check_sources and db.in_transaction else None
        if not _history_digest_matches(db, plan, proofs, manifests, seal_counts=counts):
            raise ClaimConflict("活动计划占用与冻结报告不符")
        if check_sources:
            _check_active_source(db, pid, counts)


def _check_active_source(db: sqlite3.Connection, pid: int,
                         counts: dict[tuple[int, str], int] | None) -> None:
    try:
        _check_choice_sources(db, pid, seal_counts=counts)
    except PermissionError as exc:
        raise ClaimConflict("活动计划来源证据不完整") from exc


def _check_active_sources(db: sqlite3.Connection, first: ClaimKey) -> None:
    """候选新增占用须能独立验证来源。已有计划重放另按调用方完整输入核验。"""
    for pid, in db.execute("""
        SELECT id FROM pkg_plan WHERE scope_id=? AND account_generation=?
          AND released_at IS NULL AND report_version=?
    """, (first.scope_id, first.account_generation, REPORT_VERSION)):
        # 仅检查现存依赖的重扫状态无法发现缺行，按冻结输入复核完整来源。
        # 报告后已有时间回调及过期释放写入，独立复核封存。
        _check_active_source(db, pid, None)


def _make_report(db: sqlite3.Connection, draft: MovieDraftPreview, coverage: tuple[LibraryCoverage, ...],
                 proofs: tuple[RootProof, ...], policy_digest: str, started: int, deadline: int,
                 enabled: bool, admin: bool, review_members: _ReviewMembers = frozenset(),
                 *, check_sources: bool = False) -> MoviePlanReport:
    _check_active_claims(db, draft.keys[0], proofs, enabled, admin, review_members,
                         check_sources=check_sources)
    counts = _claim_counts(db, draft.keys)
    claimed = bool(counts["path"]) if "path" in counts else None
    digest = _report_digest(draft.report_digest, coverage, proofs, policy_digest)
    if not started <= now_ms() < deadline:
        raise ValueError("核验期间时间回退或证据已过期")
    return MoviePlanReport(draft, coverage, policy_digest, digest, deadline, claimed,
                           counts["content"], counts["version"])


@dataclass(frozen=True)
class MovieChoiceReview:
    """核对候选推荐和正式库。竞争及库命中证据未写入 v2 报告，入库仍待审。"""
    report: MoviePlanReport
    chosen: GroupKey
    competition: MovieCompetition
    alignment: Literal["matches", "differs", "undetermined"]
    reasons: tuple[str, ...]
    expires_at: int
    library_review: LibraryMovieReview | None
    evidence_digest: str

    @property
    def chosen_members(self) -> tuple[LibraryMemberReview, ...]:
        """按拟选组过滤，避免将其他候选的库命中归给本组。"""
        if self.library_review is None:
            return ()
        return tuple(m for m in self.library_review.members if m.group == self.chosen)


def _choice_value(value: object) -> object:
    if isinstance(value, frozenset):
        return sorted(value)
    raise ValueError("电影核对证据无法编码")


def _choice_bytes(value: object) -> bytes:
    encoded = json.dumps(value, default=_choice_value, allow_nan=False,
                         sort_keys=True, separators=(",", ":"))
    return encoded.encode("ascii")


def _choice_hash(value: object) -> str:
    return hashlib.sha256(_choice_bytes(value)).hexdigest()


def _library_result(review: LibraryMovieReview | None, hit_lists: dict | None = None) -> dict | None:
    if review is None:
        return None
    # 同内容的多个成员共用命中元组。按引用缓存，摘要只依赖值，避免展开笛卡尔积。
    hits = {}
    members = []
    for member in review.members:
        file = member.file
        ref = id(file.hits)
        if ref not in hits:
            rows = [asdict(hit) for hit in file.hits]
            hits[ref] = _choice_hash(rows)
            if hit_lists is not None:
                hit_lists[hits[ref]] = rows
        members.append((member.group, member.role, file.object_id, file.revision_id,
                        file.status, hits[ref]))
    return {"members": members, "versions": [asdict(v) for v in review.versions],
            "groups": [asdict(g) for g in review.group_matches], "reasons": review.reasons}


def _ratio(value: Fraction | None) -> tuple[int, int] | None:
    return None if value is None else (value.numerator, value.denominator)


def _selection_result(competition: MovieCompetition) -> dict | None:
    selection = competition.selection
    if selection is None:
        return None
    scores = []
    for score in selection.scores:
        parts = [(p.field, _ratio(p.weight), _ratio(p.utility), _ratio(p.share))
                 for p in score.contributions]
        scores.append((score.key, asdict(score.assessment), parts, _ratio(score.unknown_weight),
                       _ratio(score.lower), _ratio(score.upper)))
    return {"scores": scores, "capacity": asdict(selection.capacity),
            "reasons": selection.reasons, "proposed": selection.proposed,
            "recommended": selection.recommended}


def _validate_archive_movie(movie: MovieEvidence) -> None:
    # 待审身份可能未经常规评分验证。仅写入可识别的版本和规范 ID。
    if (movie.cut not in (None, "director", "extended", "theatrical")
            or movie.transfer not in (None, "remastered", "restored")
            or any(c.source not in ("tmdb", "douban") or c.media_type not in ("movie", "tv")
                   or type(c.native_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,31}", c.native_id)
                   or type(c.name) is not str
                   or (c.year is not None and (type(c.year) is not int or not 1000 <= c.year <= 9999))
                   for c in movie.candidates)):
        raise ValueError("电影身份无法安全存档")


def _archive_movie(movie: MovieEvidence) -> dict:
    _validate_archive_movie(movie)
    return {"snapshot_id": movie.snapshot_id, "object_id": movie.object_id,
            "cut": movie.cut, "transfer": movie.transfer, "candidates": _movie_candidates(movie)}


def _archive_facts(row: QualityFacts) -> dict:
    if ((row.height is not None and not _height(row.height))
            or any(v is not None and not _labels(v) for v in (row.audio, row.subtitles))
            or any(v is not None and not _label(v) for v in (row.source, row.dynamic_range))):
        raise ValueError("质量事实无法安全存档")
    return {"height": row.height, "audio": row.audio, "subtitles": row.subtitles,
            "source": row.source, "dynamic_range": row.dynamic_range}


def _choice_document(report: MoviePlanReport, chosen: GroupKey, candidates: Selection,
                     manifests: Mapping[int, str], quality: Mapping[GroupKey, MovieQuality],
                     competition: MovieCompetition, library_evidence: tuple[LibraryMovieEvidence, ...],
                     review: LibraryMovieReview | None, alignment: str, reasons: tuple[str, ...],
                     *, archive: bool = False) -> dict:
    """原指纹与脱敏存档共用结果编码。原指纹含原名，禁止将其输入文档持久化。"""
    facts = []
    if archive and set(quality) != {(g.snapshot_id, g.anchor_id) for g in competition.groups}:
        raise ValueError("存档缺少候选质量证据")
    for key, row in sorted(quality.items()):
        if archive:
            if (set(row.utilities).difference(_METRICS)
                    or any(_number(v) > 1 for v in row.utilities.values())
                    or (row.protections is not None and not _labels(row.protections))):
                raise ValueError("质量证据无法安全存档")
            measured = sorted((_archive_facts(m) for m in row.measured), key=_choice_hash)
            filename = _archive_facts(row.filename)
        else:
            measured = sorted(_choice_hash(asdict(m)) for m in row.measured)
            filename = asdict(row.filename)
        facts.append((key, {name: _ratio(_number(value)) for name, value in row.utilities.items()},
                      row.protections, measured, filename))
    sources = []
    for ref, t in sorted(candidates, key=lambda pair: pair[0].snapshot_id):
        source = ({"source": _archive_movie(t.source), "observed_at": t.observed_at,
                   "expires_at": t.expires_at} if archive else asdict(t))
        sources.append((asdict(ref), manifests[ref.snapshot_id], source))
    if archive:
        library = []
        for item in library_evidence:
            if any(type(n) is not int for n in (item.observed_at, item.expires_at)):
                raise ValueError("库身份证据时间无法存档")
            library.append({"root_id": item.root_id, "revision_id": item.revision_id,
                            "movie": _archive_movie(item.movie), "observed_at": item.observed_at,
                            "expires_at": item.expires_at})
        library.sort(key=_choice_hash)
    else:
        library = sorted(_choice_hash(asdict(item)) for item in library_evidence)
    hits = {} if archive else None
    document = {
        "format": ARCHIVE_VERSION if archive else CHOICE_VERSION,
        "report": report.report_digest, "chosen": chosen, "sources": sources,
        "quality": facts, "space": competition.space,
        "groups": [asdict(g) for g in competition.groups], "reasons": competition.reasons,
        "selection": _selection_result(competition),
        "coverage": [asdict(root) for root in report.coverage],
        "library_sources": library, "library_result": _library_result(review, hits),
        "alignment": alignment, "choice_reasons": reasons,
    }
    if archive:
        document["hit_lists"] = hits
    return document


def preview_movie_choice(store: Store, candidates: Selection, chosen: GroupKey,
                         proofs: tuple[RootProof, ...], *, target_path: str | None = None, quality: Mapping[GroupKey, MovieQuality],
                         enabled: bool = False, admin: bool = False, max_members: int = 10000,
                         weights: Mapping[str, int | float] = MappingProxyType({}),
                         hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                         limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = (),
                         library_evidence: tuple[LibraryMovieEvidence, ...] = ()
                         ) -> MovieChoiceReview:
    """只读核对，不为普通预览构建存档。"""
    result, _ = _prepare_choice(store, candidates, chosen, proofs, quality=quality, enabled=enabled,
                                admin=admin, max_members=max_members, weights=weights, hard=hard,
                                target_bytes=target_bytes, limits=limits, libraries=libraries,
                                library_evidence=library_evidence, archive=False, target_path=target_path)
    return result


def _prepare_choice(store: Store, candidates: Selection, chosen: GroupKey,
                    proofs: tuple[RootProof, ...], *, enabled: bool = False,
                    admin: bool = False, **options) -> tuple[MovieChoiceReview, bytes | None]:
    if enabled is not True or admin is not True:
        raise PermissionError("资源包计划预览未启用或权限不足")
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            started = now_ms()
            result = _build_choice(db, candidates, chosen, proofs, started=started, enabled=enabled,
                                   admin=admin, include_observations=True, **options)
            for ref, _ in candidates:
                _check_directory_times(db, ref.snapshot_id, started)
        # 未选中的候选也可能先到期，不能只检查所选成员的报告期限。
        if not started <= now_ms() < result[0].expires_at:
            raise ValueError("核验期间时间回退或候选证据已过期")
    return result


_FILE_MATCH_REASONS = {
    ("manifest_exact", True): "chosen_library_content_match",
    ("manifest_exact", False): "chosen_library_attachment_match",
    ("index_hit", None): "chosen_library_index_hit",
    ("size_conflict", None): "chosen_library_size_conflict",
}


def _file_match_reason(role: str, status: str) -> str | None:
    primary = role == "primary" if status == "manifest_exact" else None
    return _FILE_MATCH_REASONS.get((status, primary))


def _build_choice(db: sqlite3.Connection, candidates: Selection, chosen: GroupKey,
                  proofs: tuple[RootProof, ...], verifying_id: int | None = None, /, *,
                  target_path: str | None = None, started: int, archive: bool,
                  include_observations: bool = False,
                  quality: Mapping[GroupKey, MovieQuality],
                  enabled: bool = False, admin: bool = False, max_members: int = 10000,
                  weights: Mapping[str, int | float] = MappingProxyType({}),
                  hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                  limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = (),
                  library_evidence: tuple[LibraryMovieEvidence, ...] = ()
                  ) -> tuple[MovieChoiceReview, bytes | None]:
    """使用调用方事务，确保竞争证据和拟选草稿来自同一视图。"""
    if (len(candidates) < 2 or type(chosen) is not tuple or len(chosen) != 2
            or any(type(n) is not int or n <= 0 for n in chosen)):
        raise ValueError("需要至少两个候选和一个有效拟选组")
    selected = tuple((ref, t) for ref, t in candidates
                     if (ref.snapshot_id, t.source.object_id) == chosen)
    if len(selected) != 1:
        raise ValueError("拟选组必须唯一属于候选集合")
    weights = dict(weights)
    policy = _policy_input(hard, weights, target_bytes, limits)
    policy_digest = hashlib.sha256(policy.encode("ascii")).hexdigest()
    ordered = sorted(((ref, t.source) for ref, t in candidates), key=lambda row: row[0].snapshot_id)
    trees = {}
    rows = []
    files, space = _read_packages(db, tuple(ref for ref, _ in ordered), proofs,
                                  enabled, admin, max_members, trees, rows)
    manifests = {ref.snapshot_id: _current_movie_manifest(db, ref.snapshot_id, evidence, started)
                 for ref, evidence in candidates}
    # 评分和摘要共用同一份效用输入，避免二次读取可变映射。
    quality = {key: replace(row, utilities=dict(row.utilities)) for key, row in quality.items()}
    competition = _rank_movies(ordered, files, space, trees, quality, weights, hard,
                               target_bytes, limits)
    # 仅复核无推荐的旧存档。待审项仍须同修订、同根归属且位置早于建档，最后逐字核对存档。
    review_members: _ReviewMembers = frozenset()
    if verifying_id is not None and competition.selection is None:
        review_members = frozenset(
            (verifying_id, group.snapshot_id, member.object_id)
            for group in competition.groups if group.snapshot_id != chosen[0]
            for _, member in group.members if member.status == "stale_member"
        )
    review = None
    if libraries:
        review = _review_library_rows(db, competition, space, rows, proofs, libraries,
                                      library_evidence, started, enabled, admin, max_members)
        draft = _checked_movie_draft(db, selected, proofs, started, enabled, admin, max_members,
                                     include_items=True, target_path=target_path)
        report = _make_report(db, draft, review.coverage, proofs, policy_digest, started,
                              _deadline(selected, review.coverage), enabled, admin, review_members,
                              check_sources=include_observations)
    else:
        if library_evidence:
            raise ValueError("缺少正式库范围")
        # 空列表仍须核查是否漏报已授权根。
        report = _preview_report(db, selected, proofs, libraries, started, enabled, admin,
                                 max_members, policy_digest, target_path, review_members,
                                 check_sources=include_observations)
    deadline = min(report.evidence_expires_at, *(t.expires_at for _, t in candidates))
    for item in library_evidence:
        if type(item.expires_at) is int and started < item.expires_at < deadline:
            deadline = item.expires_at

    selection = competition.selection
    recommended = selection.recommended if selection else None
    reasons = set(competition.reasons)
    if review is None:
        reasons.add("library_matches_unchecked")
    else:
        # 全体候选的命中、版本和附件差异保留在 review 中。
        reasons.update(reason for reason in review.reasons
                       if reason in {"library_coverage_gap", "keep_library_version", "playback_unknown"})
        for member in review.members:
            if member.group != chosen:
                continue
            reason = _file_match_reason(member.role, member.file.status)
            if reason:
                reasons.add(reason)
        if any(chosen in match.exact_packages for match in review.group_matches):
            reasons.add("chosen_library_group_exact")
        if any(diff.package == chosen for match in review.group_matches for diff in match.differences):
            reasons.add("chosen_library_attachment_difference")
    if recommended is None:
        alignment = "undetermined"
        reasons.add("recommendation_unproven")
    elif recommended != chosen:
        alignment = "differs"
        reasons.add("different_recommendation")
    else:
        alignment = "matches"
    ordered_reasons = tuple(sorted(reasons))
    # 只读预览和归档复核共用当前观测，写入与计划校验无需扫描历史。
    if include_observations:
        report = replace(report, candidate_claimed_content_count=_candidate_claimed_content(
            db, competition, rows))
        report = _with_package_history(db, report, candidates, proofs, started, deadline, choice=True)
    inputs = (report, chosen, candidates, manifests, quality, competition,
              library_evidence, review, alignment, ordered_reasons)
    digest = _choice_hash(_choice_document(*inputs))
    payload = None
    if archive:
        document = _choice_document(*inputs, archive=True)
        document.update(evidence_version=CHOICE_VERSION, evidence_digest=digest,
                        policy=json.loads(policy), expires_at=deadline)
        payload = _choice_bytes(document)
        if len(payload) > ARCHIVE_LIMIT:
            raise ValueError("电影推荐存档过大")
    if not started <= now_ms() < deadline:
        raise ValueError("核验期间时间回退或候选证据已过期")
    return MovieChoiceReview(report, chosen, competition, alignment, ordered_reasons, deadline,
                             review, digest), payload


def _verify_choice_payload(payload: bytes, store: Store, candidates: Selection, chosen: GroupKey,
                           proofs: tuple[RootProof, ...], *, quality: Mapping[GroupKey, MovieQuality],
                           enabled: bool = False, admin: bool = False, **options) -> MovieChoiceReview:
    """重新核对范围、时效和推荐。仅比对规范字节，不解析不可信载荷。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包计划预览未启用或权限不足")
    if type(payload) is not bytes or not 0 < len(payload) <= ARCHIVE_LIMIT:
        raise ValueError("电影推荐存档大小或类型无效")
    result, expected = _prepare_choice(store, candidates, chosen, proofs, archive=True,
                                       quality=quality, enabled=enabled, admin=admin, **options)
    if payload != expected:
        raise ValueError("电影推荐存档与核对证据不符")
    return result


def reserve_movies(store: Store, selected: Selection, proofs: tuple[RootProof, ...], *, target_path: str | None = None,
                   enabled: bool = False, admin: bool = False, max_members: int = 10000,
                   weights: Mapping[str, int | float] = MappingProxyType({}),
                   hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                   limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = ()) -> int:
    """在写锁内复算整批键。同输入沿用原计划和原期限，返回内部计划 ID。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包模拟占用未启用或权限不足")
    policy = _policy_input(hard, weights, target_bytes, limits)
    policy_digest = hashlib.sha256(policy.encode("ascii")).hexdigest()
    with store.write() as db:
        with _review_snapshot(db):
            started = now_ms()
            draft, coverage, deadline = _checked_inputs(
                db, selected, proofs, libraries, started, enabled, admin, max_members, target_path)
            checked_at = now_ms()
        return _save_plan(db, selected, proofs, started, draft, coverage, deadline, policy,
                          policy_digest, enabled, admin, checked_at=checked_at)


class _ChoiceArchive(NamedTuple):
    snapshot_id: int
    object_id: int
    report_digest: str
    evidence_version: str
    evidence_digest: str
    expires_at: int
    payload: bytes


def _choice_archive(review: MovieChoiceReview, payload: bytes | None) -> _ChoiceArchive:
    if payload is None:
        raise ValueError("缺少电影推荐存档")
    return _ChoiceArchive(*review.chosen, review.report.report_digest, CHOICE_VERSION,
                          review.evidence_digest, review.expires_at, payload)


def _ordinary_input_hash(report: str, movies: list, records: list, roots: list) -> str:
    """普通计划只绑定可从冻结行重建的证据。报告已覆盖策略、成员和占用键。"""
    return _choice_hash(["movie-draft-v5", report, sorted(movies), sorted(records), sorted(roots)])


def _legacy_choice_hash(digest: str, evidence_digest: str) -> str:
    return _choice_hash([ARCHIVE_VERSION, digest, evidence_digest, "snapshot-dependencies:v1"])


def _choice_input_hashes(digest: str, archive: _ChoiceArchive,
                         roots: list[tuple[int, int, str, str]]) -> tuple[str, str, str]:
    # V21 的存档没有快照依赖，不能复用为已绑定依赖的计划。
    legacy = _legacy_choice_hash(digest, archive.evidence_digest)
    return (*_archive_hashes(archive.payload, roots), legacy)


def _archive_hashes(payload: bytes, roots: list[tuple[int, int, str, str]]) -> tuple[str, str]:
    """新键绑定参与根的冻结行。旧键仅用于兼容已保存的计划。"""
    previous = _archive_input_hash(payload)
    return _choice_hash([ARCHIVE_VERSION, "root-evidence:v1", previous, sorted(roots)]), previous


def _archive_input_hash(payload: bytes) -> str:
    # 规范存档已含原推荐指纹和报告摘要。额外绑定脱敏字节，供无原片名的只读复核。
    return _choice_hash([ARCHIVE_VERSION, "snapshot-dependencies:v2", hashlib.sha256(payload).hexdigest()])


def _dependencies(candidates: Selection, chosen: GroupKey) -> tuple[int, ...]:
    return tuple(sorted(ref.snapshot_id for ref, _ in candidates if ref.snapshot_id != chosen[0]))


def _saved_dependencies(db: sqlite3.Connection, plan_id: int) -> tuple[int, ...]:
    return tuple(row[0] for row in db.execute("""
        SELECT snapshot_id FROM pkg_choice_dependency WHERE plan_id=? ORDER BY snapshot_id
    """, (plan_id,)))


def _save_dependencies(db: sqlite3.Connection, plan_id: int, expected: tuple[int, ...]) -> None:
    db.executemany("INSERT INTO pkg_choice_dependency(plan_id,snapshot_id) VALUES (?,?)",
                   ((plan_id, sid) for sid in expected))
    if not expected or _saved_dependencies(db, plan_id) != expected:
        raise sqlite3.IntegrityError("incomplete choice dependencies")


def _archive_matches(db: sqlite3.Connection, plan_id: int, expected: _ChoiceArchive) -> bool:
    saved = db.execute("""
        SELECT snapshot_id,object_id,report_digest,evidence_version,evidence_digest,expires_at,payload
        FROM pkg_choice_archive WHERE plan_id=? AND length(payload) BETWEEN 1 AND ?
    """, (plan_id, ARCHIVE_LIMIT)).fetchone()
    return saved is not None and tuple(saved) == expected


def reserve_movie_choice(store: Store, candidates: Selection, chosen: GroupKey,
                         proofs: tuple[RootProof, ...], *, target_path: str | None = None, quality: Mapping[GroupKey, MovieQuality],
                         enabled: bool = False, admin: bool = False, max_members: int = 10000,
                         weights: Mapping[str, int | float] = MappingProxyType({}),
                         hard: HardPolicy = HardPolicy(), target_bytes: int | None = None,
                         limits: Limits = Limits(), libraries: tuple[LibraryRef, ...] = (),
                         library_evidence: tuple[LibraryMovieEvidence, ...] = ()) -> int:
    """只占用拟选组，其他竞争成员仅作证据。推荐不确定或不一致仍保留待审。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包模拟占用未启用或权限不足")
    weights = dict(weights)
    policy = _policy_input(hard, weights, target_bytes, limits)
    with store.write() as db:
        # 首次写入前确认仍持有原事务，避免在替换后的事务中释放或新增占用。
        with _review_snapshot(db):
            started = now_ms()
            review, payload = _build_choice(
                db, candidates, chosen, proofs, started=started, archive=True, quality=quality, enabled=enabled,
                admin=admin, max_members=max_members, weights=weights, hard=hard, target_bytes=target_bytes,
                limits=limits, libraries=libraries, library_evidence=library_evidence,
                target_path=target_path)
            report = review.report
            selected = tuple((ref, t) for ref, t in candidates
                             if (ref.snapshot_id, t.source.object_id) == chosen)
            # 尚未分配计划 ID，0 仅用于本次写事务内匹配待审成员。
            review_members = frozenset(
                (0, group.snapshot_id, member.object_id)
                for group in review.competition.groups if group.snapshot_id != chosen[0]
                for _, member in group.members if member.status == "stale_member"
            )
            for ref, _ in candidates:
                if ref.snapshot_id == chosen[0]:
                    continue
                job = _snapshot_job(db, ref.root_id, proofs, auth_version=ref.auth_version,
                                    snapshot_id=ref.snapshot_id, enabled=enabled, admin=admin)
                _check_dependency_members(db, ref.snapshot_id, ref.root_id, job["target_path"],
                                          started, 0, review_members)
            archive = _choice_archive(review, payload)
            dependencies = _dependencies(candidates, chosen)
            checked_at = now_ms()
        return _save_plan(db, selected, proofs, started, report.draft, report.coverage,
                          review.expires_at, policy, report.policy_digest, enabled, admin, archive,
                          dependencies, checked_at=checked_at)


def _save_plan(db: sqlite3.Connection, selected: Selection, proofs: tuple[RootProof, ...],
               started: int, draft: MovieDraftPreview, coverage: tuple[LibraryCoverage, ...],
               deadline: int, policy: str, policy_digest: str, enabled: bool, admin: bool,
               archive: _ChoiceArchive | None = None, dependencies: tuple[int, ...] = (),
               *, checked_at: int) -> int:
    """调用方持有写锁。保留旧草稿键，带存档的竞争计划使用独立键。"""
    report = _report_digest(draft.report_digest, coverage, proofs, policy_digest)
    keys = draft.keys
    space = keys[0].scope_id, keys[0].account_generation
    digest = _input_hash(selected, keys, policy_digest, coverage)
    now = checked_at
    if now < started or now >= deadline:
        raise ValueError("核验期间时间回退或证据已过期")
    db.execute("""
        UPDATE pkg_plan SET released_at=?, release_reason='expired'
        WHERE scope_id=? AND account_generation=? AND released_at IS NULL AND expires_at<=?
    """, (now, *space, now))
    saved_policy = db.execute("""
        SELECT id,config FROM pkg_policy WHERE scope_id=? AND account_generation=? AND digest=?
    """, (*space, policy_digest)).fetchone()
    if saved_policy and saved_policy[1] != policy:
        raise ValueError("策略摘要与配置不符")
    expected = [(key.kind, key.fingerprint) for key in keys]
    sources = sorted(ref.snapshot_id for ref, _ in selected)
    roots = _root_rows({(ref.root_id, ref.auth_version) for ref, _ in selected}
                       | {(lib.root_id, lib.auth_version) for lib in coverage}, proofs)
    movies = sorted((ref.snapshot_id, t.source.object_id,
                     json.dumps(_movie_candidates(t.source), separators=(",", ":")),
                     t.source.cut, t.source.transfer, t.observed_at, t.expires_at)
                    for ref, t in selected)
    records = [(root.root_id, root.auth_version, root.scan_id, root.updated_at, root.level,
                json.dumps(root.gaps, separators=(",", ":")), root.snapshot_id, root.digest)
               for root in coverage]
    if archive is None:
        keys_by_version = (_ordinary_input_hash(report, movies, records, roots), digest, digest)
    else:
        keys_by_version = _choice_input_hashes(digest, archive, roots)
    existing = db.execute("""
        SELECT id,created_at,expires_at,policy_id,report_version,report_digest,root_count FROM pkg_plan
        WHERE scope_id=? AND account_generation=? AND input_hash IN (?,?,?) AND released_at IS NULL
    """, (*space, *keys_by_version)).fetchall()
    if len(existing) > 1:
        raise ValueError("模拟计划输入重复")
    existing = existing[0] if existing else None
    decisions = [(item.snapshot_id, item.object_id, item.role, item.disposition,
                  item.reason, item.assignment, item.protection_anchor, len(item.candidates)) for item in draft.items]

    def candidates() -> Iterator[tuple[int, int, int]]:
        for item in draft.items:
            for target in sorted(item.candidates):
                yield item.snapshot_id, item.object_id, target

    def candidates_match(pid: int) -> bool:
        links = db.execute("""
            SELECT snapshot_id,object_id,candidate_id FROM pkg_candidate
            WHERE plan_id=? ORDER BY snapshot_id,object_id,candidate_id
        """, (pid,))
        return all(a == b for a, b in zip_longest(map(tuple, links), candidates()))

    def decisions_match(pid: int) -> bool:
        stored = db.execute("""
            SELECT snapshot_id,object_id,role,disposition,reason,assignment,protection_anchor,candidate_count
            FROM pkg_decision WHERE plan_id=? ORDER BY snapshot_id,object_id
        """, (pid,))
        return all(a == b for a, b in zip_longest(map(tuple, stored), decisions))

    def files_match(pid: int) -> bool:
        files = db.execute("""
            SELECT snapshot_id,object_id,revision_id,fingerprint,sha1_source,outcome,status,
                   exact_sha1,verified_size FROM pkg_file_evidence
            WHERE plan_id=? ORDER BY snapshot_id,object_id
        """, (pid,))
        return all(a == b for a, b in zip_longest(map(tuple, files), draft.frozen_files))

    def movies_match(pid: int) -> bool:
        identities = db.execute("""
            SELECT snapshot_id,object_id,candidates,cut,transfer,observed_at,expires_at
            FROM pkg_movie_evidence WHERE plan_id=? ORDER BY snapshot_id
        """, (pid,))
        return list(map(tuple, identities)) == movies

    def claims_match(pid: int) -> bool:
        actual = db.execute("""
            SELECT kind,fingerprint FROM pkg_claim WHERE plan_id=? AND released_at IS NULL
            ORDER BY kind,fingerprint
        """, (pid,))
        return all(a == b for a, b in zip_longest(map(tuple, actual), expected))

    if existing:
        plan_id, created, expires, policy_id, version, saved_report, root_count = existing
        if archive is not None:
            if (not _archive_matches(db, plan_id, archive) or expires > deadline
                    or not dependencies or _saved_dependencies(db, plan_id) != dependencies):
                raise ValueError("已有计划推荐证据异常")
        if root_count != len(roots) or _saved_roots(db, plan_id) != roots:
            raise ValueError("已有计划根证据异常")
        if version != REPORT_VERSION or saved_report != report:
            raise ValueError("已有计划报告版本或摘要不符")
        if not saved_policy or saved_policy[0] != policy_id:
            raise ValueError("已有计划策略异常")
        bound = db.execute("""
            SELECT snapshot_id FROM pkg_plan_source WHERE plan_id=? ORDER BY snapshot_id
        """, (plan_id,))
        if [row[0] for row in bound] != sources:
            raise ValueError("已有计划来源异常")
        if not decisions_match(plan_id):
            raise ValueError("已有计划成员处置异常")
        if not candidates_match(plan_id):
            raise ValueError("已有计划候选关系异常")
        if not files_match(plan_id):
            raise ValueError("已有计划文件比较证据异常")
        if not movies_match(plan_id):
            raise ValueError("已有计划电影证据异常")
        saved = db.execute("""
            SELECT root_id,auth_version,scan_id,updated_at,level,gaps,snapshot_id,digest
            FROM pkg_coverage WHERE plan_id=? ORDER BY root_id
        """, (plan_id,))
        if [tuple(row) for row in saved] != records:
            raise ValueError("已有计划正式库覆盖异常")
        if (created > now or expires > deadline or not _valid_movie_window(db, plan_id, created, expires)
                or not claims_match(plan_id)):
            raise ValueError("已有计划时间或占用集合异常")
        if archive is not None:
            _check_choice_sources(db, plan_id, full_digest=digest)
    else:
        if archive is None:
            _check_active_claims(db, keys[0], proofs, enabled, admin, check_sources=True)
        else:
            _check_active_sources(db, keys[0])
        # 同一推荐换键后仍共享首个占用。先按活动唯一索引探测，其他冲突由插入约束兜底。
        if archive is not None and expected and db.execute("""
            SELECT 1 FROM pkg_claim WHERE scope_id=? AND account_generation=?
            AND kind=? AND fingerprint=? AND released_at IS NULL
        """, (*space, *expected[0])).fetchone():
            raise ClaimConflict("模拟占用冲突")
        expires = min(now + DRAFT_MS, deadline)
        policy_id = saved_policy[0] if saved_policy else db.execute("""
            INSERT INTO pkg_policy(scope_id,account_generation,digest,config) VALUES (?,?,?,?)
        """, (*space, policy_digest, policy)).lastrowid
        if not saved_policy and not db.execute("""
            SELECT 1 FROM pkg_policy WHERE id=? AND scope_id=? AND account_generation=?
                AND digest=? AND config=?
        """, (policy_id, *space, policy_digest, policy)).fetchone():
            raise sqlite3.IntegrityError("inconsistent plan policy")
        header = (*space, keys_by_version[0], now, expires, policy_id, REPORT_VERSION, report, len(roots))
        plan_id = db.execute("""
            INSERT INTO pkg_plan(scope_id,account_generation,input_hash,created_at,expires_at,policy_id,
                                 report_version,report_digest,root_count)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, header).lastrowid
        db.executemany("INSERT INTO pkg_plan_source(plan_id,snapshot_id) VALUES (?,?)",
                       ((plan_id, sid) for sid in sources))
        inserted = db.executemany("""
            INSERT INTO pkg_decision(plan_id,snapshot_id,object_id,role,disposition,reason,
                                     assignment,protection_anchor,candidate_count) VALUES (?,?,?,?,?,?,?,?,?)
        """, ((plan_id, *row) for row in decisions))
        if inserted.rowcount != len(decisions):
            raise sqlite3.IntegrityError("missing plan decision")
        db.executemany("""
            INSERT INTO pkg_candidate(plan_id,snapshot_id,object_id,candidate_id) VALUES (?,?,?,?)
        """, ((plan_id, *link) for link in candidates()))
        db.executemany("""
            INSERT INTO pkg_file_evidence(plan_id,snapshot_id,object_id,revision_id,fingerprint,
                sha1_source,outcome,status,exact_sha1,verified_size) VALUES (?,?,?,?,?,?,?,?,?,?)
        """, ((plan_id, *row) for row in draft.frozen_files))
        db.executemany("""
            INSERT INTO pkg_movie_evidence(plan_id,snapshot_id,object_id,candidates,cut,transfer,
                                           observed_at,expires_at) VALUES (?,?,?,?,?,?,?,?)
        """, ((plan_id, *row) for row in movies))
        db.executemany("""
            INSERT INTO pkg_coverage(plan_id,root_id,auth_version,scan_id,updated_at,level,
                                     gaps,snapshot_id,digest) VALUES (?,?,?,?,?,?,?,?,?)
        """, ((plan_id, *row) for row in records))
        db.executemany("""
            INSERT INTO pkg_root_evidence(plan_id,root_id,auth_version,storage,chain) VALUES (?,?,?,?,?)
        """, ((plan_id, *row) for row in roots))
        if archive is not None:
            inserted = db.execute("""
                INSERT INTO pkg_choice_archive(plan_id,snapshot_id,object_id,report_digest,evidence_version,
                                               evidence_digest,expires_at,payload)
                VALUES (?,?,?,?,?,?,?,?)
            """, (plan_id, *archive))
            if inserted.rowcount != 1:
                raise sqlite3.IntegrityError("missing choice archive")
            _save_dependencies(db, plan_id, dependencies)
        try:
            claimed = db.executemany("""
                INSERT INTO pkg_claim(plan_id,scope_id,account_generation,kind,fingerprint)
                VALUES (?,?,?,?,?)
            """, ((plan_id, *space, kind, fingerprint) for kind, fingerprint in expected))
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise ClaimConflict("模拟占用冲突") from exc
        if claimed.rowcount != len(expected):
            raise sqlite3.IntegrityError("missing plan claim")
        # 最后一条占用也可能触发失效。所有写入结束后再核对计划与来源。
        saved_header = db.execute("""
            SELECT scope_id,account_generation,input_hash,created_at,expires_at,policy_id,
                   report_version,report_digest,root_count
            FROM pkg_plan WHERE id=? AND released_at IS NULL
        """, (plan_id,)).fetchone()
        if not saved_header:
            raise sqlite3.IntegrityError("inactive plan")
        if tuple(saved_header) != header:
            raise sqlite3.IntegrityError("inconsistent plan header")
        if not claims_match(plan_id):
            raise sqlite3.IntegrityError("inconsistent plan claims")
        if archive is not None:
            # 仅索引候选导致的组外冲突可能缺少历史证据，提交前须能独立回读。
            _check_choice_sources(db, plan_id, full_digest=digest)
        else:
            if not decisions_match(plan_id):
                raise sqlite3.IntegrityError("inconsistent plan decisions")
            if not candidates_match(plan_id):
                raise sqlite3.IntegrityError("inconsistent plan candidates")
            if not files_match(plan_id):
                raise sqlite3.IntegrityError("inconsistent file evidence")
            if not movies_match(plan_id):
                raise sqlite3.IntegrityError("inconsistent movie evidence")
            # 占用触发器只核对根数量和授权绑定，父链须与本次可信证据逐项一致。
            if _saved_roots(db, plan_id) != roots:
                raise sqlite3.IntegrityError("inconsistent plan roots")
            # V30 写入触发器未核对封存扫描模式，普通计划也须在提交前回读绑定。
            saved_coverage = tuple(map(_bound_coverage, _saved_library_rows(db, plan_id)))
            if saved_coverage != coverage:
                raise sqlite3.IntegrityError("inconsistent library coverage")
    _check_source_positions(db, plan_id, created if existing else started)
    schema_version = db.execute("PRAGMA user_version").fetchone()[0]
    # 普通旧键可按完整输入重放，但不能借此绕过推荐来源核验。
    if archive is None and schema_version >= 21:
        if db.execute("SELECT 1 FROM pkg_choice_archive WHERE plan_id=?", (plan_id,)).fetchone() or (
            schema_version >= 22 and db.execute(
                "SELECT 1 FROM pkg_choice_dependency WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone()
        ):
            raise ValueError("普通计划混入推荐证据")
    if schema_version >= 29:
        _check_plan_disputes(db, plan_id, created if existing else now)
    # 回调若已提交，保存点只能阻止确认成功。调用方须以原输入重放核对。
    with _review_snapshot(db):
        if not now <= now_ms() < expires:
            raise ValueError("提交期间时间回退或计划已过期")
    return plan_id


@dataclass(frozen=True)
class SavedDecision:
    snapshot_id: int
    object_id: int
    role: str
    disposition: str
    reason: str
    assignment: str
    protection_anchor: int | None


@dataclass(frozen=True)
class DecisionPage:
    plan_id: int
    state: str
    detail_status: str
    member_count: int
    decision_count: int
    items: tuple[SavedDecision, ...]
    next_after: tuple[int, int] | None
    digest_status: str
    choice_status: Literal["missing", "unverified", "inconsistent"]
    claim_status: Literal["unknown", "missing", "inconsistent", "held", "expired_held", "released"] = "unknown"
    held_claim_count: int | None = None


def _history_members(db: sqlite3.Connection, plan: sqlite3.Row, proofs: tuple[RootProof, ...],
                     enabled: bool, admin: bool) -> tuple[int, bool, dict[PackageRef, tuple[sqlite3.Row, int]]]:
    versions = set()
    manifests = {}
    space = plan["scope_id"], plan["account_generation"]
    sources = db.execute("""
        SELECT x.snapshot_id,g.root_id,g.auth_version FROM pkg_plan_source x
        LEFT JOIN pkg_snapshot s ON s.id=x.snapshot_id
        LEFT JOIN pkg_scope g ON g.id=s.grant_id WHERE x.plan_id=?
    """, (plan["id"],))
    total = 0
    for sid, root, version in sources:
        if total >= 10000:
            raise ValueError("计划来源超过成员上限")
        if plan["released_at"] is None:
            job, count = checked_manifest(db, root, proofs, auth_version=version, snapshot_id=sid,
                                          enabled=enabled, admin=admin, max_members=10000-total)
        else:
            job, count = released_manifest(db, plan["id"], root, proofs, auth_version=version,
                                           snapshot_id=sid, enabled=enabled, admin=admin,
                                           max_members=10000-total)
        if not count or (job["scope_id"], job["account_generation"]) != space:
            raise PermissionError("计划来源不可用")
        versions.add((root, version))
        manifests[PackageRef(root, version, sid)] = (job, count)
        total += count
    if not total:
        raise PermissionError("计划来源不可用")
    for root, version in db.execute("SELECT root_id,auth_version FROM pkg_coverage WHERE plan_id=?",
                                    (plan["id"],)):
        _, grant = require_scope(db, root, proofs, auth_version=version, role="library",
                                 enabled=enabled, admin=admin)
        if (grant["scope_id"], grant["account_generation"]) != space:
            raise PermissionError("计划正式库范围不可用")
        versions.add((root, version))
    if plan["root_count"] is None:
        return total, plan["released_at"] is not None and not _saved_roots(db, plan["id"]), manifests
    return total, (plan["root_count"] == len(versions)
                   and _saved_roots(db, plan["id"]) == _root_rows(versions, proofs)), manifests


def _saved_gaps(encoded: str) -> tuple[str, ...]:
    gaps = json.loads(encoded)
    if not isinstance(gaps, list) or not all(isinstance(gap, str) for gap in gaps):
        raise ValueError("正式库覆盖缺口格式无效")
    return tuple(gaps)


# 同一修订的来源和独立核验结果可刷新，只读取冻结值。历史路径是否有效无法重建。
_FROZEN_FILES = """
    SELECT f.snapshot_id,f.object_id,f.revision_id,f.fingerprint,f.sha1_source,f.outcome,
           f.status,f.exact_sha1,f.verified_size,m.revision_id AS member_revision,m.kind,
           r.sha1,r.size,r.modified,r.fingerprint AS revision_fingerprint,
           f.status!='stale_member' AS is_current
    FROM pkg_file_evidence f LEFT JOIN pkg_member m
      ON m.snapshot_id=f.snapshot_id AND m.object_id=f.object_id
    LEFT JOIN cloud_revisions r ON r.id=f.revision_id AND r.object_id=f.object_id
    WHERE f.plan_id=?
"""


def _valid_frozen_file(row: sqlite3.Row) -> bool:
    if (row["member_revision"] != row["revision_id"] or row["kind"] != "file"
            or row["fingerprint"] != row["revision_fingerprint"]):
        return False
    issue = _issue(row)
    status = row["status"]
    if issue:
        return status == issue
    if status == "size_conflict":
        return True
    return (status in ("exact", "no_package_match") and row["verified_size"] == row["size"]
            and (status != "exact" or row["exact_sha1"] == row["sha1"].lower()))


def _saved_library_rows(db: sqlite3.Connection, pid: int) -> list[sqlite3.Row]:
    """按计划的历史作用域核对正式库封存，保留原始缺口编码供输入摘要复算。"""
    frozen = db.execute("""
        SELECT c.root_id,c.auth_version,p.scope_id,p.account_generation,c.scan_id,
               c.updated_at,c.level,c.gaps,c.snapshot_id,c.digest,
               CASE WHEN s.id=c.snapshot_id AND s.digest=c.digest THEN s.id END AS bound_snapshot,
               g.id AS bound_grant,s.id AS scan_snapshot,
               p.created_at,p.expires_at,scan.id AS bound_scan,scan.requested_at
        FROM pkg_coverage c JOIN pkg_plan p ON p.id=c.plan_id
        LEFT JOIN pkg_scope g ON g.root_id=c.root_id AND g.auth_version=c.auth_version
            AND g.role='library' AND g.scope_id=p.scope_id
            AND g.account_generation=p.account_generation
        LEFT JOIN cloud_roots r ON r.id=g.root_id AND r.scope_id=p.scope_id AND r.role='library'
        LEFT JOIN cloud_scans scan ON scan.id=c.scan_id AND scan.root_id=r.id
            AND scan.target_id=r.provider_id AND scan.target_path=r.path
        LEFT JOIN pkg_snapshot s ON s.scan_id=scan.id AND s.grant_id=g.id AND scan.mode='rescan'
            AND s.target_id=scan.target_id AND s.started_at=scan.requested_at
            AND s.package_id IS NULL AND s.position_id IS NULL AND s.digest_version=1
            AND s.sealed_at=c.updated_at
        WHERE c.plan_id=? ORDER BY c.root_id
    """, (pid,)).fetchall()
    return frozen


def _check_coverage_time(coverage: LibraryCoverage, created: int | None, deadline: int) -> None:
    """按保存时刻复核历史缺口。推荐证据的截止时间可晚于计划到期。"""
    updated = coverage.updated_at
    stale = "stale" in coverage.gaps
    if ("invalid_time" in coverage.gaps or (stale and updated is None)
            or (updated is not None and (
                bounded_int(updated) is None or created is None or updated > created
                or (stale and updated + LIBRARY_FRESH_MS >= created)
                or (not stale and deadline > updated + LIBRARY_FRESH_MS + 1)))):
        raise PermissionError("模拟计划正式库扫描时间无效")


def _valid_scan_shape(coverage: LibraryCoverage) -> bool:
    """只核对生成时可出现的组合，不用当前扫描状态推断历史。"""
    gaps = coverage.gaps
    if coverage.scan_id is None:
        return (coverage.updated_at is None and coverage.level == 0
                and gaps == ("no_frozen_manifest", "no_root_scan"))
    if coverage.updated_at is None:
        return False
    if gaps[-1:] == ("stale",):
        gaps = gaps[:-1]
    if coverage.level == 0:
        return gaps in (("no_frozen_manifest", "invalidated"),
                        ("no_frozen_manifest", "incomplete"))
    if coverage.level not in (2, 3):
        return False
    if coverage.snapshot_id is None:
        return gaps in (("no_frozen_manifest",), ("no_frozen_manifest", "manifest_invalid"),
                        ("no_frozen_manifest", "manifest_changed"))
    return gaps in ((), ("content_incomplete",))


def _bound_coverage(row: sqlite3.Row) -> LibraryCoverage:
    if row["bound_grant"] is None:
        raise PermissionError("模拟计划正式库历史授权不一致")
    # 只核对原扫描目标，不用后续扫描进度或更新时间改写历史覆盖。
    if row["scan_id"] != row["bound_scan"]:
        raise PermissionError("模拟计划正式库扫描目标不一致")
    coverage = LibraryCoverage(*row[:7], _saved_gaps(row["gaps"]), *row[8:10])
    _check_coverage_time(coverage, row["created_at"], row["expires_at"])
    # 清单失效或变化只会在匹配到原整根封存后产生，不恢复其精确命中资格。
    requires_manifest = "manifest_changed" in coverage.gaps or "manifest_invalid" in coverage.gaps
    # 有覆盖等级时，生成端一定检查匹配封存。零级扫描可能尚未完成，允许后续封存。
    unexpected_manifest = (coverage.level in (2, 3) and coverage.snapshot_id is None
                           and not requires_manifest and row["scan_snapshot"] is not None)
    if (unexpected_manifest or (requires_manifest and row["scan_snapshot"] is None)
            or coverage.snapshot_id != row["bound_snapshot"]
            or (coverage.snapshot_id is None) != ("no_frozen_manifest" in coverage.gaps)):
        raise PermissionError("模拟计划正式库封存绑定不一致")
    # 未封存的扫描也必须满足生成时的时序，后续进度不能替代归档时间。
    if coverage.scan_id is not None and (
            bounded_int(row["requested_at"]) is None or coverage.updated_at is None
            or row["requested_at"] > coverage.updated_at):
        raise PermissionError("模拟计划正式库扫描时间无效")
    if not _valid_scan_shape(coverage):
        raise PermissionError("模拟计划正式库扫描缺口不一致")
    return coverage


def _library_paths_valid(db: sqlite3.Connection, snapshot: int) -> bool:
    """v1 摘要未包含相对路径，按原封存父子关系核对，不依赖当前云端位置。"""
    return db.execute(f"""
        SELECT 1 FROM pkg_member m JOIN pkg_snapshot s ON s.id=m.snapshot_id
        WHERE m.snapshot_id=? AND ({_INVALID_MEMBER_PATH}) LIMIT 1
    """, (snapshot,)).fetchone() is None


def _library_seals_valid(db: sqlite3.Connection, coverage: tuple[LibraryCoverage, ...], *,
                         counts: dict[tuple[int, str], int] | None = None) -> bool:
    # 正式库封存没有独立总数。按原摘要核验明细，合法空库也必须匹配。
    remaining = LIBRARY_SEAL_MEMBER_LIMIT
    for library in coverage:
        if library.snapshot_id is None:
            continue
        if library.digest is None:
            return False
        count, valid = verify_manifest(db, library.snapshot_id, library.digest, remaining,
                                       limit_code="library_manifest_limit")
        if not valid or not _library_paths_valid(db, library.snapshot_id):
            return False
        # _file_rows 跳过目录。即使已过期，内容缺口也必须有文件依据。
        if "content_incomplete" in library.gaps and db.execute("""
            SELECT 1 FROM pkg_member WHERE snapshot_id=? AND kind='file' LIMIT 1
        """, (library.snapshot_id,)).fetchone() is None:
            return False
        if counts is not None:
            counts[library.snapshot_id, library.digest] = count
        remaining -= count
    return True


def _valid_movie_window(db: sqlite3.Connection, pid: int, created: int, expires: int) -> bool:
    """按创建时的草稿上限和 pkg_movie_create 的证据时序核验，允许回看已过期计划。"""
    return expires <= created + DRAFT_MS and db.execute("""
        SELECT 1 FROM pkg_movie_evidence e LEFT JOIN pkg_snapshot s ON s.id=e.snapshot_id
        WHERE e.plan_id=? AND (typeof(s.sealed_at)<>'integer' OR s.sealed_at>e.observed_at
                              OR e.observed_at>? OR e.expires_at<?) LIMIT 1
    """, (pid, created, expires)).fetchone() is None


def _history_digest_matches(db: sqlite3.Connection, plan: sqlite3.Row, proofs: tuple[RootProof, ...],
                            manifests: dict[PackageRef, tuple[sqlite3.Row, int]], *,
                            seal_counts: dict[tuple[int, str], int] | None = None) -> bool:
    """只使用已比对的根、封存成员和冻结证据。释放后仍计入原占用键。"""
    pid = plan["id"]
    if not _valid_movie_window(db, pid, plan["created_at"], plan["expires_at"]):
        return False
    space = plan["scope_id"], plan["account_generation"]
    policy = db.execute("""
        SELECT digest,config FROM pkg_policy WHERE id=? AND scope_id=? AND account_generation=?
    """, (plan["policy_id"], *space)).fetchone()
    if not policy or hashlib.sha256(policy["config"].encode("utf-8")).hexdigest() != policy["digest"]:
        return False
    keys = tuple(ClaimKey(*row) for row in db.execute("""
        SELECT scope_id,account_generation,kind,fingerprint FROM pkg_claim
        WHERE plan_id=? ORDER BY kind,fingerprint
    """, (pid,)))
    if not keys or any((k.scope_id, k.account_generation) != space for k in keys):
        return False

    refs = {ref.snapshot_id: ref for ref in manifests}
    trees = {ref.snapshot_id: _tree_members(db, job, ref.snapshot_id, count)
             for ref, (job, count) in manifests.items()}
    seals = {ref.snapshot_id: job["digest"] for ref, (job, _) in manifests.items()}
    files = {}
    locations = {}
    for row in db.execute(_FROZEN_FILES, (pid,)):
        if not _valid_frozen_file(row):
            return False
        file = FrozenFile(*row[:9])
        if file.snapshot_id not in refs:
            return False
        files[file.snapshot_id, file.object_id] = file
        # 与 _read_packages 一致，同一对象修订和比较状态合并快照引用。
        locations.setdefault((file.object_id, file.revision_id, file.status), []).append(file.snapshot_id)
    links = {}
    for sid, obj, candidate in db.execute("""
        SELECT snapshot_id,object_id,candidate_id FROM pkg_candidate WHERE plan_id=?
    """, (pid,)):
        links.setdefault((sid, obj), []).append(candidate)
    items = []
    for row in db.execute("""
        SELECT snapshot_id,object_id,role,disposition,reason,assignment,protection_anchor,candidate_count
        FROM pkg_decision WHERE plan_id=?
    """, (pid,)):
        sid, obj = row[:2]
        candidates = tuple(links.pop((sid, obj), ()))
        if len(candidates) != row[7]:
            return False
        comparison = None
        file = files.get((sid, obj))
        if file:
            ids = locations[obj, file.revision_id, file.status]
            comparison = FileComparison(obj, file.revision_id, file.status, snapshot_ids=tuple(ids),
                                        verified_size=file.verified_size)
        items.append(MovieDraftItem(*row[:6], candidates, row[6], comparison))
    if links:
        return False

    try:
        movies = [FrozenMovie(refs[sid], obj, json.loads(candidates), cut, transfer)
                  for sid, obj, candidates, cut, transfer in db.execute("""
                      SELECT snapshot_id,object_id,candidates,cut,transfer
                      FROM pkg_movie_evidence WHERE plan_id=?
                  """, (pid,))]
        coverage = tuple(map(_bound_coverage, _saved_library_rows(db, pid)))
        if not _library_seals_valid(db, coverage, counts=seal_counts):
            return False
        member_digest = _draft_digest(movies, proofs, trees, seals, files, keys, items)
        return _report_digest(member_digest, coverage, proofs, policy["digest"]) == plan["report_digest"]
    except (KeyError, ValueError, TypeError, RecursionError, PermissionError, CoverageError):
        # 冻结 JSON 损坏或关联对象缺失。不得回查最新索引补齐。
        return False


def _choice_archive_status(db: sqlite3.Connection, plan_id: int) -> Literal[
        "missing", "unverified", "inconsistent"]:
    """仅判定存档存在性，V22 起孤立依赖不能按普通计划处理。"""
    if db.execute("SELECT 1 FROM pkg_choice_archive WHERE plan_id=?", (plan_id,)).fetchone():
        return "unverified"
    if db.execute("SELECT 1 FROM pkg_choice_dependency WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone():
        return "inconsistent"
    return "missing"


def verify_movie_choice(store: Store, plan_id: int, candidates: Selection, chosen: GroupKey,
                        proofs: tuple[RootProof, ...], *, quality: Mapping[GroupKey, MovieQuality],
                        enabled: bool = False, admin: bool = False,
                        libraries: tuple[LibraryRef, ...] = (),
                        library_evidence: tuple[LibraryMovieEvidence, ...] = (), **options
                        ) -> Literal["missing", "invalid", "inconsistent", "matched"]:
    """仅供内部用当前证据核对指定草稿。匹配不表示推荐获批，也不续期。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包推荐核对未启用或权限不足")
    if type(plan_id) is not int or not 0 < plan_id < 2**63:
        raise ValueError("无效的计划编号")
    with store.guard_session(), store.watch_changes() as observer:
        stamp = (_scan_version(observer),)
        with store.read() as db, _review_snapshot(db):
            started, plan = _choice_window(db, plan_id)
            status = _check_movie_choice(
                db, started, plan, candidates, chosen, proofs, quality=quality, enabled=enabled,
                admin=admin, libraries=libraries, library_evidence=library_evidence, **options)
        result = _finish_choice_check(status, started, plan["expires_at"])
        check_final_scan_version(observer, stamp)
        return result


def _choice_window(db: sqlite3.Connection, plan_id: int) -> tuple[int, sqlite3.Row]:
    started = now_ms()
    plan = db.execute("SELECT * FROM pkg_plan WHERE id=?", (plan_id,)).fetchone()
    if not plan:
        raise PermissionError("计划来源不可用")
    return started, plan


_ChoiceStatus = Literal["missing", "invalid", "inconsistent", "matched"]


def _finish_choice_check(status: _ChoiceStatus, started: int, expires: int) -> _ChoiceStatus:
    if status == "matched" and not started <= now_ms() < expires:
        return "invalid"
    return status


def _verify_movie_choice(db: sqlite3.Connection, plan_id: int, candidates: Selection, chosen: GroupKey,
                         proofs: tuple[RootProof, ...], **options) -> _ChoiceStatus:
    with _review_snapshot(db):
        started, plan = _choice_window(db, plan_id)
        status = _check_movie_choice(db, started, plan, candidates, chosen, proofs, **options)
        return _finish_choice_check(status, started, plan["expires_at"])


def _check_movie_choice(db: sqlite3.Connection, started: int, plan: sqlite3.Row,
                        candidates: Selection, chosen: GroupKey,
                        proofs: tuple[RootProof, ...], *, quality: Mapping[GroupKey, MovieQuality],
                        enabled: bool = False, admin: bool = False,
                        libraries: tuple[LibraryRef, ...] = (),
                        library_evidence: tuple[LibraryMovieEvidence, ...] = (), **options
                        ) -> _ChoiceStatus:
    plan_id = plan["id"]
    _, roots_ok, manifests = _history_members(db, plan, proofs, enabled, admin)
    if not roots_ok:
        return "inconsistent"
    archive_status = _choice_archive_status(db, plan_id)
    if archive_status != "unverified":
        return archive_status
    if plan["released_at"] is not None or not plan["created_at"] <= started < plan["expires_at"]:
        return "invalid"
    # 不从存档提取授权范围。由可信调用方重新提供竞争包及全部正式库。
    try:
        review, payload = _build_choice(
            db, candidates, chosen, proofs, plan_id, started=started, archive=True, quality=quality,
            enabled=enabled, admin=admin, libraries=libraries, library_evidence=library_evidence,
            **options)
    except ClaimConflict:
        return "inconsistent"
    except ValueError:
        return "invalid"
    library = review.library_review
    if library and ("library_binding_mismatch" in library.reasons or any(
            set(v.reasons).intersection({"library_evidence_invalid_time", "library_binding_mismatch",
                                         "library_identity_multiple"}) for v in library.versions)):
        return "invalid"
    report = review.report
    selected = tuple((ref, t) for ref, t in candidates
                     if (ref.snapshot_id, t.source.object_id) == chosen)
    digest = _input_hash(selected, report.draft.keys, report.policy_digest, report.coverage)
    expected = _choice_archive(review, payload)
    times = db.execute("""
        SELECT snapshot_id,object_id,observed_at,expires_at FROM pkg_movie_evidence WHERE plan_id=?
    """, (plan_id,)).fetchall()
    # v2 报告摘要不包含电影观测时间和竞争证据，须另核对。
    evidence = selected[0][1]
    dependencies = _saved_dependencies(db, plan_id)
    if (not dependencies and _archive_matches(db, plan_id, expected)
            and plan["input_hash"] == _choice_hash([ARCHIVE_VERSION, digest, review.evidence_digest])):
        return "missing"
    seal_counts = {} if db.in_transaction else None
    if (dependencies != _dependencies(candidates, chosen)
            or not _archive_matches(db, plan_id, expected) or tuple(manifests) != (selected[0][0],)
            or list(map(tuple, times)) != [(*chosen, evidence.observed_at, evidence.expires_at)]
            or plan["input_hash"] not in _choice_input_hashes(digest, expected, _saved_roots(db, plan_id))
            or plan["report_version"] != REPORT_VERSION or plan["report_digest"] != report.report_digest
            or plan["expires_at"] != min(plan["created_at"] + DRAFT_MS, review.expires_at)
            or not _history_digest_matches(db, plan, proofs, manifests, seal_counts=seal_counts)):
        return "inconsistent"
    # 当前输入能重建推荐，也必须能从历史封存独立核对来源。
    try:
        _check_choice_sources(db, plan_id, full_digest=digest, seal_counts=seal_counts)
    except PermissionError:
        return "inconsistent"
    return "matched"


def _history_state(plan: sqlite3.Row, now: int) -> str:
    if plan["release_reason"] is not None:
        return plan["release_reason"]
    return ("clock_invalid" if now < plan["created_at"] else
            "expired" if now >= plan["expires_at"] else "unreleased")


def movie_plan_history(store: Store, plan_id: int, proofs: tuple[RootProof, ...], *,
                       enabled: bool = False, admin: bool = False, limit: int = 100,
                       after: tuple[int, int] | None = None) -> DecisionPage:
    """按快照和对象翻页。逐页复核 V20 起的冻结报告，不确认占用有效或审批状态。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包计划历史未启用或权限不足")
    if (type(plan_id) is not int or not 0 < plan_id < 2**63
            or type(limit) is not int or not 1 <= limit <= 200
            or after is not None and (type(after) is not tuple or len(after) != 2
                                      or any(type(v) is not int or not 0 < v < 2**63 for v in after))):
        raise ValueError("无效的计划或分页参数")
    with store.guard_session(), store.watch_changes() as observer:
        stamp = (_scan_version(observer),)
        with store.read() as db, _review_snapshot(db):
            snapshot = _history_snapshot(db, plan_id, proofs, enabled, admin, limit, after)
        page = _finish_history_page(*snapshot)
        check_final_scan_version(observer, stamp)
        return page


def _history_page(db: sqlite3.Connection, plan_id: int, proofs: tuple[RootProof, ...],
                  enabled: bool, admin: bool, limit: int, after: tuple[int, int] | None, *,
                  observe_ms: Callable[[int], None] | None = None,
                  seal_counts: dict[tuple[int, str], int] | None = None) -> DecisionPage:
    if seal_counts is not None and not db.in_transaction:
        raise PermissionError("模拟报告复核快照已丢失")
    snapshot = _history_snapshot(db, plan_id, proofs, enabled, admin, limit, after, seal_counts=seal_counts)
    if seal_counts is None or observe_ms is None:
        return _finish_history_page(*snapshot, observe_ms=observe_ms)
    with _review_snapshot(db):
        return _finish_history_page(*snapshot, observe_ms=observe_ms)


def _history_snapshot(db: sqlite3.Connection, plan_id: int, proofs: tuple[RootProof, ...],
                      enabled: bool, admin: bool, limit: int,
                      after: tuple[int, int] | None, *,
                      seal_counts: dict[tuple[int, str], int] | None = None) -> tuple[sqlite3.Row, DecisionPage]:
    plan = db.execute("SELECT * FROM pkg_plan WHERE id=?", (plan_id,)).fetchone()
    if not plan:
        raise PermissionError("计划来源不可用")
    total, roots_ok, manifests = _history_members(db, plan, proofs, enabled, admin)
    # v1 摘要未覆盖相对路径，整份报告的成员须在分页前与封存父链一致。
    count, matched, missing, expected_files, saved_files = db.execute(f"""
        SELECT count(*),count(m.object_id),sum(d.candidate_count IS NOT NULL AND
            d.candidate_count<>(SELECT count(*) FROM pkg_candidate c WHERE c.plan_id=d.plan_id
                AND c.snapshot_id=d.snapshot_id AND c.object_id=d.object_id)),
            sum(m.kind='file'),count(f.object_id)
        FROM pkg_decision d
        LEFT JOIN pkg_file_evidence f ON f.plan_id=d.plan_id
            AND f.snapshot_id=d.snapshot_id AND f.object_id=d.object_id
        LEFT JOIN pkg_plan_source x ON x.plan_id=d.plan_id AND x.snapshot_id=d.snapshot_id
        LEFT JOIN pkg_snapshot s ON s.id=x.snapshot_id
        LEFT JOIN pkg_member m ON m.snapshot_id=s.id AND m.object_id=d.object_id
            AND NOT ({_INVALID_MEMBER_PATH})
        WHERE d.plan_id=?
    """, (plan_id,)).fetchone()
    status = "inconsistent"
    digest_status = "inconsistent"
    items = ()
    cursor = None
    # 旧计划已释放且没有文件证据，不能从现有索引补造。
    legacy = plan["report_version"] == LEGACY_REPORT and plan["released_at"] is not None
    files_ok = saved_files == expected_files or (not saved_files and legacy)
    missing_movie = db.execute("""
        SELECT 1 FROM pkg_plan_source x LEFT JOIN pkg_movie_evidence e
          ON e.plan_id=x.plan_id AND e.snapshot_id=x.snapshot_id
        WHERE x.plan_id=? AND e.object_id IS NULL LIMIT 1
    """, (plan_id,)).fetchone()
    if (roots_ok and total == count == matched and not missing and files_ok
            and (legacy or (plan["report_version"] == REPORT_VERSION and not missing_movie))):
        if plan["root_count"] is None:
            digest_status = "legacy_unverifiable"
        elif not legacy and _history_digest_matches(db, plan, proofs, manifests, seal_counts=seal_counts):
            digest_status = "matched"
    if digest_status != "inconsistent":
        status = "rows_complete"
        rows = db.execute("""
            SELECT snapshot_id,object_id,role,disposition,reason,assignment,protection_anchor
            FROM pkg_decision WHERE plan_id=? AND (snapshot_id,object_id)>(?,?)
            ORDER BY snapshot_id,object_id LIMIT ?
        """, (plan_id, *(after or (0, 0)), limit+1)).fetchall()
        items = tuple(SavedDecision(*row) for row in rows[:limit])
        if len(rows) > limit:
            cursor = items[-1].snapshot_id, items[-1].object_id
    elif not count and plan["released_at"] is not None:
        # V15 和 V16 共用报告版本，已释放且零行时无法断言来自旧版。
        if plan["report_version"] is None and plan["report_digest"] is None:
            status = "legacy_no_report"
            digest_status = "legacy_unverifiable"
        elif legacy:
            status = "legacy_or_missing"
            digest_status = "legacy_or_missing"
    # v2 报告核验独立于推荐证据。存在存档也不能据此认定推荐有效。
    page = DecisionPage(plan_id, "unknown", status, total, count, items, cursor, digest_status,
                        _choice_archive_status(db, plan_id))
    # 摘要绑定键集合，但不绑定释放时间。仅核对本计划，不把后来复用同键的计划计入。
    if plan["report_version"] != REPORT_VERSION or plan["root_count"] is None:
        return plan, page
    keys, held, mismatch = db.execute("""
        SELECT count(*),count(*)-count(released_at),
               sum(released_at IS NOT ?)
        FROM pkg_claim WHERE plan_id=?
    """, (plan["released_at"], plan_id)).fetchone()
    if not keys:
        return plan, replace(page, claim_status="missing")
    if mismatch:
        return plan, replace(page, claim_status="inconsistent")
    if digest_status != "matched":
        return plan, page
    if plan["released_at"] is not None:
        return plan, replace(page, claim_status="released", held_claim_count=0)
    return plan, replace(page, claim_status="held", held_claim_count=held)


def _finish_history_page(plan: sqlite3.Row, page: DecisionPage, *,
                         observe_ms: Callable[[int], None] | None = None) -> DecisionPage:
    now = now_ms()
    if observe_ms is not None:
        observe_ms(now)
    state = _history_state(plan, now)
    if page.claim_status == "held":
        if state == "clock_invalid":
            return replace(page, state=state, claim_status="unknown", held_claim_count=None)
        if state == "expired":
            return replace(page, state=state, claim_status="expired_held")
    return replace(page, state=state)


# 摘要和缺证筛选必须使用相同的冻结证据口径。
MISSING_FILE_SQL = """d.role<>'directory' AND
    coalesce(f.status,'unavailable') NOT IN ('exact','no_package_match')"""


def _latest_snapshot_plan(db: sqlite3.Connection, snapshot_id: int) -> sqlite3.Row | None:
    return db.execute("""
        SELECT s.plan_id,p.created_at,p.expires_at,p.release_reason
        FROM pkg_plan_source s LEFT JOIN pkg_plan p ON p.id=s.plan_id
        WHERE s.snapshot_id=? ORDER BY s.plan_id DESC LIMIT 1
    """, (snapshot_id,)).fetchone()


def summary_plan_stamp(db: sqlite3.Connection, snapshot_id: int) -> tuple | None:
    """比较明细核验前后的最近计划及占用窗口，包括原先没有计划的快照。"""
    latest = _latest_snapshot_plan(db, snapshot_id)
    return tuple(latest) if latest is not None else None


def _summary_page_valid(db: sqlite3.Connection, page: DecisionPage) -> bool:
    """两次摘要读取都先检查存档与依赖是否成对，再深入核验来源。"""
    if (page.digest_status != "matched"
            or page.claim_status not in ("held", "expired_held", "released")):
        return False
    # missing 已由 _choice_archive_status 确认同时没有依赖。
    if page.choice_status == "missing":
        return True
    return page.choice_status == "unverified" and db.execute(
        "SELECT 1 FROM pkg_choice_dependency WHERE plan_id=? LIMIT 1", (page.plan_id,)
    ).fetchone() is not None


def summary_scan_stamp(db: sqlite3.Connection, summary: dict | None,
                       proofs: tuple[RootProof, ...], *, enabled: bool, admin: bool) -> tuple:
    """同一连接跨读快照比较正式库扫描和本地提交版本，不重复遍历成员。"""
    if summary is None:
        # 当前根撤权或首次创建计划也会使无计划清单失效。
        return _scan_stamp(_scan_version(db), [])
    libraries = authorize_summary_roots(db, int(summary["id"]), proofs, enabled=enabled, admin=admin)
    version = _scan_version(db)
    return _scan_stamp(version, [(root, _latest_library_scan(db, proof, grant))
                                 for root, proof, grant in libraries])


def _scan_stamp(version: int, scans: list[tuple[int, sqlite3.Row | None]]) -> tuple:
    # 无正式库时，推荐来源根仍可独立撤权，保留整库版本。
    return version, tuple(sorted((root, tuple(row) if row is not None else None)
                                 for root, row in scans))


def check_summary_state(db: sqlite3.Connection, snapshot_id: int, summary: dict | None,
                        proofs: tuple[RootProof, ...], *, enabled: bool, admin: bool,
                        observe_scan: Callable[[tuple], None] | None = None,
                        observe_ms: Callable[[int], None] | None = None) -> Callable[[], None] | None:
    """最终授权复核后重验冻结明细，再检查计划更替、释放和时效。"""
    with _review_snapshot(db):
        if summary is not None:
            pid = int(summary["id"])
            libraries = authorize_summary_roots(db, pid, proofs, enabled=enabled, admin=admin)
            # 在明细核验前固定版本，避免读事务中断并重开后把旧命中绑定到新版本。
            version = _scan_version(db) if observe_scan is not None else None
            scans = []
            # 处置原因和文件命中变化不一定影响汇总计数。
            seal_counts = {}
            page = _history_page(db, pid, proofs, enabled, admin, 1, None,
                                 observe_ms=observe_ms, seal_counts=seal_counts)
            if page.claim_status != summary["claim_status"] or not _summary_page_valid(db, page):
                raise PermissionError("模拟报告明细已变化")
            # 同一读事务内先由历史摘要核验封存预算，再统计正式库成员。
            changed, latest_evidence = _review_summary_libraries(
                db, pid, libraries, seal_counts=seal_counts, observe_ms=observe_ms,
                scans=scans if version is not None else None)
            if observe_scan is not None:
                observe_scan(_scan_stamp(version, scans) if version is not None else ())
        elif observe_scan is not None:
            observe_scan(_scan_stamp(_scan_version(db), []))
        latest = _latest_snapshot_plan(db, snapshot_id)
        if latest is None and summary is None:
            return
        if latest is None or summary is None or str(latest["plan_id"]) != summary["id"]:
            raise PermissionError("模拟报告状态已变化")

        last_checked_ms: int | None = None

        def check_time() -> None:
            nonlocal last_checked_ms
            # 游标绑定摘要，退出读事务后若跨期须整页重读，不能单独改写状态。
            now = now_ms()
            # 根窗口只记录整秒，扫描证据和计划时效还须防止同秒内回拨。
            if last_checked_ms is not None and now < last_checked_ms:
                raise PermissionError("模拟报告复核时间回拨")
            if observe_ms is not None:
                observe_ms(now)
            if (changed or (latest_evidence is not None and latest_evidence > now)) != summary.get("library_scan_changed", False):
                raise PermissionError("正式库扫描记录已变化")
            if (_history_state(latest, now) != summary["state"]
                    or (latest["release_reason"] is not None) != (summary["claim_status"] == "released")):
                raise PermissionError("模拟报告状态已变化")

            last_checked_ms = now

        check_time()
        return check_time


def snapshot_summary(db: sqlite3.Connection, snapshot_id: int, proofs: tuple[RootProof, ...], *,
                     enabled: bool = False, admin: bool = False,
                     observe_ms: Callable[[int], None] | None = None) -> dict | None:
    """只投影最近一份冻结报告在本包的计数，不披露其他包或推荐证据。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包计划历史未启用或权限不足")
    with _review_snapshot(db):
        latest = _latest_snapshot_plan(db, snapshot_id)
        if not latest:
            return None
        pid = latest[0]
        seal_counts = {}
        page = _history_page(db, pid, proofs, enabled, admin, 1, None,
                             observe_ms=observe_ms, seal_counts=seal_counts)
        if not _summary_page_valid(db, page):
            raise PermissionError("模拟报告无法核验")
        libraries = authorize_summary_roots(db, pid, proofs, enabled=enabled, admin=admin)
        changed, latest_evidence = _review_summary_libraries(
            db, pid, libraries, seal_counts=seal_counts, observe_ms=observe_ms)
        proposed, retained, missing = db.execute(f"""
            SELECT sum(d.disposition='proposed'),sum(d.disposition='retain'),sum({MISSING_FILE_SQL})
            FROM pkg_decision d LEFT JOIN pkg_file_evidence f USING(plan_id,snapshot_id,object_id)
            WHERE d.plan_id=? AND d.snapshot_id=?
        """, (pid, snapshot_id)).fetchone()
        # 摘要已核验同一事务内的冻结覆盖记录。不能从所选库推断全局查重完成。
        coverage = db.execute("SELECT gaps FROM pkg_coverage WHERE plan_id=?", (pid,)).fetchall()
        frozen = "no_evidence"
        if coverage:
            frozen = "gaps" if any(_saved_gaps(row[0]) for row in coverage) else "recorded"
        # 统计期间可能跨过正式库覆盖截止时间。保留冻结证据，要求重新读取占用状态。
        now = now_ms()
        if observe_ms is not None:
            observe_ms(now)
        if latest_evidence is not None and latest_evidence > now:
            changed = True
        if _history_state(latest, now) != page.state:
            raise PermissionError("模拟报告时效已变化")
        return {"id": str(pid), "state": page.state, "claim_status": page.claim_status,
                "proposed": proposed, "retained": retained,
                "missing": missing, "frozen_library": frozen,
                **({"library_scan_changed": True} if changed else {})}


def summary_evidence_stamp(db: sqlite3.Connection, summary: dict | None) -> tuple | None:
    """仅在同一请求内比较各读快照的计划输入、冻结报告、正式库覆盖记录和推荐证据。"""
    if summary is None:
        return None
    pid = int(summary["id"])
    plan = db.execute("SELECT input_hash,report_version,report_digest FROM pkg_plan WHERE id=?",
                      (pid,)).fetchone()
    if plan is None:
        raise PermissionError("模拟计划缺失")
    coverage = tuple(map(tuple, db.execute("""
        SELECT root_id,auth_version,scan_id,updated_at,level,gaps,snapshot_id,digest
        FROM pkg_coverage WHERE plan_id=? ORDER BY root_id
    """, (pid,))))
    row = db.execute("""
        SELECT snapshot_id,object_id,report_digest,evidence_version,evidence_digest,expires_at,
               CASE WHEN length(payload) BETWEEN 1 AND ? THEN payload END
        FROM pkg_choice_archive WHERE plan_id=?
    """, (ARCHIVE_LIMIT, pid)).fetchone()
    dependencies = _saved_dependencies(db, pid)
    if row is None and not dependencies:
        return tuple(plan), coverage
    if row is None or not dependencies or type(row[-1]) is not bytes:
        raise PermissionError("模拟候选证据缺失")
    return tuple(plan), coverage, row[:-1], hashlib.sha256(row[-1]).digest(), dependencies


def _offline_plan_evidence(db: sqlite3.Connection, snapshot_id: int, proofs: tuple[RootProof, ...], *,
                           enabled: bool = False, admin: bool = False) -> dict:
    """供可信离线宿主在冻结副本上逐包比对。缺计划拒绝采集，结果不授予执行权限。"""
    return _collect_plan_evidence(db, snapshot_id, proofs, enabled, admin, [])


def _reconcile_offline_plans(db: sqlite3.Connection, expected: tuple[tuple[int, str], ...],
                             observed: tuple[int, ...], proofs: tuple[RootProof, ...], *,
                             pairing_key: bytes = b"",
                             expected_libraries: tuple[LibraryRef, ...] = (),
                             enabled: bool = False, admin: bool = False) -> tuple[dict, ...]:
    """独立清单与实测快照须一一对应。摘要相符不证明全库覆盖或执行资格。"""
    if enabled is not True or admin is not True:
        raise PermissionError("离线计划对账未启用或权限不足")
    if (type(expected) is not tuple or type(observed) is not tuple or not expected
            or len(expected) != len(observed)
            or any(type(row) is not tuple or len(row) != 2 or type(row[1]) is not str
                   or not re.fullmatch(r"[0-9a-f]{64}", row[1]) for row in expected)):
        raise PermissionError("离线计划清单不完整")
    ids = tuple(row[0] for row in expected)
    if (any(type(i) is not int or not 0 < i < 2**63 for i in ids + observed)
            or len(set(ids)) != len(ids) or set(ids) != set(observed)):
        raise PermissionError("离线计划清单重复或错包")

    if (type(expected_libraries) is not tuple or not expected_libraries
            or any(type(ref) is not LibraryRef
                   or any(type(v) is not int or not 0 < v < 2**63
                          for v in (ref.root_id, ref.auth_version)) for ref in expected_libraries)):
        raise PermissionError("预期正式库清单无效")
    roots = {ref.root_id: ref.auth_version for ref in expected_libraries}
    if len(roots) != len(expected_libraries):
        raise PermissionError("预期正式库清单重复")

    # 可信调用方为同一副本的前后采集共用一次性随机值，避免直接散列小整数。
    if type(pairing_key) is not bytes or len(pairing_key) != 32:
        raise PermissionError("离线计划配对参数无效")
    scope = hmac.digest(pairing_key, b"offline-plan-scope-v1", "sha256").hex()
    # 同批快照共用独立清单，实测计划摘要仍只描述现场。
    manifest_sha256 = _choice_hash(["offline-plan-libraries-v1", sorted(roots.items())])
    checks = []
    rows = []
    with _review_snapshot(db):
        for sid, wanted in sorted(expected):
            covered = {}
            evidence = _collect_plan_evidence(db, sid, proofs, enabled, admin, checks, covered)
            missing = len(roots.keys() - covered.keys())
            extra = len(covered.keys() - roots.keys())
            changed = sum(roots[r] != covered[r] for r in roots.keys() & covered.keys())
            matches = not (missing or extra or changed)
            tag = hmac.digest(pairing_key, b"offline-plan-snapshot-v1" + sid.to_bytes(8, "big"),
                              "sha256").hex()
            rows.append(dict(pairing_scope=scope, snapshot_tag=tag,
                             expected_sha256=wanted, actual=evidence,
                             expected_libraries_sha256=manifest_sha256,
                             missing_roots=missing, unexpected_roots=extra,
                             version_mismatches=changed, library_manifest_matches=matches,
                             digest_matches=wanted == evidence["sha256"],
                             requires_review=(not matches or evidence["frozen_library"] != "recorded"
                                              or wanted != evidence["sha256"]
                                              or evidence["state"] != "unreleased"
                                              or evidence["library_scan_changed"])))
        for check in checks:
            check()
    batch = _offline_plan_batch_hash(rows)
    return tuple(dict(row, batch_sha256=batch) for row in rows)


def _offline_plan_batch_hash(rows: list[dict] | tuple[dict, ...]) -> str:
    """绑定整批预期、实测及复核结论，允许重排，不认证来源。"""
    payload = [{k: v for k, v in row.items() if k != "batch_sha256"}
               for row in sorted(rows, key=lambda item: item["snapshot_tag"])]
    return _choice_hash(["offline-plan-batch-v1", payload])


def _index_offline_plans(rows: tuple[dict, ...]) -> tuple[dict[str, tuple[str, str, bool]], str, str, str]:
    scopes = set()
    if type(rows) is not tuple or not rows:
        raise PermissionError("离线计划配对缺少批次")
    result = {}
    manifests = set()
    for row in rows:
        if type(row) is not dict or type(row.get("actual")) is not dict:
            raise PermissionError("离线计划配对记录无效")
        fields = (row.get("snapshot_tag"), row.get("pairing_scope"),
                  row.get("expected_libraries_sha256"), row.get("expected_sha256"),
                  row["actual"].get("sha256"))
        if (any(type(v) is not str or not re.fullmatch(r"[0-9a-f]{64}", v) for v in fields)
                or type(row.get("requires_review")) is not bool or fields[0] in result):
            raise PermissionError("离线计划配对记录缺失或重复")
        tag, scope, manifest, expected, actual = fields
        scopes.add(scope)
        manifests.add(manifest)
        result[tag] = (expected, actual, row["requires_review"] or expected != actual)
    if len(manifests) != 1 or len(scopes) != 1:
        raise PermissionError("离线计划配对范围或清单混用")
    try:
        batch = _offline_plan_batch_hash(rows)
    except (TypeError, ValueError, RecursionError) as exc:
        raise PermissionError("离线计划配对批次格式无效") from exc
    if any(type(row.get("batch_sha256")) is not str or row["batch_sha256"] != batch
           for row in rows):
        raise PermissionError("离线计划配对批次不完整或混用")
    return result, manifests.pop(), scopes.pop(), batch


def _diff_offline_plans(before: tuple[dict, ...], after: tuple[dict, ...]) -> dict:
    """仅比对同一冻结副本系列的内部对账输出。配对标识不认证报告来源。"""
    old, previous, old_scope, _ = _index_offline_plans(before)
    new, current, new_scope, _ = _index_offline_plans(after)
    if old_scope != new_scope:
        raise PermissionError("离线计划配对范围混用")
    common = sorted(old.keys() & new.keys())
    changes = dict(added=tuple(sorted(new.keys() - old.keys())),
                   removed=tuple(sorted(old.keys() - new.keys())),
                   expected_changed=tuple(k for k in common if old[k][0] != new[k][0]),
                   actual_changed=tuple(k for k in common if old[k][1] != new[k][1]),
                   libraries_changed=previous != current)
    return dict(**changes, requires_review=any(changes.values()) or any(
        item[2] for batch in (old, new) for item in batch.values()))


def _offline_plan_receipt(rows: tuple[dict, ...], *, stage: str, batch: str, receipt: str,
                          candidate: str, aborted: bool) -> str:
    """采集时由可信调用方独立留存。绑定沿用 database_report 的验收标识。"""
    if (type(stage) is not str or stage not in ("T1", "T2")
            or type(aborted) is not bool or (stage == "T1" and aborted)
            or any(type(v) is not str or not re.fullmatch(r"[0-9a-f]{%d}" % n, v)
                   for v, n in ((batch, 32), (receipt, 32), (candidate, 64)))):
        raise PermissionError("离线计划阶段绑定无效")
    _, _, _, digest = _index_offline_plans(rows)
    return _choice_hash(["offline-plan-stage-v1", stage, batch, receipt, candidate, aborted, digest])


def _verify_offline_plan_stages(before: tuple[dict, ...], after: tuple[dict, ...], *,
                                t1_digest: str, t2_digest: str, batch: str, receipt: str,
                                candidate: str, aborted: bool) -> dict:
    """只接受独立留存的阶段摘要。中止后即便计划不变仍需复核。"""
    changes = _diff_offline_plans(before, after)
    for stage, rows, saved, stopped in (("T1", before, t1_digest, False),
                                        ("T2", after, t2_digest, aborted)):
        calculated = _offline_plan_receipt(rows, stage=stage, batch=batch, receipt=receipt,
                                           candidate=candidate, aborted=stopped)
        if type(saved) is not str or saved != calculated:
            raise PermissionError("离线计划阶段收据不匹配")
    return dict(changes, aborted=aborted, requires_review=aborted or changes["requires_review"])


def _capture_frozen_plan_stage(path: Path, *, stage: str, batch: str, receipt: str,
                               candidate: str, aborted: bool, expected: tuple[tuple[int, str], ...],
                               observed: tuple[int, ...], proofs: tuple[RootProof, ...],
                               expected_libraries: tuple[LibraryRef, ...], pairing_key: bytes,
                               enabled: bool = False, admin: bool = False) -> tuple[dict, tuple[dict, ...], str]:
    """仅供隔离调用方留存。数据库和计划必须在同一冻结副本事务中采集。"""
    if enabled is not True or admin is not True or stage not in ("T1", "T2"):
        raise PermissionError("冻结计划采集未授权")
    binding = dict(stage=stage, batch=batch, receipt=receipt, candidate=candidate)
    with _database_snapshot(path, **binding) as (db, report):
        rows = _reconcile_offline_plans(db, expected, observed, proofs, pairing_key=pairing_key,
                                       expected_libraries=expected_libraries, enabled=enabled, admin=admin)
        digest = _frozen_plan_digest(report, rows, aborted=aborted, **binding)
    return report, rows, digest


def _frozen_plan_digest(report: dict, rows: tuple[dict, ...], *, aborted: bool, stage: str,
                        batch: str, receipt: str, candidate: str) -> str:
    binding = dict(stage=stage, batch=batch, receipt=receipt, candidate=candidate)
    plan_digest = _offline_plan_receipt(rows, aborted=aborted, **binding)
    if (type(report) is not dict or report.get("database_complete") is not True
            or report.get("version") != 30 or any(report.get(k) != v for k, v in binding.items())
            or report.get("sha256") != hashlib.sha256(_encode(
                {k: v for k, v in report.items() if k != "sha256"})).hexdigest()):
        raise PermissionError("冻结计划数据库报告无效")
    return _choice_hash(["offline-frozen-plan-v1", report["sha256"], plan_digest])


def _verify_frozen_plan_stage(report: dict, rows: tuple[dict, ...], *, saved: str, aborted: bool,
                              stage: str, batch: str, receipt: str, candidate: str) -> None:
    """saved 必须来自独立留存的联合摘要。"""
    actual = _frozen_plan_digest(report, rows, aborted=aborted, stage=stage, batch=batch,
                                 receipt=receipt, candidate=candidate)
    if type(saved) is not str or saved != actual:
        raise PermissionError("冻结计划联合收据不匹配")


def _collect_plan_evidence(db: sqlite3.Connection, snapshot_id: int, proofs: tuple[RootProof, ...],
                           enabled: bool, admin: bool, checks: list[Callable[[], None]],
                           covered: dict[int, int] | None = None) -> dict:
    def encode_binary(value: object) -> dict:
        if isinstance(value, bytes):
            return {"binary": value.hex()}
        raise ValueError("计划证据类型无效")

    def digest(kind: str, value: object) -> str:
        data = json.dumps(["offline-plan-v1", kind, snapshot_id, value], default=encode_binary,
                          allow_nan=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("ascii")).hexdigest()

    last_ms = None

    def observe(now: int) -> None:
        nonlocal last_ms
        if last_ms is not None and now < last_ms:
            raise PermissionError("离线计划采集时间回拨")
        last_ms = now

    with _review_snapshot(db):
        summary = snapshot_summary(db, snapshot_id, proofs, enabled=enabled, admin=admin, observe_ms=observe)
        if summary is None:
            raise PermissionError("模拟计划缺失")
        frozen = summary_evidence_stamp(db, summary)
        scans = []
        check_time = check_summary_state(db, snapshot_id, summary, proofs, enabled=enabled,
                                         admin=admin, observe_scan=scans.append, observe_ms=observe)
        if check_time is None or len(scans) != 1:
            raise PermissionError("离线计划复核不完整")
        # 连接内 data_version 不可跨副本比较。仅保留有序的授权扫描记录摘要。
        result = {key: summary[key] for key in ("state", "claim_status", "proposed", "retained",
                                                 "missing", "frozen_library")}
        result["library_scan_changed"] = summary.get("library_scan_changed", False)
        result.update(plan_reference=digest("plan", summary["id"]),
                      frozen_sha256=digest("frozen", frozen),
                      scans_sha256=digest("scans", scans[0][1]))
        result["sha256"] = digest("report", result)
        check_time()
        checks.append(check_time)
        if covered is not None:
            # 复用已核验且参与摘要的冻结记录，不按预期清单查询其他根。
            for root, version, *_ in frozen[1]:
                if root in covered:
                    raise PermissionError("冻结正式库重复")
                covered[root] = version
        return result


def _check_comparison_refs(comparisons: list[tuple[int, int, dict]],
                           sealed_files: dict[tuple[int, int], tuple[int, int | None]]) -> None:
    """同一对象修订的同状态引用必须一致，不同状态不可占用同一位置。"""
    snapshot_count = len({snapshot for snapshot, _ in sealed_files})
    merged = {}
    claimed = {}
    for snapshot, obj, file in comparisons:
        ids = file["snapshot_ids"]
        revision, size = sealed_files[snapshot, obj]
        if (not isinstance(ids, list) or not ids or len(ids) > snapshot_count
                or any(type(i) is not int for i in ids) or snapshot not in ids
                or ids != sorted(set(ids))
                or any(sealed_files.get((i, obj)) != (revision, size) for i in ids)):
            raise PermissionError("模拟候选文件引用与封存快照不一致")
        status = file["status"]
        if merged.setdefault((obj, revision, status), ids) != ids:
            raise PermissionError("模拟候选同修订快照引用不一致")
        for i in ids:
            if claimed.setdefault((i, obj), status) != status:
                raise PermissionError("模拟候选快照引用状态冲突")


def _check_saved_boundary(db: sqlite3.Connection, pid: int) -> None:
    """计划只保存参与根，不能用子集重算全部增强根摘要。核对原授权的一致性。"""
    rows = db.execute("""
        WITH expected(root_id,auth_version) AS (
            SELECT g.root_id,g.auth_version FROM pkg_plan_source x
            JOIN pkg_snapshot s ON s.id=x.snapshot_id JOIN pkg_scope g ON g.id=s.grant_id
            WHERE x.plan_id=?
            UNION SELECT root_id,auth_version FROM pkg_coverage WHERE plan_id=?
        )
        SELECT p.root_count, count(*), count(g.id), count(DISTINCT g.chain_hash),
               count(DISTINCT g.account_fingerprint),
               (SELECT count(*) FROM pkg_root_evidence WHERE plan_id=p.id)
        FROM pkg_plan p CROSS JOIN expected x
        JOIN cloud_native_scopes n ON n.scope_id=p.scope_id
        LEFT JOIN pkg_root_evidence e ON e.plan_id=p.id AND e.root_id=x.root_id
            AND e.auth_version=x.auth_version AND e.storage=n.storage
        LEFT JOIN pkg_scope g ON g.root_id=e.root_id AND g.auth_version=e.auth_version
            AND g.scope_id=p.scope_id AND g.account_generation=p.account_generation
        WHERE p.id=? GROUP BY p.id
    """, (pid, pid, pid)).fetchone()
    if not rows or tuple(rows[1:]) != (rows[0], rows[0], 1, 1, rows[0]):
        raise PermissionError("模拟计划历史授权边界不一致")

    # 根注册键保留对象 ID，路径与启用状态则可能已变更。
    chains = db.execute("""
        SELECT e.chain,r.provider_id FROM pkg_root_evidence e
        JOIN pkg_plan p ON p.id=e.plan_id
        JOIN cloud_roots r ON r.id=e.root_id AND r.scope_id=p.scope_id
        WHERE e.plan_id=?
    """, (pid,)).fetchall()
    endpoints = {row[1] for row in chains}
    if len(endpoints) != rows[0]:
        raise PermissionError("模拟计划历史根标识不一致")
    for raw, endpoint in chains:
        try:
            chain = json.loads(raw)
            if (type(chain) is not list or not chain or chain[-1] != endpoint
                    or any(identifier(part) != part for part in chain)
                    or len(set(chain)) != len(chain) or not endpoints.isdisjoint(chain[:-1])
                    or json.dumps(chain, separators=(",", ":")) != raw):
                raise ValueError
        except (ValueError, TypeError, RecursionError) as exc:
            raise PermissionError("模拟计划历史父链无效") from exc


def _restore_archive_movie(movie: dict) -> MovieEvidence:
    if not isinstance(movie, dict) or movie.keys() != {
            "snapshot_id", "object_id", "cut", "transfer", "candidates"}:
        raise PermissionError("模拟候选电影身份归档字段无效")
    # 身份比较不依赖片名，归档只保留片名摘要和以 0 表示的未知年份。
    candidates = []
    if not isinstance(movie["candidates"], list):
        raise PermissionError("模拟候选电影身份归档无效")
    for entry in movie["candidates"]:
        if not isinstance(entry, list):
            raise PermissionError("模拟候选电影身份归档无效")
        source, media_type, native_id, digest, year = entry
        if (type(year) is not int or type(digest) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise PermissionError("模拟候选电影身份归档无效")
        candidates.append(Candidate("", source, media_type, native_id, year or None))
    evidence = MovieEvidence(movie["snapshot_id"], movie["object_id"], tuple(candidates),
                             movie["cut"], movie["transfer"])
    _validate_archive_movie(evidence)
    # 按 _movie_candidates 的五字段原序比较，保留片名摘要和重复项。
    if any(left > right for left, right in pairwise(movie["candidates"])):
        raise PermissionError("模拟计划电影身份候选顺序不一致")
    return evidence


def _check_library_group_summary(result: dict) -> None:
    """逐组证据核对通过后，检查生成端按集合排序的分组理由。"""
    expected = {"library_group_" + match["status"] for match in result["groups"]}
    # 同一库组可与一个包精确匹配，同时与另一个包存在附件差异。
    if any(match["differences"] for match in result["groups"]):
        expected.add("library_group_attachment_difference")
    reasons = result.get("reasons")
    if (not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons)
            or [r for r in reasons if r.startswith("library_group_")] != sorted(expected)):
        raise PermissionError("模拟候选正式库分组汇总理由不一致")


def _check_selected_group_matches(db: sqlite3.Connection, document: dict,
                                  valid_movies: dict[tuple[int, int], MovieEvidence],
                                  comparisons: list[tuple[int, int, dict]],
                                  coverage: dict[int, LibraryCoverage],
                                  member_snapshots: dict[int, LibraryCoverage],
                                  pending_packages: set[GroupKey], conflicts: set[str],
                                  hidden_sizes: dict[str, set[int]],
                                  seal_counts: dict[tuple[int, str], int]) -> None:
    """按封存命中列表核对所选组的主体和附件内容，多份相同附件分别计数。"""
    result = document["library_result"]
    chosen = document["chosen"]
    expected = set()
    if result is not None:
        # 沿用生成端的内容编号和排序，空命中列表的摘要不能标识内容。
        tokens = {(sid, obj): file["group_id"] or obj for sid, obj, file in comparisons}
        attachments: dict[GroupKey, list[tuple[str, int, int]]] = {}
        matched_tokens = {}
        primary_hits = set()
        primary_tokens = {}
        conflicting_groups = set()
        member_statuses = set()
        for group, role, obj, _, status, digest in result["members"]:
            member_statuses.add(status)
            token = tokens[group[0], obj]
            if role == "primary":
                primary_tokens[tuple(group)] = token
            if status == "size_conflict":
                conflicting_groups.add(tuple(group))
            if status == "manifest_exact":
                matched_tokens[digest] = token
                # _library_versions 只使用所有包主体的精确命中，附件不参与版本判定。
                if role == "primary":
                    primary_hits.add(digest)
            if role != "primary":
                attachments.setdefault(tuple(group), []).append((role, token, obj))
        packages: dict[int, list[GroupKey]] = {}
        for package, token in primary_tokens.items():
            if package not in pending_packages:
                packages.setdefault(token, []).append(package)
        exact_hits = {(hit["snapshot_id"], hit["object_id"]): matched_tokens[digest]
                      for digest, rows in document["hit_lists"].items()
                      for hit in rows if hit["snapshot_id"] is not None}
        content = {(hit["snapshot_id"], hit["object_id"])
                   for digest in primary_hits for hit in document["hit_lists"][digest]
                   if hit["snapshot_id"] is not None}
        # 只从已绑定且无缺口的历史快照重建归组，每个快照至多重建一次。
        by_snapshot = {row.snapshot_id: row for row in coverage.values() if not row.gaps}
        anchors = {}
        for key, token in exact_hits.items():
            if key in content:
                anchors.setdefault(key[0], {})[key] = token
        remaining = 10000
        rebuilt = {}
        possible_conflicts = set()
        verified_counts = {}
        # 生成端也为待复核主体保留一条库组记录，不能随理由一起省略。
        remaining_keys = set(content)

        def checked_count(snapshot: int) -> int:
            nonlocal remaining
            if snapshot not in verified_counts:
                # 同次来源核验已检查摘要和路径，所选组仍独立扣减预算。
                digest = manifests[snapshot].digest
                count = seal_counts.get((snapshot, digest))
                if count is None or count > remaining:
                    count, valid = verify_manifest(db, snapshot, digest, remaining,
                                                   limit_code="library_manifest_limit")
                    if not valid or not _library_paths_valid(db, snapshot):
                        raise PermissionError("模拟候选所选组正式库封存无效")
                remaining -= count
                verified_counts[snapshot] = count
            return verified_counts[snapshot]

        # 清单内索引命中也依赖封存证据。有缺口的库不参与精确归组和组外冲突扫描。
        manifests = by_snapshot | member_snapshots
        for snapshot in member_snapshots:
            checked_count(snapshot)

        # _rank_movies 仅在包间身份一致时产生 selection。归档排序改变了候选
        # 顺序，但此时作品键唯一，已知年份也至多一个，优先保留该年份。
        representative = None
        if valid_movies and document["selection"] is not None:
            movies = tuple(_restore_archive_movie(e["source"]) for _, _, e in document["sources"])
            versions = {(movie.cut, movie.transfer) for movie in movies}
            if len(versions) != 1:
                raise PermissionError("模拟候选资源包版本不一致")
            candidates = tuple(c for movie in movies for c in movie.candidates)
            if compare(candidates).work_key is None:
                raise PermissionError("模拟候选资源包代表身份不一致")
            representative = next((c for c in candidates if c.year is not None), candidates[0])

        movie_members: set[tuple[int, int]] = set()
        hidden_movie_conflicts: dict[str, bool] = {}
        hidden_files: dict[tuple[int, int], str] = {}
        archived_versions = {(v["snapshot_id"], v["object_id"]): v for v in result["versions"]}

        # 与 _library_versions 一致，缺口及没有电影提示的待审成员也会影响汇总。
        version_summary = {"library_identity_unknown"} if any(r.gaps for r in coverage.values()) else set()

        def rebuild(snapshot: int) -> None:
            if snapshot not in rebuilt:
                job = db.execute("""
                    SELECT g.scope_id,s.target_id,0 AS target_object_id,'' AS target_parent,
                           c.target_path AS target_name
                    FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
                    JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=g.root_id
                        AND c.target_id=s.target_id
                    WHERE s.id=?
                """, (snapshot,)).fetchone()
                count = checked_count(snapshot)
                if not job:
                    raise PermissionError("模拟候选所选组正式库封存无效")
                parent, files = _tree_members(db, job, snapshot, count)
                tree = group_tree(replace(parent, name=parent.name.rsplit("/", 1)[-1]), files)
                file_digests = {obj: digest.lower() for obj, digest in db.execute("""
                    SELECT m.object_id, r.sha1 FROM pkg_member m
                    JOIN cloud_revisions r ON r.id=m.revision_id AND r.object_id=m.object_id
                    WHERE m.snapshot_id=? AND m.kind='file'
                """, (snapshot,))} if conflicts or hidden_sizes else {}
                hidden_files.update({(snapshot, obj): digest for obj, digest in file_digests.items()
                                     if digest in hidden_sizes})
                conflicting = {obj for obj, digest in file_digests.items() if digest in conflicts}
                rebuilt[snapshot] = {g.key: g for g in _library_groups(tree, conflicting, anchors.get(snapshot, {}))}
                for row in tree:
                    key = (snapshot, row.assignment.member.object_id)
                    if row.movie_version_hint is None:
                        if row.review or key in content:
                            version_summary.add("library_identity_unknown")
                        continue
                    movie_members.add(key)
                    if key in valid_movies:
                        required = set(check_movie_hint(row, valid_movies[key]).reasons)
                        actual = set(archived_versions[key]["reasons"])
                        # 已归档成员的冲突按摘要传播。组外文件缺少当时的有效性与
                        # 完整索引命中，只能在同摘要有封存来源时容许该待审理由。
                        digest = file_digests.get(key[1])
                        if key[1] in conflicting:
                            required.add("library_size_conflict")
                        elif digest in hidden_sizes:
                            # 生成端跨库共用冲突集合，仅有效来源会记录该理由。
                            claimed = "library_size_conflict" in actual
                            if hidden_movie_conflicts.setdefault(digest, claimed) != claimed:
                                raise PermissionError("模拟候选正式库同摘要大小冲突记录不一致")
                            if claimed:
                                required.add("library_size_conflict")
                        if representative is None:
                            required.add("package_identity_unresolved")
                        elif not required:
                            required.update(compare((representative,) + valid_movies[key].candidates).reasons)
                            if not required:
                                movie = valid_movies[key]
                                same = (movie.cut, movie.transfer) in versions
                                if not same and key in content:
                                    required.add("library_content_version_conflict")
                                elif not actual and archived_versions[key]["relation"] != (
                                        "same_version" if same else "other_version"):
                                    raise PermissionError("模拟候选正式库版本关系与归档证据不一致")
                        if actual != required:
                            raise PermissionError("模拟候选正式库身份证据待审理由与封存提示不一致")

        # 生成端保留完整库根的所有电影主体，即使没有内容命中或身份证据。
        for snapshot in by_snapshot:
            rebuild(snapshot)
        if archived_versions.keys() != movie_members:
            raise PermissionError("模拟候选正式库版本与封存电影主体不一致")

        for version in archived_versions.values():
            relation = version["relation"]
            version_summary.add("library_identity_unknown" if relation == "review" else "library_" + relation)
        if any((item["movie"]["snapshot_id"], item["movie"]["object_id"]) not in movie_members
               for item in document["library_sources"]):
            version_summary.update(("library_binding_mismatch", "library_identity_unknown"))
        # 未选主体的比较结果也会影响共享摘要，先核实封存成员与包主体绑定。
        for match in result["groups"]:
            key = tuple(match["library"])
            if key not in remaining_keys:
                raise PermissionError("模拟候选所选组正式库主体重复或无命中")
            remaining_keys.remove(key)
            sealed = rebuilt.get(key[0], {}).get(key)
            if not sealed or _choice_bytes(match["members"]) != _choice_bytes(sealed.members):
                raise PermissionError("模拟候选所选组成员与正式库封存不一致")
            linked = match["exact_packages"] + [d["package"] for d in match["differences"]]
            if any(primary_tokens.get(tuple(package)) != exact_hits[key] for package in linked):
                raise PermissionError("模拟候选所选组与正式库主体证据不一致")
        if remaining_keys:
            raise PermissionError("模拟候选所选组正式库主体缺失")

        # 组外来源的大小冲突可能来自另一库，即使该库没有命中所选主体。
        if hidden_sizes and any(m["status"] == "review" for m in result["groups"]):
            hidden_conflicts = set()
            for snapshot in by_snapshot:
                checked_count(snapshot)
                for obj, digest, size in db.execute("""
                    SELECT m.object_id, r.sha1, r.size FROM pkg_member m
                    JOIN cloud_revisions r ON r.id=m.revision_id AND r.object_id=m.object_id
                    WHERE m.snapshot_id=? AND m.kind='file'
                """, (snapshot,)):
                    digest = digest.lower()
                    if (digest in hidden_sizes and digest not in hidden_movie_conflicts
                            and hidden_sizes[digest] != {size}):
                        hidden_conflicts.add(digest)
            # 同一摘要的大小冲突作用于全部库组。已完成比较的组排除该摘要，
            # 其余附件仍可独立解释待审。先汇总再判断，避免依赖归档顺序。
            for match in result["groups"]:
                key = tuple(match["library"])
                if match["status"] != "review":
                    for _, obj in match["members"]:
                        hidden_conflicts.discard(hidden_files.get((key[0], obj), ""))
            possible_conflicts = {key for key, digest in hidden_files.items() if digest in hidden_conflicts}
        confirmed = {(v["snapshot_id"], v["object_id"]) for v in result["versions"]
                     if v["relation"] == "same_version"}
        # 与生成端一致，同内容任一封存命中身份未决时，所有相关组均须复核。
        unresolved = {exact_hits[key] for key in content if key not in confirmed}
        disputed = {tokens[group] for group in conflicting_groups}
        pair_budget = 10000
        for match in result["groups"]:
            snapshot, anchor = match["library"]
            key = (snapshot, anchor)
            token = exact_hits[key]
            sealed = rebuilt[snapshot][key]
            # 先从封存证据判断是否需要复核，不能由空关联反推 review。
            # 组外来源未保存逐文件有效性，封存异大小只能解释待复核，不能断定当时参与了比较。
            hidden_review = match["status"] == "review" and any(
                (snapshot, obj) in possible_conflicts for _, obj in sealed.members)
            # 有效电影与附件共用生成端的冲突集合。无电影声明时才按可能冲突解释待审。
            movie_conflict = any(hidden_movie_conflicts.get(hidden_files.get((snapshot, obj), ""), False)
                                 for _, obj in sealed.members)
            if (token in unresolved or token in disputed or token not in packages
                    or sealed.pending or hidden_review or movie_conflict):
                if match["status"] != "review" or match["exact_packages"] or match["differences"]:
                    raise PermissionError("模拟候选所选组正式库待复核状态不一致")
                continue
            linked = match["exact_packages"] + [d["package"] for d in match["differences"]]
            if (len(linked) != len(packages[token])
                    or sorted(map(_choice_bytes, linked)) != sorted(map(_choice_bytes, packages[token]))
                    or match["status"] != ("exact" if match["exact_packages"] else "attachment_difference")):
                raise PermissionError("模拟候选所选组正式库关联不一致")
            stored = [(role, exact_hits.get((snapshot, obj), 0), obj)
                      for role, obj in match["members"] if obj != anchor]
            differences = {tuple(d["package"]): d for d in match["differences"]}
            for package in packages[token]:
                incoming = attachments.get(package, [])
                # 与 _match_library_groups 一致，每对计一个主体和两侧附件。
                pair_budget -= 1 + len(incoming) + len(stored)
                if pair_budget < 0:
                    raise PermissionError("模拟候选正式库附件配对超限")
                left, right = _unpaired(incoming, stored), _unpaired(stored, incoming)
                expected_diff = ({"package": package, "package_only": left, "library_only": right}
                                 if left or right else None)
                if _choice_bytes(differences.get(package)) != _choice_bytes(expected_diff):
                    raise PermissionError("模拟候选所选组与附件命中不一致")
                if package == tuple(chosen):
                    expected.add("chosen_library_attachment_difference" if expected_diff
                                 else "chosen_library_group_exact")
    names = {"chosen_library_group_exact", "chosen_library_attachment_difference"}
    if [r for r in document["choice_reasons"] if r in names] != sorted(expected):
        raise PermissionError("模拟候选所选组理由与正式库复核不一致")
    if result is not None:
        _check_library_group_summary(result)
        # 仅汇总包组成员。电影版本中的同名大小冲突理由单独核对。
        member_reasons = {
            "index_hit": "library_index_only",
            "manifest_exact": "library_content_match",
            "size_conflict": "library_size_conflict",
        }
        summary = [r for r in result["reasons"] if r in member_reasons.values()]
        if summary != sorted(reason for status, reason in member_reasons.items() if status in member_statuses):
            raise PermissionError("模拟候选正式库成员汇总理由不一致")
        # 任一库精确覆盖即可消除该包组的附件疑问，其他包组仍须分别核对。
        uncovered = set(attachments)
        for match in result["groups"]:
            uncovered.difference_update(map(tuple, match["exact_packages"]))
        if result["reasons"].count("library_attachment_unknown") != int(bool(uncovered)):
            raise PermissionError("模拟候选正式库附件汇总理由不一致")
        version_names = {"library_same_version", "library_other_version",
                         "library_identity_unknown", "library_binding_mismatch"}
        if [r for r in result["reasons"] if r in version_names] != sorted(version_summary):
            raise PermissionError("模拟候选正式库版本汇总与封存证据不一致")
        # 剔除已独立核验的库侧理由，余项必须完整保留封存时的竞争结论。
        library_only = version_names.union(member_reasons.values(), {
            "library_attachment_unknown", "library_coverage_gap", "keep_library_version", "playback_unknown",
        })
        if [r for r in result["reasons"] if r not in library_only
                and not r.startswith("library_group_")] != document["reasons"]:
            raise PermissionError("模拟候选正式库摘要与竞争理由不一致")
    choice_only = names.union(_FILE_MATCH_REASONS.values(), {
        "library_matches_unchecked", "library_coverage_gap", "keep_library_version", "playback_unknown",
        "recommendation_unproven", "different_recommendation",
    })
    if [r for r in document["choice_reasons"] if r not in choice_only] != document["reasons"]:
        raise PermissionError("模拟候选选择摘要与竞争理由不一致")



# 单份有效来源经 _archive_movie 限制字段后，_library_versions 可写入的待审理由。
_LIBRARY_REVIEW_REASONS = frozenset({
    "no_candidate", "source_unmapped", "id_conflict", "type_conflict", "year_conflict",
    "not_movie", "cut_unknown", "cut_conflict", "transfer_unknown", "transfer_ambiguous",
    "cut_evidence_unknown", "transfer_evidence_unknown", "cut_mismatch", "transfer_mismatch",
    "library_size_conflict", "package_identity_unresolved", "library_content_version_conflict",
})


def _check_library_sources(db: sqlite3.Connection, document: dict,
                           roots: dict[int, LibraryCoverage], created: int,
                           deadline: int) -> dict[tuple[int, int], MovieEvidence]:
    valid_movies = {}
    sources = document["library_sources"]
    if not isinstance(sources, list) or (sources and not roots):
        raise PermissionError("模拟候选正式库身份证据范围无效")
    indexed = {}
    for source in sources:
        if not isinstance(source, dict) or set(source) != {
                "root_id", "revision_id", "movie", "observed_at", "expires_at"}:
            raise PermissionError("模拟候选正式库身份证据归档字段无效")
        movie = source["movie"]
        key = (movie["snapshot_id"], movie["object_id"])
        start, end = source["observed_at"], source["expires_at"]
        if (any(type(n) is not int or n <= 0 for n in (*key, source["root_id"], source["revision_id"]))
                or type(start) is not int or type(end) is not int or created < end < deadline):
            raise PermissionError("模拟候选正式库身份证据格式或截止时间无效")
        # 写入端对所有来源执行 _archive_movie，未命中和待审来源也须符合归档格式。
        indexed.setdefault(key, []).append((source, _restore_archive_movie(movie)))
    # 封存按摘要非递减排列，同一对象的多份证据仍须进入待审。
    if len(sources) > 1:
        hashes = list(map(_choice_hash, sources))
        if hashes != sorted(hashes):
            raise PermissionError("模拟候选正式库身份证据顺序无效")
    if not roots:
        return valid_movies
    seen: set[tuple[int, int]] = set()
    for version in document["library_result"]["versions"]:
        key = (version["snapshot_id"], version["object_id"])
        if any(type(n) is not int or not 0 < n < 2**63 for n in key):
            raise PermissionError("模拟候选正式库版本对象无效")
        if key in seen:
            raise PermissionError("模拟候选正式库版本重复")
        seen.add(key)
    for version in document["library_result"]["versions"]:
        key = (version["snapshot_id"], version["object_id"])
        # 来源可以错配而进入待审，版本本身始终来自完整库根的封存文件。
        root_id, revision = version["root_id"], version["revision_id"]
        if any(type(n) is not int or not 0 < n < 2**63 for n in (root_id, revision)):
            raise PermissionError("模拟候选正式库身份证据绑定无效")
        root = roots.get(root_id)
        if root is None or root.gaps or root.snapshot_id != key[0]:
            raise PermissionError("模拟候选正式库身份证据与覆盖范围不一致")
        if not db.execute("""
            SELECT 1 FROM pkg_member m
            JOIN cloud_revisions r ON r.id=m.revision_id AND r.object_id=m.object_id
            WHERE m.snapshot_id=? AND m.object_id=? AND m.revision_id=? AND m.kind='file'
        """, (*key, revision)).fetchone():
            raise PermissionError("模拟候选正式库身份证据与封存文件不一致")
        # 与 _library_versions 的短路顺序一致，来源异常时不会再比较电影身份。
        matches = indexed.get(key, ())
        issue = None
        if not matches:
            issue = "library_identity_missing"
        elif len(matches) > 1:
            issue = "library_identity_multiple"
        else:
            source, evidence = matches[0]
            if source["root_id"] != root.root_id or source["revision_id"] != revision:
                issue = "library_binding_mismatch"
            elif (root.updated_at is None
                  or not root.updated_at <= source["observed_at"] <= created < deadline <= source["expires_at"] < 2**63):
                issue = "library_evidence_invalid_time"
            else:
                valid_movies[key] = evidence
        reasons = version["reasons"]
        if issue:
            if version["relation"] != "review" or reasons != [issue]:
                raise PermissionError("模拟候选正式库身份证据待审理由不一致")
        elif version["relation"] == "review":
            if (not isinstance(reasons, list) or not reasons
                    or any(type(reason) is not str or reason not in _LIBRARY_REVIEW_REASONS
                           for reason in reasons)
                    or reasons != sorted(set(reasons))):
                raise PermissionError("模拟候选正式库身份证据待审理由无效")
        elif version["relation"] not in ("same_version", "other_version") or reasons != []:
            raise PermissionError("模拟候选正式库身份证据确认结果无效")
    return valid_movies


def _score_bound(value: object, *, weight: bool = False) -> Fraction:
    if (not isinstance(value, list) or len(value) != 2
            or any(type(n) is not int for n in value)
            or value[1] <= 0 or value[0] < 0 or (not weight and value[0] > value[1])):
        raise PermissionError("模拟候选推荐评分边界无效")
    bound = Fraction(*value)
    if _ratio(bound) != tuple(value):
        raise PermissionError("模拟候选推荐评分分数未约分")
    return bound


def _restore_quality_facts(value: object) -> QualityFacts:
    """按 _archive_facts 的格式还原，保留未知轨道与实测空集合的区别。"""
    if not isinstance(value, dict) or set(value) != set(asdict(QualityFacts())):
        raise PermissionError("模拟候选推荐质量事实字段无效")
    data = value.copy()
    for field in ("audio", "subtitles"):
        tracks = data[field]
        if tracks is None:
            continue
        if (not isinstance(tracks, list) or not all(map(_label, tracks))
                or tracks != sorted(set(tracks))):
            raise PermissionError("模拟候选推荐轨道事实无效")
        data[field] = frozenset(tracks)
    facts = QualityFacts(**data)
    try:
        _archive_facts(facts)
    except ValueError as exc:
        raise PermissionError("模拟候选推荐质量事实无效") from exc
    return facts


def _restore_choice_quality(fact: object) -> tuple[tuple[QualityFacts, ...], QualityFacts]:
    """评分前阻断的计划也封存完整质量记录。"""
    if not isinstance(fact, list) or len(fact) != 5:
        raise PermissionError("模拟候选推荐质量记录无效")
    utilities, labels = fact[1], fact[2]
    if not isinstance(utilities, dict) or set(utilities).difference(_METRICS):
        raise PermissionError("模拟候选推荐人工效用字段无效")
    for value in utilities.values():
        _score_bound(value)
    if not isinstance(fact[3], list):
        raise PermissionError("模拟候选推荐实测记录无效")
    measured = tuple(map(_restore_quality_facts, fact[3]))
    # 同值实测可以重复，顺序须与 _choice_document 一致。
    hashes = list(map(_choice_hash, fact[3]))
    if hashes != sorted(hashes):
        raise PermissionError("模拟候选推荐实测记录顺序无效")
    if labels is not None:
        if (not isinstance(labels, list) or not all(isinstance(v, str) for v in labels)
                or not _labels(frozenset(labels)) or labels != sorted(set(labels))):
            raise PermissionError("模拟候选推荐保护标签无效")
    return measured, _restore_quality_facts(fact[4])


def _restore_choice_policy(policy: dict) -> tuple[HardPolicy, list[tuple[str, Fraction]]]:
    """评分前阻断时同样核对封存的硬条件、权重和容量配置。"""
    if (not isinstance(policy, dict)
            or set(policy) != {"format", "hard", "weights", "target_bytes", "limits"}
            or policy["format"] != _MOVIE_POLICY_FORMAT):
        raise PermissionError("模拟候选推荐策略版本或字段异常")
    hard = policy["hard"]
    if not isinstance(hard, dict) or set(hard) != set(asdict(HardPolicy())):
        raise PermissionError("模拟候选推荐硬条件策略缺失")
    rules = {}
    for name, value in hard.items():
        if name == "min_height":
            continue
        if (not isinstance(value, list) or not all(isinstance(item, str) for item in value)
                or value != sorted(set(value))):
            raise PermissionError("模拟候选推荐硬条件策略格式无效")
        rules[name] = frozenset(value)
    hard_policy = HardPolicy(min_height=hard["min_height"], **rules)
    try:
        assess_quality(hard_policy)
    except ValueError as exc:
        raise PermissionError("模拟候选推荐硬条件策略无效") from exc
    weights = policy["weights"]
    fields = (*_METRICS, "size")
    if not isinstance(weights, dict) or set(weights) != set(fields):
        raise PermissionError("模拟候选推荐策略权重缺失")
    active = [(field, w) for field in fields if (w := _score_bound(weights[field], weight=True))]
    limits = policy.get("limits")
    if not isinstance(limits, dict) or set(limits) != set(asdict(Limits())):
        raise PermissionError("模拟候选容量限制字段异常")
    try:
        validate_limits(Limits(**limits))
        validate_size_target(dict(active).get("size", Fraction(0)), policy["target_bytes"])
    except (KeyError, ValueError) as exc:
        raise PermissionError("模拟候选容量配置无效") from exc
    return hard_policy, active


def _check_choice_scores(selection: dict, groups: list[dict], quality: list, policy: dict) -> None:
    """按封存硬条件和区间复核提议，容量限制可能另行阻止推荐。"""
    remaining = {(g["snapshot_id"], g["anchor_id"]) for g in groups}
    scores = selection["scores"]
    if not isinstance(scores, list) or len(scores) != len(groups) or not scores:
        raise PermissionError("模拟候选推荐评分组数量不一致")
    # 与 _signature 和 _prepare 一致，保留同角色、同内容的附件重复次数。
    signatures = set()
    attachments = set()
    for group in groups:
        signature = tuple(sorted((role, file["group_id"] or file["object_id"])
                                 for role, file in group["members"]))
        signatures.add(signature)
        attachments.add(tuple(item for item in signature if item[0] != "primary"))
    if ((len(signatures) < len(groups)) != ("duplicate_group" in selection["reasons"])
            or (len(attachments) > 1) != ("attachment_difference" in selection["reasons"])):
        raise PermissionError("模拟候选推荐重复组或附件差异理由与封存成员不一致")
    unscored = "unscored" in selection["reasons"]
    hard_policy, active = _restore_choice_policy(policy)
    expected_checks = {}
    total = sum((w for _, w in active), Fraction())
    if unscored != (not total):
        raise PermissionError("模拟候选推荐评分状态与策略不一致")
    manual_utilities = {}
    protections = {}
    protection_reasons = set()
    for fact in quality:
        measured, filename = _restore_choice_quality(fact)
        key, labels = tuple(fact[0]), fact[2]
        manual_utilities[key] = fact[1]
        assessment = assess_quality(hard_policy, measured=measured, filename=filename)
        expected_checks[key] = [asdict(check) for check in assessment.checks]
        if labels is None:
            protection_reasons.add("protection_unknown")
            protections[key] = ["protection_unknown"]
        else:
            if labels:
                protection_reasons.add("protected")
            protections[key] = labels
    if (protection_reasons != {"protected", "protection_unknown"}.intersection(selection["reasons"])
            or (protection_reasons and selection["proposed"] is not None)):
        raise PermissionError("模拟候选推荐保护理由或提议不一致")
    eligible = {}
    hard_unknown = False
    has_verified = False
    previous_key = None
    for row in scores:
        if not isinstance(row, list) or len(row) != 6:
            raise PermissionError("模拟候选推荐评分记录无效")
        key, assessment, parts, missing, lower, upper = row
        if (not isinstance(key, list) or any(type(n) is not int for n in key)
                or tuple(key) not in remaining):
            raise PermissionError("模拟候选推荐评分组重复或越界")
        # _selection_result 原样保留 _score_rows 的组键顺序，包括并列组。
        if previous_key is not None and key < previous_key:
            raise PermissionError("模拟候选推荐评分组顺序异常")
        previous_key = key
        remaining.remove(tuple(key))
        if (not isinstance(assessment, dict) or set(assessment) != {"checks", "protections"}
                or assessment["protections"] != protections[tuple(key)]):
            raise PermissionError("模拟候选推荐保护证据不一致")
        checks = assessment["checks"]
        if checks != expected_checks[tuple(key)]:
            raise PermissionError("模拟候选推荐硬条件与同组质量事实不一致")
        if not isinstance(parts, list) or len(parts) != len(active):
            raise PermissionError("模拟候选推荐贡献项数量不一致")
        unknown_fields = {c["field"] for c in checks if c["status"] == "unknown"}
        hard_unknown |= bool(unknown_fields)
        meets_requirements = all(c["status"] == "met" for c in checks)
        has_verified |= meets_requirements
        unknown = expected = Fraction()
        for part, (field, weight) in zip(parts, active):
            if (not isinstance(part, list) or len(part) != 4 or part[0] != field
                    or _score_bound(part[1], weight=True) != weight):
                raise PermissionError("模拟候选推荐贡献项与策略不一致")
            utility, share = part[2:]
            if field in unknown_fields and utility is not None:
                raise PermissionError("模拟候选推荐硬条件未知却存在同字段效用")
            if field != "size" and field not in unknown_fields:
                if utility != manual_utilities[tuple(key)].get(field):
                    raise PermissionError("模拟候选推荐贡献项与同组人工效用不一致")
            if utility is None:
                if share is not None:
                    raise PermissionError("模拟候选推荐未知效用存在贡献值")
                unknown += weight
            else:
                contribution = _score_bound(utility) * weight / total
                if _score_bound(share) != contribution:
                    raise PermissionError("模拟候选推荐贡献值不一致")
                expected += contribution
        if _score_bound(missing, weight=True) != unknown:
            raise PermissionError("模拟候选推荐未知权重不一致")
        if unscored:
            if lower is not None or upper is not None:
                raise PermissionError("模拟候选推荐未评分理由不一致")
            continue
        low, high = _score_bound(lower), _score_bound(upper)
        if low != expected or high != expected + unknown / total:
            raise PermissionError("模拟候选推荐评分区间与贡献项不一致")
        if meets_requirements:
            eligible[tuple(key)] = (low, high)

    proposed = selection["proposed"]
    reasons = selection["reasons"]
    if (hard_unknown != ("hard_unknown" in reasons)
            or (not has_verified) != ("no_verified_candidate" in reasons)
            or (hard_unknown and proposed is not None)):
        raise PermissionError("模拟候选推荐硬条件理由或提议不一致")
    # _score_rows 按组键排序。同下界时首组决定哪些比较属于精确并列。
    # 容量在 _choose 之后检查，只能阻止推荐，不能抹去提议。
    conflicts = set()
    winner = None
    blockers = {"protected", "protection_unknown", "hard_unknown", "no_verified_candidate",
                "unscored", "attachment_difference", "duplicate_group"}
    if set(reasons) - blockers - {"tie", "overlap", "capacity_unknown", "capacity_exceeded"}:
        raise PermissionError("模拟候选推荐理由未知")
    if blockers.isdisjoint(reasons):
        best = max(sorted(eligible), key=lambda key: eligible[key][0])
        low, high = eligible[best]
        for key, (other_low, other_high) in eligible.items():
            if key != best and other_high >= low:
                conflicts.add("tie" if low == high == other_low == other_high else "overlap")
        if not conflicts:
            winner = list(best)
    if conflicts != {"tie", "overlap"}.intersection(reasons) or proposed != winner:
        raise PermissionError("模拟候选推荐区间理由或胜出提议不一致")


def _check_choice_capacity(document: dict, policy: dict, space: tuple[int, int],
                           historical_sizes: dict[tuple[int, int], int]) -> None:
    """按提议组而非最终推荐组计量，超限时仍保留拟选量。"""
    selection = document["selection"]
    movies = [_restore_archive_movie(item[2]["source"]) for item in document["sources"]]
    work = compare(tuple(c for movie in movies for c in movie.candidates)).work_key
    versions = {(movie.cut, movie.transfer) for movie in movies}
    if not work or len(versions) != 1 or _choice_bytes(document["space"]) != _choice_bytes(space):
        raise PermissionError("模拟候选推荐容量绑定不一致")
    version = versions.pop()
    # 评分端单独选中每组计量，未获提议的组也须核对。
    utilities = {tuple(score[0]): part[2] for score in selection["scores"]
                 for part in score[2] if part[0] == "size"}
    target = policy.get("target_bytes")
    if utilities and (type(target) is not int or target <= 0):
        raise PermissionError("模拟候选推荐容量目标无效")
    rows = []
    for group in document["groups"]:
        members = tuple((role, FileComparison(**file)) for role, file in group["members"])
        evidence = GroupEvidence(group["snapshot_id"], group["anchor_id"], members, tuple(group["reasons"]))
        selected = selection["proposed"] == [evidence.snapshot_id, evidence.anchor_id]
        sizes = {(f.object_id, f.revision_id): historical_sizes.get(
            (evidence.snapshot_id, f.object_id), f.verified_size) for _, f in members}
        row = CapacityGroup(evidence, *space, work, version, selected, sizes)
        rows.append(row)
        if utilities:
            batch = assess_capacity((replace(row, selected=True),)).batch
            utility = utilities[evidence.snapshot_id, evidence.anchor_id]
            actual = None if utility is None else _score_bound(utility)
            expected_size = (None if batch.unknown_objects else
                             _size_utility(batch.selected_known_bytes, target))
            if actual != expected_size:
                raise PermissionError("模拟候选推荐容量效用与封存成员不一致")
    report = assess_capacity(tuple(rows), Limits(**policy["limits"]))
    expected = {"capacity_" + row.status for row in (*report.versions, *report.works, report.batch)
                if row.status in ("unknown", "exceeded")}
    if (_choice_bytes(selection["capacity"]) != _choice_bytes(asdict(report))
            or expected != {"capacity_unknown", "capacity_exceeded"}.intersection(selection["reasons"])):
        raise PermissionError("模拟候选推荐容量或阻断理由与封存证据不一致")


def _check_choice_alignment(document: dict, policy: dict) -> None:
    """核对封存推荐的内部一致性，不据此认定评分有效。"""
    selection = document["selection"]
    recommended = None
    if selection is not None:
        reasons = selection["reasons"]
        proposed = selection["proposed"]
        recommended = selection["recommended"]
        for key in (proposed, recommended):
            if key is not None and (
                    not isinstance(key, list) or len(key) != 2
                    or any(type(value) is not int for value in key)
                    or not any(key == [g["snapshot_id"], g["anchor_id"]] for g in document["groups"])):
                raise PermissionError("模拟候选推荐组不在封存范围")
        if (not isinstance(reasons, list) or reasons != document["reasons"]
                or recommended != (None if reasons else proposed)
                or (not reasons and proposed is None)):
            raise PermissionError("模拟候选推荐与封存提议不一致")
        # _select_movies 将理由集合排序后封存，后续集合比较无法识别同步重复或乱序。
        if not all(isinstance(r, str) for r in reasons) or reasons != sorted(set(reasons)):
            raise PermissionError("模拟候选推荐理由顺序或重复异常")
        _check_choice_scores(selection, document["groups"], document["quality"], policy)
    else:
        if not document["reasons"]:
            raise PermissionError("模拟候选缺少未推荐依据")
        _restore_choice_policy(policy)
        for fact in document["quality"]:
            _restore_choice_quality(fact)

    alignment, expected = "matches", []
    if recommended is None:
        alignment, expected = "undetermined", ["recommendation_unproven"]
    elif recommended != document["chosen"]:
        alignment, expected = "differs", ["different_recommendation"]
    actual = [r for r in document["choice_reasons"]
              if r in ("recommendation_unproven", "different_recommendation")]
    if document["alignment"] != alignment or actual != expected:
        raise PermissionError("模拟候选推荐与所选组或理由不一致")


def _check_content_gap_seals(db: sqlite3.Connection, coverage: tuple[LibraryCoverage, ...]) -> dict[tuple[int, str], int]:
    """独立来源核验不能只凭重算后的输入摘要接受内容缺口。"""
    if any("content_incomplete" in item.gaps for item in coverage):
        return _require_library_seals(db, coverage)
    return {}


def _require_library_seals(db: sqlite3.Connection, coverage: tuple[LibraryCoverage, ...]) -> dict[tuple[int, str], int]:
    counts = {}
    try:
        if _library_seals_valid(db, coverage, counts=counts):
            return counts
    except CoverageError as exc:
        raise PermissionError("模拟计划正式库封存无效（成员总数超限）") from exc
    raise PermissionError("模拟计划正式库封存无效")


def _check_choice_sources(db: sqlite3.Connection, pid: int, *,
                          full_digest: str | None = None,
                          seal_counts: dict[tuple[int, str], int] | None = None) -> dict[tuple[int, int, int], int]:
    """按存档核对同根下的各个快照，不据此认定推荐有效。"""
    # None 表示尚未核验封存。空字典表示已核验但没有可复用的成员计数。
    archive = db.execute("""
        SELECT a.snapshot_id, CASE WHEN length(a.payload) BETWEEN 1 AND ? THEN a.payload END,
               a.object_id,a.report_digest,a.evidence_version,a.evidence_digest,a.expires_at,
               p.created_at,m.observed_at,m.expires_at,m.candidates,m.cut,m.transfer,p.input_hash
        FROM pkg_choice_archive a
        LEFT JOIN pkg_plan p ON p.id=a.plan_id AND p.report_digest=a.report_digest
            AND p.expires_at<=a.expires_at
        LEFT JOIN pkg_movie_evidence m ON m.plan_id=p.id AND m.snapshot_id=a.snapshot_id
            AND m.object_id=a.object_id AND a.expires_at<=m.expires_at
        WHERE a.plan_id=?
    """, (ARCHIVE_LIMIT, pid)).fetchone()
    dependencies = _saved_dependencies(db, pid)
    if archive is None and not dependencies:
        # 旧输入包含未落库的片名，无法排除推荐证据全部丢失。历史报告仍可独立核验。
        plan = db.execute("SELECT input_hash,report_digest,created_at,expires_at FROM pkg_plan WHERE id=?", (pid,)).fetchone()
        movies = list(map(tuple, db.execute("""
            SELECT snapshot_id,object_id,candidates,cut,transfer,observed_at,expires_at
            FROM pkg_movie_evidence WHERE plan_id=?
        """, (pid,))))
        frozen = _saved_library_rows(db, pid)
        coverage_rows = tuple(map(_bound_coverage, frozen))
        records = [row[:2] + row[4:10] for row in frozen]
        if not plan or plan[0] != _ordinary_input_hash(plan[1], movies, records, _saved_roots(db, pid)):
            raise PermissionError("模拟计划来源类型无法核验")
        if not _valid_movie_window(db, pid, plan["created_at"], plan["expires_at"]):
            raise PermissionError("模拟计划有效期超限")
        if seal_counts is None:
            _check_content_gap_seals(db, coverage_rows)
        _check_saved_boundary(db, pid)
        return {}
    if archive is None or not dependencies or type(archive[1]) is not bytes:
        raise PermissionError("模拟候选依赖缺失")
    selected = tuple(row[0] for row in db.execute(
        "SELECT snapshot_id FROM pkg_plan_source WHERE plan_id=?", (pid,)))
    try:
        (sid, payload, oid, report, version, digest, deadline, created, observed, expires,
         candidates, cut, transfer, input_hash) = archive
        # 仅完整重建推荐并逐字核对存档的调用方能复算 v1。只读摘要没有原片名。
        if (input_hash not in _archive_hashes(payload, _saved_roots(db, pid))
                and (full_digest is None or input_hash != _legacy_choice_hash(full_digest, digest))):
            raise PermissionError("模拟候选存档与计划输入不一致")
        document = json.loads(payload.decode("ascii"))
        # 首次读取之前的覆盖变化无法靠同一请求内的快照比较发现。
        frozen = _saved_library_rows(db, pid)
        if not isinstance(document["coverage"], list):
            raise PermissionError("模拟候选正式库覆盖格式无效")
        covered_roots = {}
        for saved, row in zip(sorted(document["coverage"], key=lambda item: item["root_id"]),
                              frozen, strict=True):
            coverage = LibraryCoverage(*row[:7], _saved_gaps(row[7]), *row[8:10])
            if _choice_bytes(saved) != _choice_bytes(asdict(coverage)):
                raise PermissionError("模拟候选正式库覆盖与存档不一致")
            # 核验开始不晚于保存。即使没有命中，覆盖时效也约束候选截止时间。
            _check_coverage_time(coverage, created, deadline)
            covered_roots[coverage.root_id] = _bound_coverage(row)
        if seal_counts is None:
            seal_counts = _check_content_gap_seals(db, tuple(covered_roots.values()))
        sources = tuple(item[0]["snapshot_id"] for item in document["sources"])
        if (document["format"] != ARCHIVE_VERSION or selected != (archive[0],)
                or observed is None or document["chosen"] != [sid, oid]
                or any(type(value) is not int for value in document["chosen"])
                or document["report"] != report or version != CHOICE_VERSION
                or document["evidence_version"] != version or document["evidence_digest"] != digest
                or type(document["expires_at"]) is not int or document["expires_at"] != deadline
                or any(type(sid) is not int for sid in sources)
                or sources != tuple(sorted(selected + dependencies))):
            raise PermissionError("模拟候选依赖不一致")
        bindings = db.execute("""
            SELECT g.root_id,g.auth_version,s.id,s.digest,s.sealed_at
            FROM (
                SELECT snapshot_id FROM pkg_plan_source WHERE plan_id=?
                UNION ALL
                SELECT snapshot_id FROM pkg_choice_dependency WHERE plan_id=?
            ) x JOIN pkg_snapshot s ON s.id=x.snapshot_id
                JOIN pkg_scope g ON g.id=s.grant_id
            WHERE s.sealed_at IS NOT NULL AND s.digest IS NOT NULL ORDER BY s.id
        """, (pid, pid))
        remaining = 10000
        expected_members = []
        sealed_files = {}
        sealed_content = {}
        sealed_issues = {}
        static_issues = {"digest_unknown", "source_untrusted", "size_unknown"}
        file_issues = static_issues | {"stale_member", "digest_conflict"}
        bucket_results = {}
        excluded = set()
        exact_leaders = {}
        late_members: set[tuple[int, int]] = set()
        group_reason_mismatch = False
        ranking_movies: list[MovieEvidence] = []
        ranking_reasons: set[str] = set()
        pending_packages: set[GroupKey] = set()
        comparisons = []
        frozen_files = {}
        for row in db.execute(_FROZEN_FILES + " AND f.snapshot_id=?", (pid, sid)):
            if not _valid_frozen_file(row):
                raise PermissionError("模拟候选冻结证据与单文件状态不一致")
            frozen_files[row["object_id"]] = row
        # _rank_movies 每个快照生成一组，_choice_document 按组键保存质量证据。
        for item, binding, group, quality in zip(
                document["sources"], bindings, document["groups"], document["quality"], strict=True):
            root, auth, snapshot, manifest, sealed = binding
            ref, saved_digest, evidence = item
            if not isinstance(group, dict) or set(group) != {"snapshot_id", "anchor_id", "members", "reasons"}:
                raise PermissionError("模拟候选分组归档字段无效")
            if not isinstance(evidence, dict) or set(evidence) != {"source", "observed_at", "expires_at"}:
                raise PermissionError("模拟候选包身份证据归档字段无效")
            movie = evidence["source"]
            object_id = bounded_int(movie["object_id"])
            key = (snapshot, object_id)
            if (bounded_int(movie["snapshot_id"]) != snapshot or object_id is None
                    or (bounded_int(group["snapshot_id"]), bounded_int(group["anchor_id"])) != key
                    or tuple(map(bounded_int, quality[0])) != key):
                raise PermissionError("模拟候选电影与分组证据不一致")
            # 评分前已阻断的候选不会进入容量复算，也须符合完整的 V30 文件格式。
            for _, file in group["members"]:
                if not isinstance(file, dict) or set(file) != {
                        "object_id", "revision_id", "status", "group_id", "snapshot_ids", "verified_size"}:
                    raise PermissionError("模拟候选分组成员归档字段无效")
            primary = [file for role, file in group["members"] if role == "primary"]
            if (len(primary) != 1 or bounded_int(primary[0]["object_id"]) != object_id
                    or not db.execute("""
                        SELECT 1 FROM pkg_member WHERE snapshot_id=? AND object_id=?
                            AND kind='file' AND revision_id=?
                    """, (*key, bounded_int(primary[0]["revision_id"]))).fetchone()):
                raise PermissionError("模拟候选电影与封存主文件不一致")
            if snapshot == sid and (
                    object_id != oid or movie["cut"] != cut or movie["transfer"] != transfer
                    or json.dumps(movie["candidates"], separators=(",", ":")) != candidates):
                raise PermissionError("所选电影与冻结证据不一致")
            start = bounded_int(evidence["observed_at"])
            end = bounded_int(evidence["expires_at"])
            if (bounded_int(sealed) is None or start is None or end is None
                    or not sealed <= start <= created < deadline <= end
                    or (snapshot == sid and (start, end) != (observed, expires))):
                raise PermissionError("模拟候选来源时间与冻结证据不一致")
            if (ref != asdict(PackageRef(root, auth, snapshot))
                    or any(type(value) is not int for value in ref.values())
                    or saved_digest != manifest):
                raise PermissionError("模拟候选来源与封存清单不一致")
            # 已释放计划也只使用封存时的位置，不依赖当前路径或重新扫描。
            job = db.execute("""
                SELECT g.scope_id,s.target_id,p.object_id AS target_object_id,
                       p.parent_provider_id AS target_parent,p.name AS target_name
                FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
                JOIN cloud_paths p ON p.id=s.position_id
                JOIN cloud_objects o ON o.id=p.object_id AND o.scope_id=g.scope_id
                    AND o.provider_id=s.target_id AND o.kind='dir'
                WHERE s.id=? AND s.digest_version=1
            """, (snapshot,)).fetchone()
            if not job:
                raise PermissionError("模拟候选封存位置无法核验")
            count, valid = verify_manifest(db, snapshot, manifest, remaining)
            if not valid:
                raise PermissionError("模拟候选封存摘要不一致")
            remaining -= count
            tree = group_tree(*_tree_members(db, job, snapshot, count))
            target, identities, group_reasons = _group_members(tree, object_id)
            source = _restore_archive_movie(movie)
            ranking_movies.append(source)
            ranking_reasons.update(check_movie_hint(target, source).reasons)
            # 仅包内回放时，未参与选择的候选可在推荐后独立失效。
            # 仍逐件核验状态并排除其比较证据，不反推当时已有阻断理由。
            selection = document["selection"]
            late_issue = (not covered_roots and snapshot != sid and isinstance(selection, dict)
                          and list(key) != selection.get("proposed")
                          and list(key) != selection.get("recommended"))
            for _, member in group["members"]:
                status = member["status"]
                if status in ("exact", "no_package_match"):
                    continue
                if late_issue and status in ("stale_member", "digest_conflict") and status not in group["reasons"]:
                    late_members.add((snapshot, member["object_id"]))
                    continue
                group_reasons.add(status)
            if group["reasons"] != sorted(group_reasons):
                group_reason_mismatch = True
            if group_reasons:
                ranking_reasons.add("group_review")
                pending_packages.add(key)
            if target.review or target.assignment.status != "primary":
                raise PermissionError("模拟候选不是封存主视频")
            revisions = {}
            for row in db.execute("""
                SELECT m.object_id,m.revision_id,r.size,r.sha1,r.sha1_source,r.modified,r.fingerprint
                FROM pkg_member m
                JOIN cloud_revisions r ON r.id=m.revision_id AND r.object_id=m.object_id
                WHERE m.snapshot_id=? AND m.kind='file'
            """, (snapshot,)):
                obj, revision, size = row["object_id"], row["revision_id"], row["size"]
                # 组外文件也参与包内比较，同一修订跨快照只计一次。
                # 同一修订的来源可刷新。只有所选快照保留了当时的来源。
                evidence_row = frozen_files.get(obj, row) if snapshot == sid else row
                issue = _revision_issue(evidence_row)
                if issue:
                    sealed_issues[snapshot, obj] = issue
                else:
                    identity = (row["sha1"].lower(), size)
                    sealed_content[snapshot, obj] = identity
                revisions[obj] = revision
                sealed_files[snapshot, obj] = (revision, size)
            for (role, obj), (saved_role, file) in zip(identities, group["members"], strict=True):
                revision = revisions[obj]
                if (saved_role != role or bounded_int(file["object_id"]) != obj
                        or bounded_int(file["revision_id"]) != revision):
                    raise PermissionError("模拟候选分组与封存成员不一致")
                comparisons.append((snapshot, obj, file))
                if covered_roots:
                    expected_members.append(([list(key), role, obj, revision], file["status"]))
        _check_comparison_refs(comparisons, sealed_files)
        for snapshot, obj, file in comparisons:
            size = sealed_files[snapshot, obj][1] if file["status"] in ("exact", "no_package_match") else None
            if type(file["verified_size"]) is not type(size) or file["verified_size"] != size:
                raise PermissionError("模拟候选文件大小与比较状态不一致")
            status = file["status"]
            if status not in file_issues | {"exact", "no_package_match", "size_conflict"}:
                raise PermissionError("模拟候选包内比较状态未知")
            # 路径失效和独立摘要核验冲突可先于修订本身的异常返回。
            if status in static_issues and sealed_issues.get((snapshot, obj)) != status:
                raise PermissionError("模拟候选包内比较状态与封存修订不一致")
            # 所选快照独立生成草案，比较范围不同只会影响分桶结果。
            if snapshot == sid:
                frozen = frozen_files[obj]["status"] if obj in frozen_files else None
                if frozen is None or (frozen != status and (frozen in file_issues or status in file_issues)):
                    raise PermissionError("模拟候选单文件核验与冻结证据不一致")
            identity = sealed_content.get((snapshot, obj))
            if status in ("exact", "no_package_match", "size_conflict"):
                if identity is None:
                    raise PermissionError("模拟候选比较缺少可信修订")
                digest, length = identity
                # 同一摘要统一判定。单例允许同一修订出现于多个快照。
                result = (status, None if status == "size_conflict" else length,
                          (obj, sealed_files[snapshot, obj][0]) if status == "no_package_match" else None)
                if bucket_results.setdefault(digest, result) != result:
                    raise PermissionError("模拟候选同摘要比较结果不一致")
            else:
                excluded.add((snapshot, obj))
            group_id = file["group_id"]
            if file["status"] == "exact":
                if type(group_id) is not int or not 0 < group_id <= obj:
                    raise PermissionError("模拟候选精确分组标识无效")
                if exact_leaders.setdefault(identity, group_id) != group_id:
                    raise PermissionError("模拟候选精确分组与封存内容不一致")
            elif group_id is not None:
                raise PermissionError("模拟候选非精确匹配包含分组标识")
        # 未展示的修订可能独立失效，不能要求取全部封存对象的最小值。
        peers = {}
        sizes = {}
        for key, identity in sealed_content.items():
            if key in excluded:
                continue
            peers.setdefault(identity, set()).add((key[1], sealed_files[key][0]))
            sizes.setdefault(identity[0], set()).add(identity[1])
        for digest, (status, _, _) in bucket_results.items():
            if status == "size_conflict" and len(sizes[digest]) < 2:
                raise PermissionError("模拟候选大小冲突缺少不同大小的封存对象")
        for identity, leader in exact_leaders.items():
            if len(peers[identity]) < 2 or not any(obj == leader for obj, _ in peers[identity]):
                raise PermissionError("模拟候选精确分组缺少同内容的封存对象")
        # 有内容缺口时命中只有索引证据，不能依赖命中的 snapshot_id。
        hit_objects: set[int] = set()
        hits = {}
        result = document["library_result"]
        if (result is not None) != bool(covered_roots):
            raise PermissionError("模拟候选复核与正式库覆盖不一致")
        # 两份理由可能同时漏报，独立按封存覆盖复算。
        coverage_names = {"keep_library_version", "playback_unknown", "library_coverage_gap",
                          "library_matches_unchecked"}
        expected_coverage = {"library_matches_unchecked"}
        summaries = [document["choice_reasons"]]
        if result is not None:
            expected_coverage = {"keep_library_version", "playback_unknown"}
            if any(root.gaps for root in covered_roots.values()):
                expected_coverage.add("library_coverage_gap")
            summaries.append(result["reasons"])
        for summary in summaries:
            if (not isinstance(summary, list)
                    or [r for r in summary if r in coverage_names] != sorted(expected_coverage)):
                raise PermissionError("模拟候选正式库覆盖理由与封存记录不一致")
        policy = db.execute("""
            SELECT c.config,p.scope_id,p.account_generation,c.digest
            FROM pkg_plan p JOIN pkg_policy c ON c.id=p.policy_id
                AND c.scope_id=p.scope_id AND c.account_generation=p.account_generation
            WHERE p.id=?
        """, (pid,)).fetchone()
        if not policy:
            raise PermissionError("模拟候选推荐策略缺失")
        config = json.loads(policy[0])
        # 历史写入也使用同一规范编码。逐字比较可发现解码时被覆盖的重复键。
        if _encode_movie_policy(config) != policy[0]:
            raise PermissionError("模拟候选推荐策略编码不一致")
        if hashlib.sha256(policy[0].encode("ascii")).hexdigest() != policy[3]:
            raise PermissionError("模拟候选推荐策略摘要不一致")
        if group_reason_mismatch:
            raise PermissionError("模拟候选推荐分组理由与封存成员不一致")
        ranking_reasons.update(compare(tuple(c for m in ranking_movies for c in m.candidates)).reasons)
        if len({m.cut for m in ranking_movies}) > 1:
            ranking_reasons.add("different_cut")
        if len({m.transfer for m in ranking_movies}) > 1:
            ranking_reasons.add("different_transfer")
        # 更正争议可在封存后变化，不能用当前状态反推当时是否阻断。
        if document["selection"] is None and "package_identity_unresolved" in document["reasons"]:
            ranking_reasons.add("package_identity_unresolved")
        if ranking_reasons and (document["selection"] is not None
                                or document["reasons"] != sorted(ranking_reasons)):
            raise PermissionError("模拟候选推荐前置理由与封存证据不一致")
        if not ranking_reasons and document["selection"] is None:
            raise PermissionError("模拟候选推荐缺少评分前阻断依据")
        _check_choice_alignment(document, config)
        if document["selection"] is not None:
            # 仅用已核对的封存修订复算历史逻辑容量，不恢复当前 verified_size。
            if not late_members.issubset(sealed_content):
                raise PermissionError("模拟候选历史容量缺少可信修订")
            _check_choice_capacity(document, config, (policy[1], policy[2]),
                                   {k: sealed_content[k][1] for k in late_members})
        valid_movies = _check_library_sources(db, document, covered_roots, created, deadline)
        members = [] if result is None else result["members"]
        lists = document["hit_lists"]
        if not isinstance(members, list) or not isinstance(lists, dict):
            raise PermissionError("模拟候选命中列表格式错误")
        revisions_seen: dict[tuple[int, int], tuple[str, int]] = {}

        def revision_row(obj: int, revision: int) -> sqlite3.Row:
            row = db.execute("""
                SELECT sha1,sha1_source,size,modified,fingerprint FROM cloud_revisions
                WHERE object_id=? AND id=?
            """, (obj, revision)).fetchone()
            if row is None:
                raise PermissionError("模拟候选缺少对应修订")
            return row

        def content(obj: int, revision: int) -> tuple[str, int]:
            key = (obj, revision)
            if key not in revisions_seen:
                row = revision_row(obj, revision)
                if _revision_issue(row):
                    raise PermissionError("模拟候选命中缺少可信内容证据")
                revisions_seen[key] = (row["sha1"].lower(), row["size"])
            return revisions_seen[key]

        sources: dict[str, tuple[str, int]] = {}
        results_by_sha1: dict[str, tuple[str, str]] = {}
        references = set()
        for member, (expected, package_status) in zip(members, expected_members, strict=True):
            if (not isinstance(member, list) or len(member) != 6
                    or _choice_bytes(member[:4]) != _choice_bytes(expected)):
                raise PermissionError("模拟候选命中引用格式错误")
            # 包内比较和正式库复核共用同一批来源行。大小冲突由各自的比较范围决定。
            issue = package_status if package_status in file_issues else None
            if (member[4] if member[4] in file_issues else None) != issue:
                raise PermissionError("模拟候选单文件核验结果不一致")
            reference = member[5]
            references.add(reference)
            # _library_files 只对通过单文件核验的来源按摘要统一判定。
            # 修订失效或核验冲突的成员可以独立返回空列表。
            has_hits = bool(lists.get(reference))
            source_key = (expected[0][0], expected[2])
            if member[4] in static_issues:
                if has_hits or sealed_issues.get(source_key) != member[4]:
                    raise PermissionError("模拟候选复核状态与修订证据不一致")
            elif has_hits or member[4] in ("needs_review", "size_conflict"):
                source = sealed_content.get(source_key)
                if source is None:
                    raise PermissionError("模拟候选来源缺少可信内容证据")
                outcome = (member[4], reference)
                if results_by_sha1.setdefault(source[0], outcome) != outcome:
                    raise PermissionError("模拟候选同一摘要的复核结果不一致")
                if has_hits and sources.setdefault(reference, source) != source:
                    raise PermissionError("模拟候选共享命中列表的来源内容不一致")
        if references != lists.keys():
            raise PermissionError("模拟候选命中列表与成员引用不一致")
        member_snapshots: dict[int, LibraryCoverage] = {}
        match_status = {}
        for digest, group in lists.items():
            if not isinstance(group, list):
                raise PermissionError("模拟候选命中列表格式错误")
            exact = False
            previous_oid = 0
            for hit in group:
                root = hit["root_id"]
                if type(root) is not int or root not in covered_roots:
                    raise PermissionError("模拟候选命中根与正式库覆盖不一致")
                snapshot = hit["snapshot_id"]
                if snapshot is not None:
                    if (type(snapshot) is not int or covered_roots[root].gaps
                            or snapshot != covered_roots[root].snapshot_id):
                        raise PermissionError("模拟候选命中快照与正式库覆盖不一致")
                    exact = True
                oid = bounded_int(hit["object_id"])
                revision = bounded_int(hit["revision_id"])
                seen = bounded_int(hit["last_seen"])
                if not oid or not revision or seen is None:
                    raise PermissionError("模拟候选命中标识或时间无效")
                # 索引只采纳核验开始前或同毫秒的观测，保存计划时已排除时钟回退。
                if seen > created:
                    raise PermissionError("模拟候选命中晚于计划创建时间")
                if oid <= previous_oid:
                    raise PermissionError("模拟候选命中对象重复或顺序错误")
                previous_oid = oid
                if content(oid, revision) != sources[digest]:
                    raise PermissionError("模拟候选命中与来源文件内容不一致")
                # 覆盖缺口只取消精确命中资格，已核验清单仍约束对象修订。
                coverage = covered_roots[root]
                if coverage.snapshot_id is not None:
                    member_row = db.execute("""
                        SELECT s.started_at,m.kind,m.revision_id FROM pkg_snapshot s
                        LEFT JOIN pkg_member m ON m.snapshot_id=s.id AND m.object_id=?
                        WHERE s.id=? AND s.scan_id=? AND s.sealed_at=? AND s.digest=?
                    """, (oid, coverage.snapshot_id, coverage.scan_id, coverage.updated_at,
                          coverage.digest)).fetchone()
                    if member_row is None:
                        raise PermissionError("模拟候选命中缺少封存快照")
                    start, kind, member_revision = member_row
                    included = kind is not None
                    if ((included and (kind, member_revision) != ("file", revision))
                            or (included and not coverage.gaps) != (snapshot is not None)):
                        raise PermissionError("模拟候选命中与封存文件不一致")
                    if included:
                        member_snapshots[coverage.snapshot_id] = coverage
                    # 与 _membership_changed 一致，同毫秒观测必须在清单内。
                    if bounded_int(start) is None or (seen >= start) != included:
                        raise PermissionError("模拟候选命中与扫描开始时间不一致")
                    if included and (coverage.updated_at is None or seen > coverage.updated_at):
                        raise PermissionError("模拟候选命中晚于正式库封存时间")
                # 同摘要已共用一份列表，索引对象在本次比较中只能有一个当前修订和归属根。
                if oid in hit_objects:
                    raise PermissionError("模拟候选不同命中列表重复引用同一对象")
                hit_objects.add(oid)
                hits[root, oid, revision] = seen
            if _choice_hash(group) != digest:
                raise PermissionError("模拟候选命中列表摘要不一致")
            if group:
                match_status[digest] = "manifest_exact" if exact else "index_hit"
        empty_statuses = file_issues | {"size_conflict", "needs_review"}
        expected_reasons = set()
        for group, role, _, _, status, digest in members:
            expected_status = match_status.get(digest)
            if (status not in empty_statuses if expected_status is None else status != expected_status):
                raise PermissionError("模拟候选复核状态与命中列表不一致")
            if group == document["chosen"]:
                reason = _file_match_reason(role, status)
                if reason:
                    expected_reasons.add(reason)
        reasons = document["choice_reasons"]
        if (not isinstance(reasons, list)
                or [r for r in reasons if r in _FILE_MATCH_REASONS.values()] != sorted(expected_reasons)):
            raise PermissionError("模拟候选所选文件命中理由与复核结果不一致")
        conflicts = {digest for digest, (status, _) in results_by_sha1.items() if status == "size_conflict"}
        hidden_sizes = {digest: lengths for digest, lengths in sizes.items() if digest not in results_by_sha1}
        _check_selected_group_matches(db, document, valid_movies, comparisons, covered_roots, member_snapshots,
                                      pending_packages, conflicts, hidden_sizes, seal_counts)
        _check_saved_boundary(db, pid)
        return hits
    except (ValueError, KeyError, TypeError, IndexError, RecursionError, AttributeError):
        raise PermissionError("模拟候选存档无法核验") from None


def _review_remaining_hits(db: sqlite3.Connection, roots: dict[int, RootProof],
                           hits: dict[tuple[int, int, int], int], *,
                           observe_ms: Callable[[int], None] | None = None) -> tuple[bool, int | None]:
    """只复核授权范围内存档指向的索引记录，不能据此推断库内没有其他命中。"""
    if not hits:
        return False, None
    now = now_ms()
    # 独立核验没有页面观察器，返回时也须检查是否回拨到命中复核之前。
    latest = now
    if observe_ms is not None:
        observe_ms(now)
    parents = {}
    for (root, obj, revision), seen in hits.items():
        proof = roots.get(root)
        if proof is None:
            raise PermissionError("模拟候选命中根未授权")
        row = db.execute(f"""
            SELECT o.last_seen,o.provider_id,v.size,v.modified,v.sha1,v.sha1_source,v.fingerprint,
                   d.outcome,p.path,p.parent_provider_id,p.name,p.since,1 AS is_current,
                   {_MEMBERSHIP_CONFLICT} AS membership_conflict
            FROM cloud_objects o
            JOIN cloud_revisions v ON v.object_id=o.id AND v.id=?
            JOIN cloud_paths p ON p.object_id=o.id AND p.revision_id=v.id AND p.until IS NULL
            JOIN cloud_memberships b ON b.object_id=o.id AND b.root_id=? AND b.last_seen=o.last_seen
            LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
            WHERE o.id=? AND o.scope_id=? AND o.kind='file' AND o.last_seen=?
        """, (revision, root, obj, proof.scope_id, seen)).fetchone()
        try:
            if not row or _issue(row) or not _inside_library(db, proof, row, parents, 10000, now):
                return True, None
        except CoverageError:
            return True, None
        latest = max(latest, seen)
    for directory in parents.values():
        if directory is not None:
            latest = max(latest, directory["last_seen"])
    return False, latest


def _library_members_changed(db: sqlite3.Connection, scan: sqlite3.Row, incomplete: bool,
                             hits: dict[tuple[int, int, int], int]) -> bool:
    """复用封存时的成员核验。历史覆盖只记录整根是否存在内容缺口。"""
    sid = scan["snapshot_id"]
    count = db.execute("SELECT COUNT(*) FROM pkg_member WHERE snapshot_id=?", (sid,)).fetchone()[0]
    try:
        issues = set()
        for row in _file_rows(db, scan, sid, count):
            issue = _issue(row)
            # 移除本轮已核对的命中。扫描前的清单外索引记录仍需单独复核。
            key = (scan["root_id"], row["object_id"], row["revision_id"])
            seen = hits.pop(key, None)
            if seen is not None and (issue or seen != row["membership_seen"]):
                return True
            issues.add(issue)
    except CoverageError:
        return True
    return ("stale_member" in issues or bool(issues - {None}) != incomplete
            or _membership_changed(db, scan, scan["updated_at"]))


def check_summary_roots(db: sqlite3.Connection, pid: int, proofs: tuple[RootProof, ...], *,
                        enabled: bool = False, admin: bool = False) -> bool:
    """返回前在新事务核对冻结来源、正式库及未选候选根。返回是否发现正式库扫描或成员变化。"""
    libraries = authorize_summary_roots(db, pid, proofs, enabled=enabled, admin=admin)
    # 独立调用没有页面历史摘要的封存检查，不能将丢失明细当成合法空库。
    try:
        coverage = tuple(map(_bound_coverage, _saved_library_rows(db, pid)))
        seal_counts = _require_library_seals(db, coverage)
    except (ValueError, TypeError):
        raise PermissionError("模拟计划正式库封存无效") from None
    changed, latest_evidence = _review_summary_libraries(db, pid, libraries, seal_counts=seal_counts)
    return changed or (latest_evidence is not None and latest_evidence > now_ms())


def authorize_summary_roots(db: sqlite3.Connection, pid: int, proofs: tuple[RootProof, ...], *,
                             enabled: bool, admin: bool) -> list[tuple[int, RootProof, sqlite3.Row]]:
    plan = db.execute("SELECT root_count,scope_id,account_generation FROM pkg_plan WHERE id=?",
                      (pid,)).fetchone()
    rows = db.execute("""
        SELECT g.root_id,g.auth_version,'package' FROM pkg_plan_source x
        LEFT JOIN pkg_snapshot s ON s.id=x.snapshot_id LEFT JOIN pkg_scope g ON g.id=s.grant_id
        WHERE x.plan_id=?
        UNION
        SELECT root_id,auth_version,'library' FROM pkg_coverage WHERE plan_id=?
    """, (pid, pid)).fetchall()
    if not plan or not any(role == "package" for _, _, role in rows) or len(rows) != plan["root_count"]:
        raise PermissionError("模拟范围无法核验")
    versions = {(root, version) for root, version, _ in rows}
    candidates = db.execute("""
        SELECT DISTINCT g.root_id,g.auth_version,'package' FROM pkg_choice_dependency d
        LEFT JOIN pkg_snapshot s ON s.id=d.snapshot_id LEFT JOIN pkg_scope g ON g.id=s.grant_id
        WHERE d.plan_id=?
    """, (pid,)).fetchall()
    libraries = []
    # 推荐来源可与计划来源重合。仅在本次授权内复用，版本或角色不同仍须独立检查。
    checked = set()
    for root, version, role in rows + candidates:
        key = (root, version, role)
        if type(root) is int and type(version) is int and key in checked:
            continue
        proof, grant = require_scope(db, root, proofs, role=role, auth_version=version,
                                     enabled=enabled, admin=admin)
        if (grant["scope_id"], grant["account_generation"]) != (plan["scope_id"], plan["account_generation"]):
            raise PermissionError("模拟范围无法核验")
        checked.add(key)
        if role == "library":
            libraries.append((root, proof, grant))
    if _saved_roots(db, pid) != _root_rows(versions, proofs):
        raise PermissionError("模拟根证据不完整")
    return libraries


def _review_summary_libraries(db: sqlite3.Connection, pid: int,
                              libraries: list[tuple[int, RootProof, sqlite3.Row]], *,
                              seal_counts: dict[tuple[int, str], int] | None = None,
                              scans: list[tuple[int, sqlite3.Row | None]] | None = None,
                              observe_ms: Callable[[int], None] | None = None) -> tuple[bool, int | None]:
    """仅在同一事务内完成根授权及封存核验后调用。保留最近观测时间以检查回拨。"""
    latest_evidence = None
    hits = _check_choice_sources(db, pid, seal_counts=seal_counts if db.in_transaction else None)
    changed = False
    authorized = {}
    for root, proof, grant in libraries:
        # 检查已授权整根扫描的编号、修订与覆盖状态。相同不能证明当前文件仍匹配。
        scan = _latest_library_scan(db, proof, grant)
        if scans is not None:
            scans.append((root, scan))
        saved = db.execute("""
            SELECT scan_id,updated_at,level,gaps,snapshot_id,digest FROM pkg_coverage WHERE plan_id=? AND root_id=?
        """, (pid, root)).fetchone()
        gap = _library_scan_gap(scan) if scan else "no_root_scan"
        if gap == "invalidated":
            raise PermissionError("正式库身份无法核验")
        if scan and (latest_evidence is None or scan["updated_at"] > latest_evidence):
            latest_evidence = scan["updated_at"]
        gaps = _saved_gaps(saved["gaps"])
        authorized[root] = proof
        if (((scan["id"], scan["updated_at"]) if scan else (None, None)) != saved[:2]
                or (saved["snapshot_id"] is not None and
                    (not scan or (scan["snapshot_id"], scan["digest"]) != saved[4:]
                     or _library_members_changed(db, scan, "content_incomplete" in gaps, hits)))
                or (gap and gap not in gaps)
                or (not gap and scan["coverage_level"] != saved["level"])):
            changed = True
    if not changed:
        changed, observed = _review_remaining_hits(db, authorized, hits, observe_ms=observe_ms)
        if observed is not None and (latest_evidence is None or observed > latest_evidence):
            latest_evidence = observed
    return changed, latest_evidence


def build_readonly_index_plan(
    package_items: list[dict],
    library_items: list[dict],
    *,
    identities: dict[str, dict] | None = None,
    allowed_prefixes: tuple[str, ...] = ("/PT115测试/媒体库/", "/影视资源/"),
    target_roots: dict[str, str] | None = None,
    realtime_source_verified: bool = False,
    target_authorized: bool = False,
) -> dict:
    """基于只读索引产出逐项可审计整理计划，严格禁止执行与写入。"""
    return convert_readonly_index(
        package_items,
        library_items,
        identities=identities,
        allowed_prefixes=allowed_prefixes,
        target_roots=target_roots,
        realtime_source_verified=realtime_source_verified,
        target_authorized=target_authorized,
    )
