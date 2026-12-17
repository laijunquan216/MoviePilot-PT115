"""封存包查重与正式库索引线索。未命中不能证明全库唯一。"""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import sqlite3
from typing import Mapping, NamedTuple

from .cloud_index import SHA1, bounded_int, revision_fingerprint
from .cloud_scan import CoverageError, now_ms
from .config import absolute_path
from .native_provider import DETAIL_SOURCE, LIST_SOURCE
from .package_scope import RootProof, require_scope
from .package_groups import GroupedMember, Member, group_tree
from .package_identity import (EpisodeComparison, MemberEvidence, MovieEvidence,
                               check_episode_hint, check_movie_hint, compare, compare_episodes)
from .package_claims import ClaimKey, movie_claims, movie_path_claim
from .package_capacity import Limits
from .package_policy import GroupKey, HardPolicy, QualityFacts
from .package_recommend import MovieFacts, MovieSelection, Recommendation, _select_movies, recommend_movie_pair
from .package_snapshot import (_INVALID_MEMBER_PATH, _package_read_guard, _review_snapshot, _scan_version, _tree_members,
                               check_final_scan_version, checked_manifest, verify_manifest)
from .store import Store


@dataclass(frozen=True)
class FileComparison:
    object_id: int
    revision_id: int
    status: str
    # 精确组用最小对象 ID 标记，避免大组逐文件复制同伴列表。
    group_id: int | None = None
    snapshot_ids: tuple[int, ...] = ()
    verified_size: int | None = None


@dataclass(frozen=True)
class PackageComparison:
    snapshot_id: int
    files: tuple[FileComparison, ...]


def _issue(row: sqlite3.Row) -> str | None:
    if not row["is_current"]:
        return "stale_member"
    if row["outcome"] == "mismatch":
        return "digest_conflict"
    return _revision_issue(row)


def _revision_issue(row: sqlite3.Row) -> str | None:
    """只检查修订本身，当前路径和后续核验结果由调用方另行复核。"""
    digest = row["sha1"]
    if not isinstance(digest, str) or not SHA1.fullmatch(digest):
        return "digest_unknown"
    if row["sha1_source"] not in (LIST_SOURCE, DETAIL_SOURCE):
        return "source_untrusted"
    if bounded_int(row["size"]) is None:
        return "size_unknown"
    if revision_fingerprint(row["size"], row["modified"], digest) != row["fingerprint"]:
        return "digest_conflict"
    return None


def compare_package(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                    auth_version: int, snapshot_id: int, enabled: bool = False,
                    admin: bool = False, max_members: int = 10000) -> PackageComparison:
    """按对象 ID 返回每个文件的结果。任一父目录失效时拒绝整份比较。"""
    ref = PackageRef(root_id, auth_version, snapshot_id)
    with _compare(store, (ref,), proofs, enabled, admin, max_members) as (files, _):
        return PackageComparison(snapshot_id, files)


@dataclass(frozen=True)
class PackageRef:
    root_id: int
    auth_version: int
    snapshot_id: int


@dataclass(frozen=True)
class PairComparison:
    snapshot_ids: tuple[int, int]
    files: tuple[FileComparison, ...]


def compare_packages(store: Store, first: PackageRef, second: PackageRef,
                     proofs: tuple[RootProof, ...], *, enabled: bool = False,
                     admin: bool = False, max_members: int = 10000) -> PairComparison:
    """只比较同一增强空间的两个不同快照，允许同一包的两轮观察。"""
    with _compare(store, (first, second), proofs, enabled, admin, max_members) as (files, _):
        a, b = sorted((first.snapshot_id, second.snapshot_id))
        return PairComparison((a, b), files)


@contextmanager
def _compare(store: Store, refs: tuple[PackageRef, ...], proofs: tuple[RootProof, ...],
             enabled: bool, admin: bool, max_members: int,
             trees: dict[int, tuple[Member, tuple[Member, ...]]] | None = None
             ) -> Iterator[tuple[tuple[FileComparison, ...], tuple[int, int]]]:
    if enabled is not True or admin is not True:
        raise PermissionError("资源包比较未启用或权限不足")
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            result = _read_packages(db, refs, proofs, enabled, admin, max_members, trees)
        # 归组和结果组装不占用业务读事务，返回前仍须复核授权及存储代次。
        yield result


def _read_packages(db: sqlite3.Connection, refs: tuple[PackageRef, ...], proofs: tuple[RootProof, ...],
                   enabled: bool, admin: bool, max_members: int,
                   trees: dict[int, tuple[Member, tuple[Member, ...]]] | None,
                   library_sources: list[sqlite3.Row] | None = None
                   ) -> tuple[tuple[FileComparison, ...], tuple[int, int]]:
    # 同一对象可能已移动或换版，失效引用不能借用新位置的核验结果。
    manifests = {}
    space = None
    total = 0
    for ref in refs:
        job, count = checked_manifest(db, ref.root_id, proofs, auth_version=ref.auth_version,
                                      snapshot_id=ref.snapshot_id, enabled=enabled, admin=admin,
                                      max_members=max_members)
        current = (job["scope_id"], job["account_generation"])
        if space is not None and current != space:
            raise PermissionError("资源包账号空间不一致")
        space = current
        if ref.snapshot_id in manifests:
            raise ValueError("重复快照")
        total += count
        if total > max_members:
            raise CoverageError("package_group_limit")
        manifests[ref.snapshot_id] = (job, count)

    return _compare_members(db, manifests, space, trees, library_sources)


def _compare_members(db, manifests, space, trees, library_sources):
    """仅接收已经核验的封存成员。"""
    sources: dict[tuple[int, int, str | None], list[int]] = {}
    buckets: dict[str, list[tuple[int, int, int]]] = {}
    results: list[FileComparison] = []
    for snapshot_id, (job, count) in sorted(manifests.items()):
        if trees is not None:
            trees[snapshot_id] = _tree_members(db, job, snapshot_id, count)
        for row in _file_rows(db, job, snapshot_id, count):
            if library_sources is not None:
                library_sources.append(row)
            key, revision = row["object_id"], row["revision_id"]
            issue = _issue(row)
            ids = sources.setdefault((key, revision, issue), [])
            ids.append(snapshot_id)
            if not issue and len(ids) == 1:
                buckets.setdefault(row["sha1"].lower(), []).append((key, revision, row["size"]))

    for (key, revision, issue), ids in sources.items():
        if issue:
            results.append(FileComparison(key, revision, issue, snapshot_ids=tuple(ids)))
    for group in buckets.values():
        status, group_id = "no_package_match", None
        if any(size != group[0][2] for _, _, size in group):
            status = "size_conflict"
        elif len(group) > 1:
            status, group_id = "exact", min(key for key, _, _ in group)
        for key, revision, size in group:
            ids = sources[key, revision, None]
            results.append(FileComparison(key, revision, status, group_id, tuple(ids),
                                          None if status == "size_conflict" else size))
    if space is None:
        raise ValueError("缺少快照")
    return tuple(sorted(results, key=lambda r: (r.object_id, r.revision_id, r.snapshot_ids))), space


def _check_directory_times(db: sqlite3.Connection, snapshot_id: int, cutoff: int) -> None:
    """清单校验后在同一读视图补查未进入文件比较的目录。"""
    if db.execute("""
        SELECT 1 FROM pkg_member m
        JOIN pkg_snapshot s ON s.id=m.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id
        LEFT JOIN cloud_memberships b ON b.object_id=m.object_id AND b.root_id=g.root_id
        LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
        WHERE m.snapshot_id=? AND m.kind='dir'
          AND (p.since IS NULL OR p.since>? OR b.last_seen IS NULL OR p.since>b.last_seen)
        LIMIT 1
    """, (snapshot_id, cutoff)).fetchone():
        raise CoverageError("package_directory_stale")


def _file_rows(db: sqlite3.Connection, job: sqlite3.Row, snapshot_id: int,
               count: int) -> Iterator[sqlite3.Row]:
    # 封存路径损坏时让整轮计数失配。实时位置变化仍只影响单个文件。
    rows = db.execute(f"""
        SELECT m.snapshot_id,m.object_id,m.revision_id,m.kind,m.size,m.modified,v.fingerprint,
               v.sha1,v.sha1_source,d.outcome,b.last_seen AS membership_seen,
               (p.id IS NOT NULL AND b.object_id IS NOT NULL
                AND (m.kind='dir' OR p.since<=b.last_seen)) AS is_current
        FROM pkg_member m
        JOIN pkg_snapshot s ON s.id=m.snapshot_id
        JOIN cloud_objects o ON o.id=m.object_id AND o.kind=m.kind AND o.scope_id=?
        JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=m.object_id
            AND v.size IS m.size AND v.modified IS m.modified
        LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
        LEFT JOIN cloud_memberships b ON b.object_id=m.object_id AND b.root_id=?
        LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
            AND p.revision_id=m.revision_id AND p.parent_provider_id=m.parent_provider_id
            AND p.name=m.name AND p.path=?||'/'||m.relative_path
        WHERE m.snapshot_id=? AND NOT ({_INVALID_MEMBER_PATH}) ORDER BY m.object_id
    """, (job["scope_id"], job["root_id"], job["target_path"], snapshot_id))
    seen = 0
    for row in rows:
        seen += 1
        if row["kind"] == "dir":
            if not row["is_current"]:
                raise CoverageError("package_directory_stale")
            continue
        yield row
    if seen != count:
        raise CoverageError("package_member_mismatch")


@dataclass(frozen=True)
class LibraryCoverage:
    root_id: int
    auth_version: int
    scope_id: int
    account_generation: int
    scan_id: int | None
    updated_at: int | None
    level: int
    gaps: tuple[str, ...]
    snapshot_id: int | None
    digest: str | None


@dataclass(frozen=True)
class IndexHit:
    object_id: int
    revision_id: int
    last_seen: int
    root_id: int
    # 只有通过整根证据核对的文件级精确命中才附带快照。
    snapshot_id: int | None = None


@dataclass(frozen=True)
class LibraryFile:
    object_id: int
    revision_id: int
    status: str
    hits: tuple[IndexHit, ...] = ()


@dataclass(frozen=True)
class LibraryComparison:
    snapshot_id: int
    coverage: LibraryCoverage
    files: tuple[LibraryFile, ...]


@dataclass(frozen=True)
class LibraryRef:
    root_id: int
    auth_version: int


@dataclass(frozen=True)
class LibraryMatrix:
    snapshot_id: int
    coverage: tuple[LibraryCoverage, ...]
    files: tuple[LibraryFile, ...]


def _membership_changed(db: sqlite3.Connection, scan: sqlite3.Row, now: int) -> bool:
    # 封存后的再次观测只能作为索引线索，不能归入原扫描窗口。
    sealed = bounded_int(scan["updated_at"])
    if sealed is None:
        return True
    cutoff = min(now, sealed)
    # V7 只保留每根最后观测时间。扫描开始同毫秒的清单外观测也不能排除。
    extra = db.execute("""
        SELECT 1 FROM cloud_memberships b
        WHERE b.root_id=? AND b.last_seen>=? AND NOT EXISTS (
            SELECT 1 FROM pkg_member m WHERE m.snapshot_id=? AND m.object_id=b.object_id
        ) LIMIT 1
    """, (scan["root_id"], scan["requested_at"], scan["snapshot_id"])).fetchone()
    if extra:
        return True
    # 其他根同时或更晚看到同一对象时，当前归属不明确。目录也参与检查。
    return db.execute("""
        SELECT 1 FROM pkg_member m
        CROSS JOIN cloud_objects o ON o.id=m.object_id
        CROSS JOIN cloud_memberships b ON b.object_id=m.object_id AND b.root_id=?
        LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
        WHERE m.snapshot_id=? AND (
            p.since IS NULL OR p.since>b.last_seen OR
            b.last_seen<>o.last_seen OR b.last_seen NOT BETWEEN ? AND ? OR EXISTS (
                SELECT 1 FROM cloud_memberships other WHERE other.object_id=m.object_id
                AND other.root_id<>b.root_id AND other.last_seen>=b.last_seen
            )
        ) LIMIT 1
    """, (scan["root_id"], scan["snapshot_id"], scan["requested_at"], cutoff)).fetchone() is not None


LIBRARY_FRESH_MS = 86_400_000

# 按快照和文件分组，逐版核对封存成员，缺失成员也必须阻断撤回。
_UNRESOLVED_CORRECTION_SQL = """
    count(*)<>max(version) OR max(version)%2=1
    OR count(CASE WHEN NOT EXISTS (
        SELECT 1 FROM pkg_member m JOIN pkg_snapshot s ON s.id=m.snapshot_id
        WHERE m.snapshot_id=c.snapshot_id AND m.object_id=c.object_id
          AND m.kind='file' AND m.revision_id=c.revision_id
          AND s.sealed_at<=c.recorded_at
    ) THEN 1 END)>0
    OR count(CASE WHEN c.version>1 AND NOT EXISTS (
        SELECT 1 FROM pkg_correction prev
        WHERE prev.snapshot_id=c.snapshot_id AND prev.object_id=c.object_id
          AND prev.version=c.version-1 AND prev.recorded_at<=c.recorded_at
    ) THEN 1 END)>0
    OR count(CASE WHEN action IS NOT
        (CASE version%2 WHEN 1 THEN 'dispute_identity' ELSE 'withdraw' END)
        THEN 1 END)>0
"""

def _unresolved_correction_sql(schema_version: int) -> str:
    # V29 尚无替代提案表。V30 的提案只能位于对应异议与紧随其后的撤回之间。
    if schema_version < 30:
        return _UNRESOLVED_CORRECTION_SQL
    return _UNRESOLVED_CORRECTION_SQL + """
        OR count(CASE WHEN EXISTS (
            SELECT 1 FROM pkg_movie_replacement r
            WHERE r.snapshot_id=c.snapshot_id AND r.object_id=c.object_id AND r.version=c.version
              AND (c.action<>'dispute_identity' OR NOT EXISTS (
                  SELECT 1 FROM pkg_correction w
                  WHERE w.snapshot_id=c.snapshot_id AND w.object_id=c.object_id
                    AND w.version=c.version+1 AND r.recorded_at BETWEEN c.recorded_at AND w.recorded_at
              ))
        ) THEN 1 END)>0
    """



def _orphan_replacement_sql(schema_version: int) -> str:
    # 从提案反查，覆盖来源完全没有纠错记录的情况。调用方限定 sources 快照集合。
    if schema_version < 30:
        return ""
    return """
        UNION ALL SELECT 1 FROM pkg_movie_replacement r
        WHERE r.snapshot_id IN (SELECT snapshot_id FROM sources)
          AND NOT EXISTS (
              SELECT 1 FROM pkg_correction c WHERE c.snapshot_id=r.snapshot_id
                AND c.object_id=r.object_id AND c.version=r.version
          )
    """


def _has_identity_dispute(db: sqlite3.Connection, sid: int, *, as_of: int,
                          simulated_dispute: tuple[int, int] | None = None) -> bool:
    # 旧版迁移夹具也复用本函数构造升级前的活动计划。
    schema_version = db.execute("PRAGMA user_version").fetchone()[0]
    return schema_version >= 29 and db.execute(f"""
        WITH sources(snapshot_id) AS (SELECT ?1)
        SELECT 1 FROM pkg_correction c WHERE snapshot_id=?1
          AND (?2 IS NULL OR object_id<>?2 OR version<>?3)
        GROUP BY object_id HAVING {_unresolved_correction_sql(schema_version)}
          OR max(c.recorded_at)>?4
        {_orphan_replacement_sql(schema_version)}
        LIMIT 1
    """, (sid, *(simulated_dispute or (None, None)), as_of)).fetchone() is not None


def _library_scan_gap(scan: sqlite3.Row) -> str | None:
    if scan["problem"] in ("provider_account_changed", "provider_account_unverified",
                           "historical_account_unconfirmed", "directory_identity_changed"):
        return "invalidated"
    elif (scan["state"] != "complete" or scan["paused"] or scan["problem"]
          or scan["failure_count"] or scan["coverage_level"] < 2):
        return "incomplete"
    return None


def _latest_library_scan(db: sqlite3.Connection, root: RootProof,
                         grant: sqlite3.Row) -> sqlite3.Row | None:
    # 先选最新整根扫描。不能因新扫描缺封存而回退到旧快照。
    return db.execute("""
        SELECT c.id,c.state,c.problem,c.paused,c.coverage_level,c.updated_at,c.requested_at,
               c.failure_count,c.root_id,c.target_path,s.id AS snapshot_id,s.digest,g.scope_id
        FROM cloud_scans c
        LEFT JOIN pkg_snapshot s ON s.scan_id=c.id AND s.target_id=c.target_id
            AND c.mode='rescan'
            AND s.grant_id=? AND s.package_id IS NULL AND s.position_id IS NULL
            AND s.digest_version=1 AND s.sealed_at=c.updated_at AND s.started_at=c.requested_at
        LEFT JOIN pkg_scope g ON g.id=s.grant_id
        WHERE c.root_id=? AND c.target_id=? AND c.target_path=?
        ORDER BY c.id DESC LIMIT 1
    """, (grant["id"], root.root_id, root.chain[-1], root.path)).fetchone()


def _library_coverage(db: sqlite3.Connection, root: RootProof, grant: sqlite3.Row,
                      now: int, remaining: int,
                      frozen: dict[tuple[int, int, int], int]) -> tuple[LibraryCoverage, int]:
    scan = _latest_library_scan(db, root, grant)
    members = []
    snapshot_id = digest = None
    gaps = ["no_frozen_manifest"]
    scan_id = updated = None
    level = 0
    if scan is None:
        gaps.append("no_root_scan")
    else:
        scan_id, updated = scan["id"], scan["updated_at"]
        gap = _library_scan_gap(scan)
        if gap:
            gaps.append(gap)
        else:
            level = scan["coverage_level"]
            if scan["snapshot_id"] is not None:
                sid = scan["snapshot_id"]
                count, valid = verify_manifest(db, sid, scan["digest"], remaining,
                                               limit_code="library_manifest_limit")
                remaining -= count
                if not valid:
                    gaps.append("manifest_invalid")
                else:
                    try:
                        issues = set()
                        for row in _file_rows(db, scan, sid, count):
                            issues.add(_issue(row))
                            members.append((root.root_id, row["object_id"], row["revision_id"]))
                    except CoverageError as exc:
                        gaps.append("manifest_changed" if exc.code == "package_directory_stale"
                                    else "manifest_invalid")
                    else:
                        if "stale_member" in issues or _membership_changed(db, scan, now):
                            gaps.append("manifest_changed")
                        else:
                            snapshot_id, digest = sid, scan["digest"]
                            gaps = ["content_incomplete"] if issues - {None} else []
        if (bounded_int(scan["requested_at"]) is None or bounded_int(updated) is None
                or not scan["requested_at"] <= updated <= now):
            gaps.append("invalid_time")
        elif now - updated > LIBRARY_FRESH_MS:
            gaps.append("stale")
    if snapshot_id is not None and not gaps:
        frozen.update(dict.fromkeys(members, snapshot_id))
    return LibraryCoverage(root.root_id, grant["auth_version"], root.scope_id,
                           grant["account_generation"], scan_id, updated, level, tuple(gaps),
                           snapshot_id, digest), remaining


# 保留冲突行参与候选预算计数，查重和存档复核共用同一归属判定。
_MEMBERSHIP_CONFLICT = """
    EXISTS (
        SELECT 1 FROM cloud_memberships other WHERE other.object_id=b.object_id
        AND other.root_id<>b.root_id AND other.last_seen>=b.last_seen
    )
"""


def _inside_library(db: sqlite3.Connection, root: RootProof, row: sqlite3.Row,
                    parents: dict[tuple[int, str], sqlite3.Row | None], limit: int, now: int) -> bool:
    """沿当前父 ID 核对每一级位置。历史成员和路径前缀均不足以确认归属。"""
    if (row["last_seen"] > now or row["membership_conflict"]
            or row["since"] is None or row["since"] > row["last_seen"]):
        return False
    try:
        path = absolute_path(row["path"])
    except ValueError:
        return False
    if (str(path) != row["path"] or absolute_path(root.path) not in path.parents
            or row["name"] != path.name or row["provider_id"] in root.chain):
        return False
    parent = row["parent_provider_id"]
    path = path.parent
    while str(path) != root.path:
        if not parent or parent in root.chain:
            return False
        key = (root.root_id, parent)
        if key not in parents:
            if len(parents) >= limit:
                raise CoverageError("library_parent_limit")
            parents[key] = db.execute(f"""
                SELECT o.last_seen,p.since,p.path,p.parent_provider_id,p.name FROM cloud_objects o
                JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
                JOIN cloud_memberships b ON b.object_id=o.id AND b.root_id=? AND b.last_seen=o.last_seen
                WHERE o.scope_id=? AND o.provider_id=? AND o.kind='dir'
                  AND NOT {_MEMBERSHIP_CONFLICT}
            """, (root.root_id, root.scope_id, parent)).fetchone()
        directory = parents[key]
        if (not directory or directory["last_seen"] > now
                or directory["since"] is None or directory["since"] > directory["last_seen"]
                or directory["path"] != str(path) or directory["name"] != path.name):
            return False
        parent, path = directory["parent_provider_id"], path.parent
    return parent == root.chain[-1]


def _index_candidates(db: sqlite3.Connection, roots: dict[int, RootProof], digests: list[str],
                      limit: int, now: int) -> Iterator[sqlite3.Row]:
    # 增强页接收时摘要已规范为小写。分批复用 cloud_digest，不加载整个正式库。
    parents: dict[tuple[int, str], sqlite3.Row | None] = {}
    remaining = limit
    scope_id = next(iter(roots.values())).scope_id
    root_marks = ",".join("?" for _ in roots)
    for start in range(0, len(digests), 200):
        batch = digests[start:start + 200]
        marks = ",".join("?" for _ in batch)
        rows = db.execute(f"""
            SELECT o.id AS object_id,o.provider_id,v.id AS revision_id,v.size,v.modified,
                   v.sha1,v.sha1_source,v.fingerprint,d.outcome,p.path,p.parent_provider_id,
                   p.name,p.since,b.root_id,b.last_seen,1 AS is_current,
                   {_MEMBERSHIP_CONFLICT} AS membership_conflict
            FROM cloud_revisions v INDEXED BY cloud_digest
            CROSS JOIN cloud_objects o ON o.id=v.object_id AND o.scope_id=? AND o.kind='file'
            CROSS JOIN cloud_paths p ON p.object_id=o.id AND p.revision_id=v.id AND p.until IS NULL
            CROSS JOIN cloud_memberships b ON b.object_id=o.id AND b.root_id IN ({root_marks})
                AND b.last_seen=o.last_seen
            LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
            WHERE v.sha1 IN ({marks}) LIMIT ?
        """, (scope_id, *roots, *batch, remaining + 1))
        for row in rows:
            remaining -= 1
            if remaining < 0:
                raise CoverageError("library_candidate_limit")
            if not _issue(row) and _inside_library(db, roots[row["root_id"]], row, parents, limit, now):
                yield row


def compare_library(store: Store, package: PackageRef, proofs: tuple[RootProof, ...], *,
                    library_root_id: int, library_auth_version: int, now: int,
                    enabled: bool = False, admin: bool = False,
                    max_members: int = 10000) -> LibraryComparison:
    """只比较指定正式库的本地封存清单与索引线索，时间由服务端提供，不确认收录或播放。"""
    refs = (LibraryRef(library_root_id, library_auth_version),)
    result = _compare_libraries(store, package, proofs, refs, now, enabled, admin, max_members,
                                require_all=False)
    return LibraryComparison(result.snapshot_id, result.coverage[0], result.files)


def compare_libraries(store: Store, package: PackageRef, proofs: tuple[RootProof, ...], *,
                      libraries: tuple[LibraryRef, ...], now: int, enabled: bool = False,
                      admin: bool = False, max_members: int = 10000) -> LibraryMatrix:
    """显式指定同空间全部有效库授权。缺根拒绝，缺覆盖时仅提供已知线索。"""
    return _compare_libraries(store, package, proofs, libraries, now, enabled, admin, max_members,
                              require_all=True)


def _compare_libraries(store: Store, package: PackageRef, proofs: tuple[RootProof, ...],
                       libraries: tuple[LibraryRef, ...], now: int, enabled: bool, admin: bool,
                       max_members: int, *, require_all: bool) -> LibraryMatrix:
    if enabled is not True or admin is not True:
        raise PermissionError("资源包比较未启用或权限不足")
    with _package_read_guard(store), store.read() as db, _review_snapshot(db):
        job, count = checked_manifest(db, package.root_id, proofs, auth_version=package.auth_version,
                                      snapshot_id=package.snapshot_id, enabled=enabled, admin=admin,
                                      max_members=max_members)
        space = (job["scope_id"], job["account_generation"])
        _check_directory_times(db, package.snapshot_id, now)
        rows = _file_rows(db, job, package.snapshot_id, count)
        coverage, files = _library_files(db, space, rows, proofs, libraries, now, enabled, admin,
                                         max_members, require_all=require_all)
        return LibraryMatrix(package.snapshot_id, coverage, files)


def _checked_libraries(db: sqlite3.Connection, space: tuple[int, int], proofs: tuple[RootProof, ...],
                       libraries: tuple[LibraryRef, ...], now: int, enabled: bool, admin: bool,
                       max_members: int, *, require_all: bool, allow_empty: bool = False
                       ) -> tuple[dict[int, RootProof], dict[tuple[int, int, int], int],
                                  tuple[LibraryCoverage, ...]]:
    # 限制逐根授权检查和 SQL 参数数量，超限不截断。
    if len(libraries) > 64 or (not libraries and not allow_empty):
        raise CoverageError("library_root_limit")
    if type(now) is not int or not 0 <= now < 2**63:
        raise ValueError("无效的比较时间")
    roots: dict[int, RootProof] = {}
    coverage = []
    frozen: dict[tuple[int, int, int], int] = {}
    remaining = max_members
    for ref in libraries:
        root, grant = require_scope(db, ref.root_id, proofs, auth_version=ref.auth_version,
                                    role="library", enabled=enabled, admin=admin)
        if root.scope_id != space[0] or grant["account_generation"] != space[1]:
            raise PermissionError("正式库账号空间不一致")
        if root.root_id in roots:
            raise CoverageError("library_root_duplicate")
        roots[root.root_id] = root
        evidence, remaining = _library_coverage(db, root, grant, now, remaining, frozen)
        coverage.append(evidence)
    if require_all:
        active = db.execute("""
            SELECT root_id FROM pkg_scope
            WHERE scope_id=? AND role='library' AND revoked_at IS NULL
        """, (space[0],))
        if any(row[0] not in roots for row in active):
            raise CoverageError("library_root_missing")
    return roots, frozen, tuple(sorted(coverage, key=lambda c: c.root_id))


def _library_files(db: sqlite3.Connection, space: tuple[int, int], rows: Iterator[sqlite3.Row],
                   proofs: tuple[RootProof, ...], libraries: tuple[LibraryRef, ...], now: int,
                   enabled: bool, admin: bool, max_members: int, *, require_all: bool
                   ) -> tuple[tuple[LibraryCoverage, ...], tuple[LibraryFile, ...]]:
    roots, frozen, coverage = _checked_libraries(
        db, space, proofs, libraries, now, enabled, admin, max_members, require_all=require_all)
    sources = []
    sizes: dict[str, set[int]] = {}
    candidates: dict[str, list[IndexHit]] = {}
    for row in rows:
        issue = _issue(row)
        digest = "" if issue else row["sha1"].lower()
        sources.append((row["object_id"], row["revision_id"], issue, digest))
        if not issue:
            sizes.setdefault(digest, set()).add(row["size"])
    for row in _index_candidates(db, roots, sorted(sizes), max_members, now):
        digest = row["sha1"]
        sizes[digest].add(row["size"])
        key = (row["root_id"], row["object_id"], row["revision_id"])
        candidates.setdefault(digest, []).append(
            IndexHit(row["object_id"], row["revision_id"], row["last_seen"], row["root_id"],
                     frozen.get(key)))

    hits = {key: tuple(sorted(group, key=lambda hit: hit.object_id)) for key, group in candidates.items()}
    exact = {key for key, group in hits.items() if any(hit.snapshot_id is not None for hit in group)}
    files = []
    for key, revision, issue, digest in sources:
        if issue:
            files.append(LibraryFile(key, revision, issue))
        elif len(sizes[digest]) > 1:
            files.append(LibraryFile(key, revision, "size_conflict"))
        elif digest in hits:
            status = "manifest_exact" if digest in exact else "index_hit"
            files.append(LibraryFile(key, revision, status, hits[digest]))
        else:
            files.append(LibraryFile(key, revision, "needs_review"))
    return coverage, tuple(files)


@dataclass(frozen=True)
class GroupEvidence:
    snapshot_id: int
    anchor_id: int
    # 每个成员单列，保留数量和原始文件证据。待审附件不视为已归属。
    members: tuple[tuple[str, FileComparison], ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class GroupComparison:
    groups: tuple[GroupEvidence, GroupEvidence]
    status: str
    space: tuple[int, int] | None = None  # 增强空间与账号代次


def _group_members(rows: tuple[GroupedMember, ...], anchor: int
                   ) -> tuple[GroupedMember, list[tuple[str, int]], set[str]]:
    target = next((r for r in rows if r.assignment.member.object_id == anchor), None)
    if type(anchor) is not int or target is None:
        raise ValueError("组锚点不在清单中")
    subject = target.assignment.member
    reasons = set()
    members = []
    if target.review:
        reasons.add(target.review.reason)
        anchor = target.review.anchor_id
    elif target.assignment.status != "primary":
        raise ValueError("仅可比较主视频或受保护组")
    for row in rows:
        item = row.assignment
        member = item.member
        if member.kind != "file":
            continue
        role = row.role
        if target.review:
            if row.review != target.review:
                continue
        elif member.object_id != anchor:
            if item.status == "ambiguous" and anchor in item.candidates:
                reasons.add("ambiguous")
                role = "pending_" + role
            elif (item.status == "unmatched"
                  and member.parent_provider_id == subject.parent_provider_id):
                reasons.add("unmatched")
                role = "pending_" + role
            elif item.status != "matched" or item.candidates != (anchor,):
                continue
        members.append((role, member.object_id))
    return target, members, reasons


def _group_evidence(rows: tuple[GroupedMember, ...], anchor: int,
                    files: dict[int, FileComparison]) -> tuple[GroupEvidence, GroupedMember]:
    target, identities, reasons = _group_members(rows, anchor)
    subject = target.assignment.member
    if target.review:
        anchor = target.review.anchor_id
    members = []
    for role, object_id in identities:
        file = files[object_id]
        if file.status not in ("exact", "no_package_match"):
            reasons.add(file.status)
        members.append((role, file))
    return GroupEvidence(subject.snapshot_id, anchor, tuple(members), tuple(sorted(reasons))), target


def _signature(group: GroupEvidence) -> list[tuple[str, int]]:
    # 仅在无待审项时使用。精确组以最小对象 ID 代表，单例沿用自身 ID。
    return sorted((role, file.group_id or file.object_id) for role, file in group.members)


def compare_groups(store: Store, first: PackageRef, second: PackageRef,
                   proofs: tuple[RootProof, ...], *, first_id: int, second_id: int,
                   enabled: bool = False, admin: bool = False,
                   max_members: int = 10000) -> GroupComparison:
    """按两个快照的指定锚点比较内容。仅证明归组成员相同，不推断作品或版本。"""
    with _group_pair(store, first, second, proofs, first_id, second_id,
                     enabled, admin, max_members) as (result, _):
        return result


@contextmanager
def _group_pair(store: Store, first: PackageRef, second: PackageRef,
                proofs: tuple[RootProof, ...], first_id: int, second_id: int,
                enabled: bool, admin: bool, max_members: int
                ) -> Iterator[tuple[GroupComparison, tuple[GroupedMember, GroupedMember]]]:
    trees: dict[int, tuple[Member, tuple[Member, ...]]] = {}
    with _compare(store, (first, second), proofs, enabled, admin, max_members, trees) as (files, space):
        def evidence(ref: PackageRef, anchor: int) -> tuple[GroupEvidence, GroupedMember]:
            rows = group_tree(*trees[ref.snapshot_id])
            return _group_evidence(rows, anchor, {f.object_id: f for f in files
                                                  if ref.snapshot_id in f.snapshot_ids})

        (left, a), (right, b) = evidence(first, first_id), evidence(second, second_id)
        if left.snapshot_id > right.snapshot_id:
            left, right = right, left
            a, b = b, a
        if left.reasons or right.reasons:
            status = "review"
        elif _signature(left) != _signature(right):
            status = "different_review"
        elif {f.object_id for _, f in left.members} == {f.object_id for _, f in right.members}:
            status = "same_objects"
        else:
            status = "exact_group"
        yield GroupComparison((left, right), status, space), (a, b)


@dataclass(frozen=True)
class MoviePair:
    content: GroupComparison
    status: str
    reasons: tuple[str, ...]
    sources: tuple[MovieEvidence | None, MovieEvidence | None]


def compare_movie_groups(store: Store, first: PackageRef, second: PackageRef,
                         proofs: tuple[RootProof, ...], *, first_id: int, second_id: int,
                         first_source: MovieEvidence | None, second_source: MovieEvidence | None,
                         enabled: bool = False, admin: bool = False,
                         max_members: int = 10000) -> MoviePair:
    """只核对指定两组的版本可比性，不推断作品全集、轨道相同或可替代。"""
    with _group_pair(store, first, second, proofs, first_id, second_id,
                     enabled, admin, max_members) as (content, rows):
        return _movie_pair(content, rows, first, second, first_source, second_source)


def _movie_pair(content: GroupComparison, rows: tuple[GroupedMember, GroupedMember],
                first: PackageRef, second: PackageRef, first_source: MovieEvidence | None,
                second_source: MovieEvidence | None) -> MoviePair:
    sources = ((first_source, second_source) if first.snapshot_id < second.snapshot_id
               else (second_source, first_source))
    reasons = set()
    for row, source in zip(rows, sources):
        if source is None:
            reasons.add("evidence_missing")
            continue
        if not isinstance(source, MovieEvidence):
            raise ValueError("电影证据类型不符")
        check = check_movie_hint(row, source)
        if "member_mismatch" in check.reasons:
            raise ValueError("电影证据与指定成员不符")
        reasons.update(check.reasons)
    left, right = sources
    if left is not None and right is not None:
        # 在比较剪辑之前核对跨包年份与来源，不能用内容命中消解身份冲突。
        reasons.update(compare(left.candidates + right.candidates).reasons)
    if content.status == "review":
        reasons.add("group_review")
    if reasons:
        return MoviePair(content, "review", tuple(sorted(reasons)), sources)

    assert left is not None and right is not None
    if left.cut != right.cut:
        reasons.add("different_cut")
    if left.transfer != right.transfer:
        reasons.add("different_transfer")
    status = "protected" if reasons else "comparable"
    return MoviePair(content, status, tuple(sorted(reasons)), sources)


@dataclass(frozen=True)
class MovieQuality:
    """由服务端核对时效的质量与保护证据，容量只从封存成员读取。"""

    utilities: Mapping[str, int | float]
    protections: frozenset[str] | None
    measured: tuple[QualityFacts, ...] = ()
    filename: QualityFacts = QualityFacts()


def recommend_snapshot_movies(store: Store, first: PackageRef, second: PackageRef,
                              proofs: tuple[RootProof, ...], *, first_source: MovieEvidence,
                              second_source: MovieEvidence, quality: Mapping[GroupKey, MovieQuality],
                              weights: Mapping[str, int | float], hard: HardPolicy = HardPolicy(),
                              target_bytes: int | None = None, limits: Limits = Limits(),
                              enabled: bool = False, admin: bool = False,
                              max_members: int = 10000) -> Recommendation | MoviePair:
    """单次只读比较后模拟推荐。不可比时原样返回比较证据，不进入评分。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包推荐未启用或权限不足")
    with _group_pair(store, first, second, proofs, first_source.object_id, second_source.object_id,
                     enabled, admin, max_members) as (content, rows):
        pair = _movie_pair(content, rows, first, second, first_source, second_source)
        if pair.status != "comparable":
            return pair

        groups = {(g.snapshot_id, g.anchor_id): g for g in pair.content.groups}
        facts = _movie_facts(groups, quality)
        if pair.content.space is None:
            raise PermissionError("缺少账号空间")
        scope_id, generation = pair.content.space
        return recommend_movie_pair(pair, facts, scope_id=scope_id, account_generation=generation,
                                    weights=weights, hard=hard, target_bytes=target_bytes, limits=limits)


@dataclass(frozen=True)
class EpisodeGroupPair:
    content: GroupComparison
    coverage: EpisodeComparison
    sources: tuple[MemberEvidence | None, MemberEvidence | None]


def compare_episode_groups(store: Store, first: PackageRef, second: PackageRef,
                           proofs: tuple[RootProof, ...], *, first_id: int, second_id: int,
                           first_source: MemberEvidence | None, second_source: MemberEvidence | None,
                           enabled: bool = False, admin: bool = False,
                           max_members: int = 10000) -> EpisodeGroupPair:
    """分别核对两组的集号覆盖与文件证据。相同集号不能证明附件齐全或可替代。"""
    with _group_pair(store, first, second, proofs, first_id, second_id,
                     enabled, admin, max_members) as (content, rows):
        sources = ((first_source, second_source) if first.snapshot_id < second.snapshot_id
                   else (second_source, first_source))
        reasons = set()
        for row, source in zip(rows, sources):
            if source is None:
                reasons.add("evidence_missing")
                continue
            if not isinstance(source, MemberEvidence):
                raise ValueError("剧集证据类型不符")
            check = check_episode_hint(row, source)
            if "member_mismatch" in check.reasons:
                raise ValueError("剧集证据与指定成员不符")
            reasons.update(check.reasons)

        left, right = sources
        coverage = EpisodeComparison("review")
        shared = ()
        if left is not None and right is not None:
            coverage = compare_episodes(left.evidence, right.evidence)
            # 仅两侧名称与独立编号均吻合时保留交集，包括跨包部分重叠。
            if not reasons:
                shared = coverage.shared
            reasons.update(coverage.reasons)
        if content.status == "review":
            reasons.add("group_review")
        if reasons:
            coverage = EpisodeComparison("review", tuple(sorted(reasons)), shared)
        return EpisodeGroupPair(content, coverage, sources)


def _movie_facts(groups: Mapping[GroupKey, GroupEvidence], quality: Mapping[GroupKey, MovieQuality]
                 ) -> dict[GroupKey, MovieFacts]:
    if set(groups) != set(quality) or any(type(n) is not int for key in quality for n in key):
        raise ValueError("质量证据与组合不匹配")
    facts = {}
    for key, group in groups.items():
        row = quality[key]
        sizes = {(f.object_id, f.revision_id): f.verified_size for _, f in group.members}
        facts[key] = MovieFacts(sizes, row.utilities, row.protections, row.measured, row.filename)
    return facts


@dataclass(frozen=True)
class MovieCompetition:
    space: tuple[int, int]
    groups: tuple[GroupEvidence, ...]
    sources: tuple[MovieEvidence, ...]
    reasons: tuple[str, ...]
    selection: MovieSelection | None

    @property
    def recommendation_reason(self) -> str:
        """由已绑定的评分与门槛推导，不改变旧报告摘要。"""
        if self.selection is None or self.selection.recommended is None:
            return "recommendation_unproven"
        eligible = sum(score.assessment.meets_requirements for score in self.selection.scores)
        return "only_eligible" if eligible == 1 else "strict_score_lead"


def compare_movie_candidates(store: Store, candidates: tuple[tuple[PackageRef, MovieEvidence], ...],
                             proofs: tuple[RootProof, ...], *, quality: Mapping[GroupKey, MovieQuality],
                             weights: Mapping[str, int | float], hard: HardPolicy = HardPolicy(),
                             target_bytes: int | None = None, limits: Limits = Limits(),
                             enabled: bool = False, admin: bool = False,
                             max_members: int = 10000) -> MovieCompetition:
    """每个封存快照指定一个主体。结论仅限给定集合，不代表正式库或其他包。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包推荐未启用或权限不足")
    if len(candidates) < 2:
        raise ValueError("至少需要两个候选")
    ordered = sorted(candidates, key=lambda item: item[0].snapshot_id)
    refs = tuple(ref for ref, _ in ordered)
    trees = {}
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            files, space = _read_packages(db, refs, proofs, enabled, admin, max_members, trees)
            now = now_ms()
            disputed = any(_has_identity_dispute(db, ref.snapshot_id, as_of=now) for ref in refs)
        return _rank_movies(ordered, files, space, trees, quality, weights, hard,
                            target_bytes, limits, disputed=disputed)


def _rank_movies(ordered: list[tuple[PackageRef, MovieEvidence]], files: tuple[FileComparison, ...],
                 space: tuple[int, int], trees: dict[int, tuple[Member, tuple[Member, ...]]],
                 quality: Mapping[GroupKey, MovieQuality], weights: Mapping[str, int | float],
                 hard: HardPolicy, target_bytes: int | None, limits: Limits, *,
                 disputed: bool = False) -> MovieCompetition:
    sources = tuple(source for _, source in ordered)
    by_snapshot = {ref.snapshot_id: {} for ref, _ in ordered}
    for file in files:
        for sid in file.snapshot_ids:
            by_snapshot[sid][file.object_id] = file

    groups = {}
    reasons = set()
    for ref, source in ordered:
        if not isinstance(source, MovieEvidence):
            raise ValueError("电影证据类型不符")
        sid = ref.snapshot_id
        group, row = _group_evidence(group_tree(*trees[sid]), source.object_id, by_snapshot[sid])
        check = check_movie_hint(row, source)
        if "member_mismatch" in check.reasons:
            raise ValueError("电影证据与指定成员不符")
        reasons.update(check.reasons)
        if group.reasons:
            reasons.add("group_review")
        groups[sid, group.anchor_id] = group

    if disputed:
        reasons.add("package_identity_unresolved")
    identity = compare(tuple(c for source in sources for c in source.candidates))
    reasons.update(identity.reasons)
    first = sources[0]
    if any(s.cut != first.cut for s in sources):
        reasons.add("different_cut")
    if any(s.transfer != first.transfer for s in sources):
        reasons.add("different_transfer")
    evidence = tuple(groups.values())
    if reasons or identity.work_key is None:
        return MovieCompetition(space, evidence, sources, tuple(sorted(reasons)), None)

    signatures = {tuple(_signature(g)) for g in evidence}
    selection = _select_movies(groups, _movie_facts(groups, quality), space, identity.work_key,
                               (first.cut, first.transfer), hard, weights, target_bytes, limits,
                               len(signatures) != len(groups))
    return MovieCompetition(space, evidence, sources, selection.reasons, selection)


@dataclass(frozen=True)
class LibraryMemberReview:
    group: GroupKey
    role: str
    file: LibraryFile


@dataclass(frozen=True)
class LibraryMovieEvidence:
    """内部合成证据，时间为毫秒。调用方不能从客户端直接接收。"""
    root_id: int
    revision_id: int
    movie: MovieEvidence
    observed_at: int
    expires_at: int


@dataclass(frozen=True)
class LibraryVersion:
    root_id: int
    snapshot_id: int
    object_id: int
    revision_id: int
    relation: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class AttachmentDifference:
    # 差异仅限此包组与此库组。相同内容按对象 ID 从小到大一一配对。
    package: GroupKey
    package_only: tuple[tuple[str, int], ...]
    library_only: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class LibraryGroupMatch:
    library: GroupKey
    members: tuple[tuple[str, int], ...]
    status: str
    exact_packages: tuple[GroupKey, ...] = ()
    differences: tuple[AttachmentDifference, ...] = ()


@dataclass(frozen=True)
class _LibraryGroup:
    key: GroupKey
    members: tuple[tuple[str, int], ...]
    pending: bool


def _library_groups(tree: tuple[GroupedMember, ...], conflicting: set[int],
                    content: dict[GroupKey, int]) -> Iterator[_LibraryGroup]:
    """按唯一归属收集附件。只核对与包内正片精确命中的主体。"""
    attachments: dict[int, list[tuple[str, int]]] = {}
    ambiguous = set()
    unmatched = set()
    for row in tree:
        item = row.assignment
        if item.status == "matched":
            attachments.setdefault(item.candidates[0], []).append((row.role, item.member.object_id))
        elif item.status == "ambiguous":
            ambiguous.update(item.candidates)
        elif item.status == "unmatched":
            unmatched.add(item.member.parent_provider_id)
    for row in tree:
        subject = row.assignment.member
        obj = subject.object_id
        key = (subject.snapshot_id, obj)
        if key in content:
            members = ((row.role, obj), *attachments.get(obj, ()))
            pending = (obj in ambiguous or subject.parent_provider_id in unmatched
                       or any(member in conflicting for _, member in members))
            yield _LibraryGroup(key, members, pending)


def _unpaired(items: list[tuple[str, int, int]], other: list[tuple[str, int, int]]
              ) -> tuple[tuple[str, int], ...]:
    remaining = Counter((role, token) for role, token, _ in other)
    result = []
    for role, token, obj in sorted(items):
        if remaining[role, token]:
            remaining[role, token] -= 1
        else:
            result.append((role, obj))
    return tuple(result)


def _match_library_groups(competition: MovieCompetition, versions: tuple[LibraryVersion, ...],
                          hits: dict[GroupKey, int], content: dict[GroupKey, int],
                          groups: list[_LibraryGroup], disputed: set[int],
                          reasons: set[str], budget: int) -> tuple[LibraryGroupMatch, ...]:
    # 同内容的任何库内主体身份未决时，不借另一个根的身份确认整组重复。
    confirmed = {(v.snapshot_id, v.object_id) for v in versions if v.relation == "same_version"}
    unresolved = {token for key, token in content.items() if key not in confirmed}
    packages: dict[int, list[GroupEvidence]] = {}
    for group in competition.groups:
        if not group.reasons:
            for _, member in group.members:
                if member.object_id == group.anchor_id:
                    packages.setdefault(member.group_id or member.object_id, []).append(group)
                    break
    result = []
    for library in groups:
        key, members = library.key, library.members
        exact = []
        differences = []
        token = content[key]
        if library.pending or token in unresolved or token in disputed or token not in packages:
            status = "review"
        else:
            # 0 代表无精确命中的库内附件，不能匹配任何包内对象。
            stored = [(role, hits.get((key[0], obj), 0), obj)
                      for role, obj in members if obj != key[1]]
            for group in packages[token]:
                # 同一视频大量重复时限制组合展开，每对计一次主体和双方附件。
                budget -= len(group.members) + len(stored)
                if budget < 0:
                    raise CoverageError("library_pair_limit")
                package = (group.snapshot_id, group.anchor_id)
                incoming = [(role, f.group_id or f.object_id, f.object_id)
                            for role, f in group.members if f.object_id != group.anchor_id]
                left, right = _unpaired(incoming, stored), _unpaired(stored, incoming)
                if left or right:
                    differences.append(AttachmentDifference(package, left, right))
                else:
                    exact.append(package)
            status = "exact" if exact else "attachment_difference"
            if differences:
                reasons.add("library_group_attachment_difference")
        reasons.add("library_group_" + status)
        result.append(LibraryGroupMatch(key, members, status, tuple(exact), tuple(differences)))
    return tuple(result)


def _library_versions(db: sqlite3.Connection, coverage: tuple[LibraryCoverage, ...],
                      proofs: tuple[RootProof, ...], evidence: tuple[LibraryMovieEvidence, ...],
                      competition: MovieCompetition, content: dict[GroupKey, int], conflicts: set[str], now: int,
                      groups: list[_LibraryGroup],
                      reasons: set[str]) -> tuple[LibraryVersion, ...]:
    """只从已复核的整根清单取成员，外来证据不能扩大查询范围。"""
    pending: dict[GroupKey, list[LibraryMovieEvidence]] = {}
    for item in evidence:
        if (not isinstance(item, LibraryMovieEvidence) or not isinstance(item.movie, MovieEvidence)
                or any(type(v) is not int or v <= 0 for v in
                       (item.root_id, item.revision_id, item.movie.snapshot_id, item.movie.object_id))):
            raise ValueError("正式库电影证据绑定无效")
        pending.setdefault((item.movie.snapshot_id, item.movie.object_id), []).append(item)

    roots = {proof.root_id: proof for proof in proofs}
    first = competition.sources[0]
    # 只有包间身份核对通过才会比较库内身份，保留已有年份以便检测冲突。
    representative = next((c for source in competition.sources for c in source.candidates
                           if c.year is not None), None)
    if representative is None and first.candidates:
        representative = first.candidates[0]
    versions = []
    for root in coverage:
        sid = root.snapshot_id
        if root.gaps or sid is None:
            reasons.add("library_identity_unknown")
            continue
        proof = roots[root.root_id]
        # 库根自身不在清单中，0 仅作树上下文，不能绑定证据。
        parent = Member(sid, 0, "", proof.path.rsplit("/", 1)[-1], "dir", proof.chain[-1])
        revisions = {}
        conflicting = set()
        members = []
        for row in db.execute("""
            SELECT m.object_id,m.parent_provider_id,m.name,m.kind,o.provider_id,m.revision_id,v.sha1
            FROM pkg_member m JOIN cloud_objects o ON o.id=m.object_id
            JOIN cloud_revisions v ON v.id=m.revision_id
            WHERE m.snapshot_id=? ORDER BY m.object_id
        """, (sid,)):
            members.append(Member(sid, *row[:5]))
            revisions[row["object_id"]] = row["revision_id"]
            if row["kind"] == "file" and row["sha1"].lower() in conflicts:
                conflicting.add(row["object_id"])
        tree = group_tree(parent, tuple(members))
        groups.extend(_library_groups(tree, conflicting, content))
        for row in tree:
            obj = row.assignment.member.object_id
            key = (sid, obj)
            if row.movie_version_hint is None:
                if row.review or key in content:
                    reasons.add("library_identity_unknown")
                continue
            items = pending.pop(key, [])
            issues = set()
            relation = "review"
            if not items:
                issues.add("library_identity_missing")
            elif len(items) != 1:
                issues.add("library_identity_multiple")
            else:
                item = items[0]
                movie = item.movie
                if item.root_id != root.root_id or item.revision_id != revisions[obj]:
                    issues.add("library_binding_mismatch")
                elif (type(item.observed_at) is not int or type(item.expires_at) is not int
                      or not root.updated_at <= item.observed_at <= now < item.expires_at < 2**63):
                    issues.add("library_evidence_invalid_time")
                else:
                    issues.update(check_movie_hint(row, movie).reasons)
                    if obj in conflicting:
                        issues.add("library_size_conflict")
                    if competition.selection is None or representative is None:
                        issues.add("package_identity_unresolved")
                    elif not issues:
                        issues.update(compare((representative,) + movie.candidates).reasons)
                    if not issues:
                        if (movie.cut, movie.transfer) == (first.cut, first.transfer):
                            relation = "same_version"
                        elif key in content:
                            issues.add("library_content_version_conflict")
                        else:
                            relation = "other_version"
            if issues:
                reasons.add("library_identity_unknown")
            else:
                reasons.add("library_" + relation)
            versions.append(LibraryVersion(root.root_id, sid, obj, revisions[obj], relation,
                                           tuple(sorted(issues))))
    if pending:
        reasons.update(("library_binding_mismatch", "library_identity_unknown"))
    return tuple(versions)


@dataclass(frozen=True)
class LibraryMovieReview:
    # 包内评分只供横向比较，不能作为入库决定。
    competition: MovieCompetition
    coverage: tuple[LibraryCoverage, ...]
    members: tuple[LibraryMemberReview, ...]
    reasons: tuple[str, ...]
    versions: tuple[LibraryVersion, ...] = ()
    group_matches: tuple[LibraryGroupMatch, ...] = ()


def review_movie_libraries(store: Store, candidates: tuple[tuple[PackageRef, MovieEvidence], ...],
                           proofs: tuple[RootProof, ...], *, libraries: tuple[LibraryRef, ...],
                           now: int, quality: Mapping[GroupKey, MovieQuality],
                           weights: Mapping[str, int | float], hard: HardPolicy = HardPolicy(),
                           target_bytes: int | None = None, limits: Limits = Limits(),
                           enabled: bool = False, admin: bool = False,
                           library_evidence: tuple[LibraryMovieEvidence, ...] = (),
                           max_members: int = 10000) -> LibraryMovieReview:
    """按同一读时点核对多包与全体授权库根。分别核对内容与版本，旧版本一律保留。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包比较未启用或权限不足")
    if len(candidates) < 2:
        raise ValueError("至少需要两个候选")
    ordered = sorted(candidates, key=lambda item: item[0].snapshot_id)
    refs = tuple(ref for ref, _ in ordered)
    trees = {}
    rows = []
    with _package_read_guard(store), store.read() as db, _review_snapshot(db):
        files, space = _read_packages(db, refs, proofs, enabled, admin, max_members, trees, rows)
        disputed = any(_has_identity_dispute(db, ref.snapshot_id, as_of=now) for ref in refs)
        competition = _rank_movies(ordered, files, space, trees, quality, weights, hard,
                                   target_bytes, limits, disputed=disputed)
        return _review_library_rows(db, competition, space, rows, proofs, libraries, library_evidence,
                                    now, enabled, admin, max_members)


def _review_library_rows(db: sqlite3.Connection, competition: MovieCompetition, space: tuple[int, int],
                         rows: list[sqlite3.Row], proofs: tuple[RootProof, ...],
                         libraries: tuple[LibraryRef, ...], library_evidence: tuple[LibraryMovieEvidence, ...],
                         now: int, enabled: bool, admin: bool, max_members: int) -> LibraryMovieReview:
    coverage, matches = _library_files(db, space, iter(rows), proofs, libraries, now,
                                      enabled, admin, max_members, require_all=True)
    # 同一对象和修订可在多个快照出现，失效位置的证据不能与有效位置合并。
    by_member = {(row["snapshot_id"], row["object_id"]): match
                 for row, match in zip(rows, matches, strict=True)}
    reasons = set(competition.reasons)
    reasons.update(("keep_library_version", "playback_unknown"))
    content = {}
    hits = {}
    indexed = set()
    disputed = set()
    attachments = set()
    if any(root.gaps for root in coverage):
        reasons.add("library_coverage_gap")
    relevant = []
    for group in competition.groups:
        primary_token = None
        size_conflict = False
        for role, member in group.members:
            match = by_member[group.snapshot_id, member.object_id]
            relevant.append(LibraryMemberReview((group.snapshot_id, group.anchor_id), role, match))
            if match.status == "size_conflict":
                size_conflict = True
                reasons.add("library_size_conflict")
            elif match.status == "index_hit":
                reasons.add("library_index_only")
            elif match.status == "manifest_exact":
                reasons.add("library_content_match")
            primary = member.object_id == group.anchor_id
            token = member.group_id or member.object_id
            if primary:
                primary_token = token
            else:
                attachments.add((group.snapshot_id, group.anchor_id))
            if (primary, token) in indexed or match.status != "manifest_exact":
                continue
            indexed.add((primary, token))
            for hit in match.hits:
                if hit.snapshot_id is not None:
                    key = (hit.snapshot_id, hit.object_id)
                    hits[key] = token
                    if primary:
                        content[key] = token
        if size_conflict and primary_token is not None:
            disputed.add(primary_token)
    if len(library_evidence) > max_members:
        raise CoverageError("library_evidence_limit")
    conflicts = {row["sha1"].lower() for row, hit in zip(rows, matches, strict=True)
                 if hit.status == "size_conflict"}
    groups = []
    versions = _library_versions(db, coverage, proofs, library_evidence, competition,
                                 content, conflicts, now, groups, reasons)
    group_matches = _match_library_groups(competition, versions, hits, content, groups, disputed,
                                          reasons, max_members)
    for match in group_matches:
        attachments.difference_update(match.exact_packages)
    if attachments:
        reasons.add("library_attachment_unknown")
    return LibraryMovieReview(competition, coverage, tuple(relevant), tuple(sorted(reasons)),
                              versions, group_matches)


@dataclass(frozen=True)
class TimedMovieEvidence:
    """内部识别证据，时间为 UTC 毫秒。不得从请求体构造。"""
    source: MovieEvidence
    observed_at: int
    expires_at: int


@dataclass(frozen=True)
class MovieDraftItem:
    """内部清单引用。文件比较仅覆盖本批源包，拟选不表示策略推荐。"""
    snapshot_id: int
    object_id: int
    role: str
    disposition: str
    reason: str
    assignment: str
    candidates: tuple[int, ...]
    protection_anchor: int | None
    file: FileComparison | None


class FrozenFile(NamedTuple):
    snapshot_id: int
    object_id: int
    revision_id: int
    fingerprint: str
    sha1_source: str | None
    outcome: str | None
    status: str
    exact_sha1: str | None
    verified_size: int | None


@dataclass(frozen=True)
class MovieDraftPreview:
    keys: tuple[ClaimKey, ...]
    items: tuple[MovieDraftItem, ...]
    report_digest: str | None  # 仅逐成员预览计算，不能用作计划有效性凭据
    frozen_files: tuple[FrozenFile, ...] = field(repr=False)


def _movie_candidates(source: MovieEvidence) -> list[tuple[str, str, str, str, int]]:
    """身份已核对。保留重复候选，片名仅参与摘要，不另存原文。"""
    return sorted((c.source, c.media_type, c.native_id,
                   hashlib.sha256(c.name.encode("utf-8")).hexdigest(), c.year or 0)
                  for c in source.candidates)


class FrozenMovie(NamedTuple):
    ref: PackageRef
    object_id: int
    candidates: list[tuple[str, str, str, str, int]]
    cut: str | None
    transfer: str | None


def _draft_digest(selected: list[FrozenMovie],
                  proofs: tuple[RootProof, ...], trees: dict[int, tuple[Member, tuple[Member, ...]]],
                  manifests: dict[int, str], evidence: dict[tuple[int, int], FrozenFile],
                  keys: tuple[ClaimKey, ...], items: list[MovieDraftItem]) -> str:
    """只散列稳定内容。时间和本地行号留给计划时效与关联校验。"""
    digest = hashlib.sha256(b"pt115:movie-member-report:v2\n")

    def add(record: tuple) -> None:
        digest.update(json.dumps(record, separators=(",", ":"), allow_nan=False).encode("ascii"))
        digest.update(b"\n")

    roots = {proof.root_id: proof for proof in proofs}
    targets = {sid: root.provider_id for sid, (root, _) in trees.items()}
    objects = {(sid, obj.object_id): obj.provider_id
               for sid, (root, members) in trees.items() for obj in (root, *members)}
    for source in sorted(selected, key=lambda movie: targets[movie.ref.snapshot_id]):
        ref = source.ref
        sid = ref.snapshot_id
        root = trees[sid][0]
        proof = roots[ref.root_id]
        add(("source", proof.storage, proof.account_fingerprint, keys[0].account_generation,
             proof.chain, ref.auth_version, targets[sid], root.name, manifests[sid],
             objects[sid, source.object_id], source.candidates, source.cut, source.transfer))
    for key in keys:
        add(("claim", key.kind, key.fingerprint))

    for item in sorted(items, key=lambda i: (targets[i.snapshot_id], objects[i.snapshot_id, i.object_id])):
        sid, obj = item.snapshot_id, item.object_id
        file = item.file
        comparison = None
        if file is not None:
            row = evidence[sid, obj]
            # 精确组的最小本地行号随入库顺序变化，改用可信内容键。
            group = (row.exact_sha1, row.verified_size) if row.status == "exact" else None
            comparison = (row.fingerprint, row.sha1_source, row.outcome, row.status, group,
                          row.verified_size, sorted(targets[s] for s in file.snapshot_ids))
        add(("member", targets[sid], objects[sid, obj], item.role, item.disposition,
             item.reason, item.assignment, sorted(objects[sid, c] for c in item.candidates),
             objects[sid, item.protection_anchor] if item.protection_anchor is not None else None,
             comparison))
    return digest.hexdigest()


def _draft_items(tree: tuple[GroupedMember, ...], group: GroupEvidence,
                 files: dict[int, FileComparison]) -> Iterator[MovieDraftItem]:
    chosen = {file.object_id for _, file in group.members}
    for row in tree:
        assignment = row.assignment
        member = assignment.member
        obj = member.object_id
        if obj in chosen:
            disposition = "proposed"
            reason = "selected_primary" if obj == group.anchor_id else "matched_attachment"
        else:
            disposition = "retain"
            if row.review:
                reason = row.review.reason
            elif member.kind == "dir":
                reason = "directory"
            elif assignment.status in ("primary", "matched"):
                reason = "unselected_group"
            else:
                reason = assignment.status
        yield MovieDraftItem(member.snapshot_id, obj, row.role, disposition, reason,
                             assignment.status, assignment.candidates,
                             row.review.anchor_id if row.review else None,
                             files[obj] if member.kind == "file" else None)


def preview_movie_draft(store: Store, selected: tuple[tuple[PackageRef, TimedMovieEvidence], ...],
                        proofs: tuple[RootProof, ...], *, now: int, enabled: bool = False,
                        admin: bool = False, max_members: int = 10000) -> MovieDraftPreview:
    """只读复算每个源成员的去向。仅接受内部证据及服务端时间，不读取或取得计划占用。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包模拟预览未启用或权限不足")
    with _package_read_guard(store), store.read() as db, _review_snapshot(db):
        draft = _checked_movie_draft(db, selected, proofs, now, enabled, admin, max_members,
                                     include_items=True)
        for ref, _ in selected:
            _check_directory_times(db, ref.snapshot_id, now)
        return draft


def snapshot_movie_claims(store: Store, selected: tuple[tuple[PackageRef, TimedMovieEvidence], ...],
                          proofs: tuple[RootProof, ...], *, now: int, enabled: bool = False,
                          admin: bool = False, max_members: int = 10000) -> tuple[ClaimKey, ...]:
    """每个快照选一组，仅预览占用键。调用方提供服务端时间（UTC 毫秒）和独立识别证据。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包模拟占用未启用或权限不足")
    with _package_read_guard(store), store.read() as db, _review_snapshot(db):
        draft = _checked_movie_draft(db, selected, proofs, now, enabled, admin, max_members)
        for ref, _ in selected:
            _check_directory_times(db, ref.snapshot_id, now)
        return draft.keys


def _current_movie_manifest(db: sqlite3.Connection, sid: int, evidence: TimedMovieEvidence,
                            now: int) -> str:
    sealed = db.execute("""
        SELECT s.sealed_at,s.digest FROM pkg_snapshot s WHERE s.id=? AND NOT EXISTS (
            SELECT 1 FROM pkg_snapshot newer
            WHERE newer.grant_id=s.grant_id AND newer.target_id=s.target_id AND newer.id>s.id
        )
    """, (sid,)).fetchone()
    if (not sealed or bounded_int(sealed[0]) is None
            or bounded_int(evidence.observed_at) is None
            or bounded_int(evidence.expires_at) is None
            or not sealed[0] <= evidence.observed_at <= now < evidence.expires_at):
        raise ValueError("快照已被替代或电影证据时效无效")
    if db.execute("SELECT 1 FROM pkg_source_extra WHERE snapshot_id=? LIMIT 1", (sid,)).fetchone():
        raise ValueError("源包出现清单外成员，请重新扫描")
    if _has_identity_dispute(db, sid, as_of=now):
        raise ValueError("源包存在未撤回或记录异常的身份异议")
    return sealed["digest"]


def _checked_movie_draft(db: sqlite3.Connection, selected: tuple[tuple[PackageRef, TimedMovieEvidence], ...],
                         proofs: tuple[RootProof, ...], now: int, enabled: bool, admin: bool,
                         max_members: int, *, include_items: bool = False,
                         target_path: str | None = None) -> MovieDraftPreview:
    if not selected or bounded_int(now) is None:
        raise ValueError("缺少选中组或时间无效")
    trees = {}
    rows = []
    refs = tuple(ref for ref, _ in selected)
    files, space = _read_packages(db, refs, proofs, enabled, admin, max_members, trees, rows)
    by_snapshot = {sid: {} for sid in trees}
    for file in files:
        for sid in file.snapshot_ids:
            by_snapshot[sid][file.object_id] = file
    groups = []
    items = []
    manifests = {}
    for ref, evidence in selected:
        sid = ref.snapshot_id
        manifest = _current_movie_manifest(db, sid, evidence, now)
        source = evidence.source
        tree = group_tree(*trees[sid])
        group, anchor = _group_evidence(tree, source.object_id, by_snapshot[sid])
        if check_movie_hint(anchor, source).reasons:
            raise ValueError("电影证据与封存成员不一致或待审")
        groups.append((group, source))
        if include_items:
            manifests[sid] = manifest
            items.extend(_draft_items(tree, group, by_snapshot[sid]))
    digests = {(row["object_id"], row["revision_id"]): row["sha1"]
               for row in rows if _issue(row) is None}
    keys = movie_claims(space, tuple(groups), digests)
    if target_path is not None:
        if len(selected) != 1:
            raise ValueError("一个模拟目标只能绑定一个电影组")
        keys = tuple(sorted((*keys, movie_path_claim(space, target_path))))
    items.sort(key=lambda item: (item.snapshot_id, item.object_id))
    frozen = {}
    if include_items:
        for row in rows:
            sid, obj = row["snapshot_id"], row["object_id"]
            file = by_snapshot[sid][obj]
            frozen[sid, obj] = FrozenFile(
                sid, obj, file.revision_id, row["fingerprint"], row["sha1_source"], row["outcome"],
                file.status, row["sha1"].lower() if file.status == "exact" else None, file.verified_size)
    report_digest = None
    if include_items:
        expected = sorted((sid, member.object_id)
                          for sid, (_, members) in trees.items() for member in members)
        if ([(item.snapshot_id, item.object_id) for item in items] != expected
                or any(item.disposition not in ("retain", "proposed") or not item.reason
                       for item in items)):
            raise ValueError("源成员处置不完整或重复")
        movies = [FrozenMovie(ref, t.source.object_id, _movie_candidates(t.source),
                              t.source.cut, t.source.transfer) for ref, t in selected]
        report_digest = _draft_digest(movies, proofs, trees, manifests, frozen, keys, items)
    return MovieDraftPreview(keys, tuple(items), report_digest, tuple(frozen.values()))
