"""手动绑定本地扫描。写操作使用 Store.write，清单查询使用 Store.read。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import re
import sqlite3
from typing import TypeVar

from .cloud_index import Item, identifier
from .cloud_scan import CoverageError, PAGE_SIZE, Page, _finish, enqueue, now_ms, page_hash, record_page
from .config import absolute_path
from .package_groups import GroupedMember, Member, group_tree
from .package_identity import (EpisodeComparison, HintCheck, MemberEvidence, MovieEvidence,
                               check_episode_hint, check_movie_hint, compare, compare_episodes)
from .package_scope import RootProof, package_position, require_scope
from .store import Store


BATCH_MS = 15 * 60 * 1000
MIN_FREE_BYTES = 256 * 1024 * 1024


def start(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
          auth_version: int, target_id: str, position_id: int | None = None, role: str = "package",
          page_budget: int = 100, object_budget: int = 10000,
          enabled: bool = False, admin: bool = False) -> int:
    """只接受有效一级包位置或显式指定的正式库整根。重复选择复用活动快照。"""
    root, grant = require_scope(db, root_id, proofs, auth_version=auth_version,
                                role=role, enabled=enabled, admin=admin)
    # 一批至少能容纳一个满页，避免恢复后同一页反复触发暂停。
    if (type(page_budget) is not int or not 1 <= page_budget <= 100
            or type(object_budget) is not int or not PAGE_SIZE <= object_budget <= 10000):
        raise ValueError("无效的扫描批次预算")
    target = identifier(target_id)
    if role == "library":
        if target != root.chain[-1] or position_id is not None:
            raise PermissionError("正式库快照仅允许整根")
        path = absolute_path(root.path)
    else:
        current, location = package_position(db, root, proofs, position_id)
        if current != target:
            raise PermissionError("资源包位置已失效")
        path = absolute_path(location)

    # 活动扫描唯一索引只覆盖扫描侧的当前目标，另从快照核对原根和目标。
    if db.execute("""
        SELECT 1 FROM cloud_scans c JOIN pkg_snapshot s ON s.scan_id=c.id
        JOIN pkg_scope g ON g.id=s.grant_id
        WHERE c.state IN ('queued','running') AND g.root_id=? AND s.target_id=?
            AND (c.root_id<>g.root_id OR c.target_id<>s.target_id)
        LIMIT 1
    """, (root_id, target)).fetchone():
        raise ValueError("目标已有其他活动扫描")

    active = db.execute("""
        SELECT s.id,s.grant_id,s.position_id,c.target_path FROM cloud_scans c
        LEFT JOIN pkg_snapshot s ON s.scan_id=c.id AND c.requested_at=s.started_at
            AND c.mode='rescan' AND s.target_id=c.target_id AND s.sealed_at IS NULL
        WHERE c.root_id=? AND c.target_id=? AND c.state IN ('queued','running')
    """, (root_id, target)).fetchone()
    if active:
        if (active["grant_id"] != grant["id"] or active["position_id"] != position_id
                or active["target_path"] != str(path)):
            raise ValueError("目标已有其他活动扫描")
        return active["id"]

    now = now_ms()
    scan = enqueue(db, root_id, target, "rescan", now)
    if role == "library":
        return db.execute("""
            INSERT INTO pkg_snapshot(grant_id,scan_id,target_id,started_at,digest_version,
                                     page_budget,object_budget)
            VALUES(?,?,?,?,1,?,?) RETURNING id
        """, (grant["id"], scan, target, now, page_budget, object_budget)).fetchone()[0]
    key = (root.scope_id, grant["account_generation"], target)
    db.execute("""
        INSERT INTO pkg_package(scope_id,account_generation,directory_id)
        VALUES(?,?,?) ON CONFLICT(scope_id,account_generation,directory_id) DO NOTHING
    """, key)
    return db.execute("""
        INSERT INTO pkg_snapshot(grant_id,scan_id,target_id,position_id,started_at,digest_version,
                                 page_budget,object_budget,package_id)
        SELECT ?,?,?,?,?,1,?,?,id FROM pkg_package
        WHERE scope_id=? AND account_generation=? AND directory_id=? RETURNING id
    """, (grant["id"], scan, target, position_id, now, page_budget, object_budget, *key)).fetchone()[0]


# 收页、暂停与封存使用同一绑定。正式库没有包位置，须直接核对当前授权根。
_BOUND_TARGET = """
    FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
    JOIN cloud_roots r ON r.id=g.root_id JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=r.id
    LEFT JOIN cloud_paths p ON p.id=s.position_id AND p.until IS NULL
    LEFT JOIN cloud_objects o ON o.id=p.object_id AND o.scope_id=r.scope_id AND o.kind='dir'
    LEFT JOIN cloud_memberships m ON m.object_id=o.id AND m.root_id=r.id
"""
_VALID_TARGET = """
    s.id=? AND g.id=? AND c.mode='rescan' AND c.target_id=s.target_id AND (
        (g.role='library' AND s.package_id IS NULL AND s.position_id IS NULL
         AND c.target_id=r.provider_id AND c.target_path=r.path)
        OR (g.role='package' AND s.package_id IS NOT NULL AND m.object_id IS NOT NULL
            AND p.parent_provider_id=r.provider_id AND o.provider_id=s.target_id AND c.target_path=p.path)
    )
"""

_ACTIVE_TARGET = _VALID_TARGET + " AND s.sealed_at IS NULL AND c.requested_at=s.started_at"


def set_paused(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
               auth_version: int, snapshot_id: int, paused: bool, role: str = "package",
               enabled: bool = False, admin: bool = False) -> None:
    """暂停和恢复都要求原授权、位置和任务仍有效。"""
    _, grant = require_scope(db, root_id, proofs, auth_version=auth_version,
                             role=role, enabled=enabled, admin=admin)
    if type(paused) is not bool or type(snapshot_id) is not int or not 0 < snapshot_id < 2**63:
        raise ValueError("无效的快照或暂停参数")
    now = now_ms()
    updated = db.execute(f"""
        UPDATE cloud_scans SET paused=?,updated_at=?
        WHERE state IN ('queued','running') AND id IN (
            SELECT s.scan_id {_BOUND_TARGET} WHERE {_ACTIVE_TARGET}
        )
        RETURNING id,problem
    """, (paused, now, snapshot_id, grant["id"])).fetchone()
    if not updated:
        raise PermissionError("资源包扫描已失效")

    # 普通暂停、重复恢复都不能刷新批次预算。
    if paused:
        return
    if updated["problem"] in ("package_page_budget", "package_object_budget", "package_time_budget"):
        db.execute("""UPDATE pkg_snapshot SET batch_pages=0,batch_objects=0,batch_started_at=?
                      WHERE id=?""", (now, snapshot_id))
    elif updated["problem"] not in ("package_disk_space", "package_clock_reversed"):
        return
    db.execute("UPDATE cloud_scans SET problem=NULL WHERE id=?", (updated["id"],))


def _check_page(db: sqlite3.Connection, job: sqlite3.Row, page: Page) -> bool:
    """暂停或完全相同的已提交页返回 False。冲突或跳页均终止本轮。"""
    try:
        account = identifier(page.verified_account)
    except ValueError as exc:
        raise CoverageError("provider_account_unverified") from exc
    if hashlib.sha256(f"u115:account:{account}".encode()).hexdigest() != job["account_fingerprint"]:
        raise CoverageError("provider_account_changed")
    if job["paused"]:
        db.execute("""UPDATE cloud_scans SET native_requests=native_requests+?,
                      request_count=request_count+1 WHERE id=?""", (page.native_calls, job["scan_id"]))
        return False

    receipt = page.native
    if (receipt is None or page.snapshot is not None or page.authoritative is not False
            or type(receipt.offset) is not int or not 0 <= receipt.offset < 2**63
            or type(receipt.total) is not int or not 0 <= receipt.total < 2**63
            or type(receipt.limit) is not int or receipt.limit != PAGE_SIZE
            or type(receipt.terminal) is not bool or type(page.expected) is not int
            or page.expected != receipt.total or len(page.items) > PAGE_SIZE):
        raise CoverageError("native_receipt_invalid")
    prior = db.execute("""
        SELECT * FROM cloud_native_pages WHERE scan_id=? AND directory_id=? AND page_offset=?
    """, (job["scan_id"], job["provider_id"], receipt.offset)).fetchone()
    if prior:
        if (receipt.total != prior["total"] or receipt.terminal != prior["terminal"]
                or receipt.limit != prior["page_limit"] or len(page.items) != prior["entry_count"]
                or page.next_cursor != (None if receipt.terminal else str(receipt.offset + len(page.items)))
                or page_hash(page) != prior["content_hash"]):
            raise CoverageError("package_page_conflict")
        return False
    if job["state"] != "queued" or receipt.offset != job["observed"]:
        raise CoverageError("package_page_gap")
    return True


def _page_job(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
              auth_version: int, snapshot_id: int, directory_id: str, role: str,
              enabled: bool, admin: bool) -> sqlite3.Row:
    _, grant = require_scope(db, root_id, proofs, auth_version=auth_version,
                             role=role, enabled=enabled, admin=admin)
    if type(snapshot_id) is not int or not 0 < snapshot_id < 2**63:
        raise ValueError("无效的快照")
    job = db.execute(f"""
        SELECT d.*,r.id,r.scope_id,r.scope_id AS native,c.paused,c.target_path,c.target_id,
               g.account_fingerprint,s.page_budget,s.object_budget,s.batch_pages,s.batch_objects,
               COALESCE(s.batch_started_at,s.started_at) AS batch_start
        {_BOUND_TARGET} JOIN cloud_scan_dirs d ON d.scan_id=c.id
        WHERE {_ACTIVE_TARGET} AND d.provider_id=?
          AND c.state IN ('queued','running')
    """, (snapshot_id, grant["id"], identifier(directory_id))).fetchone()
    if not job:
        raise PermissionError("资源包扫描或目录已失效")
    return job


def _check_directory(db: sqlite3.Connection, job: sqlite3.Row, snapshot_id: int) -> None:
    target = absolute_path(job["target_path"])
    # 子目录从已提交成员产生。其当前位置和每一级祖先都须仍与包内路径一致。
    directory = job["provider_id"]
    path = absolute_path(job["path"])
    while directory != job["target_id"]:
        parent = db.execute("""
            SELECT m.parent_provider_id FROM cloud_objects o
            JOIN pkg_member m ON m.object_id=o.id AND m.snapshot_id=?
            JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
            WHERE o.scope_id=? AND o.provider_id=? AND o.kind='dir'
              AND p.parent_provider_id=m.parent_provider_id AND p.path=?
              AND p.revision_id=m.revision_id
        """, (snapshot_id, job["scope_id"], directory, str(path))).fetchone()
        if not parent or path == target or not path.is_relative_to(target):
            raise CoverageError("package_directory_changed")
        directory, path = parent[0], path.parent
    if path != target:
        raise CoverageError("package_directory_changed")


def preflight(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
              auth_version: int, snapshot_id: int, directory_id: str, free_bytes: int | None,
              role: str = "package", enabled: bool = False, admin: bool = False) -> int | None:
    """取页前在写事务内检查。余量来自内部采样，返回允许的偏移或暂停时的 None。"""
    job = _page_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                    directory_id=directory_id, role=role, enabled=enabled, admin=admin)
    if job["paused"]:
        return None
    if job["state"] != "queued":
        raise CoverageError("package_page_gap")
    _check_directory(db, job, snapshot_id)
    offset = job["observed"]
    if job["cursor"] != (str(offset) if offset else None):
        raise CoverageError("package_page_gap")
    # 首次列目录未知总数，按满页预留。续页按已提交的总数预留。
    required = PAGE_SIZE
    if offset:
        if job["expected"] is None or job["expected"] <= offset:
            raise CoverageError("package_page_gap")
        required = min(required, job["expected"] - offset)
    now = now_ms()
    if now < job["batch_start"]:
        reason = "package_clock_reversed"
    elif type(free_bytes) is not int or free_bytes < MIN_FREE_BYTES:
        reason = "package_disk_space"
    elif now - job["batch_start"] >= BATCH_MS:
        reason = "package_time_budget"
    elif job["batch_pages"] >= job["page_budget"]:
        reason = "package_page_budget"
    elif job["batch_objects"] + required > job["object_budget"]:
        reason = "package_object_budget"
    else:
        return offset
    db.execute("UPDATE cloud_scans SET paused=1,problem=?,updated_at=? WHERE id=?",
               (reason, now, job["scan_id"]))
    return None


def accept_page(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                auth_version: int, snapshot_id: int, directory_id: str, page: Page,
                role: str = "package", enabled: bool = False, admin: bool = False) -> str:
    """仅接收服务端核验页。failed 表示本轮已失效，调用方需提交失败记录。"""
    job = _page_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                    directory_id=directory_id, role=role, enabled=enabled, admin=admin)
    if type(page.native_calls) is not int or not 0 <= page.native_calls < 2**63:
        raise ValueError("无效的调用次数")
    now = now_ms()
    target = absolute_path(job["target_path"])
    forbidden = {key for proof in proofs if proof.scope_id == job["scope_id"] for key in proof.chain}
    forbidden.add(job["target_id"])

    def freeze(item: Item, object_id: int, revision: int) -> None:
        path = absolute_path(item.path)
        if item.provider_id in forbidden or len(path.name) > 255:
            raise CoverageError("package_boundary")
        db.execute("""
            INSERT INTO pkg_member(snapshot_id,object_id,revision_id,parent_provider_id,
                                   name,relative_path,kind,size,modified) VALUES(?,?,?,?,?,?,?,?,?)
        """, (snapshot_id, object_id, revision, item.parent_id, path.name,
              str(path.relative_to(target)), item.kind, item.size, item.modified))

    db.execute("SAVEPOINT package_page")
    try:
        if not _check_page(db, job, page):
            return "paused" if job["paused"] else "replayed"
        # 仅新页消耗预算。整页放不下时只计入调用，保留目录游标和已提交成员。
        reason = None
        if job["batch_pages"] >= job["page_budget"]:
            reason = "package_page_budget"
        elif job["batch_objects"] + len(page.items) > job["object_budget"]:
            reason = "package_object_budget"
        if reason:
            db.execute("""UPDATE cloud_scans SET paused=1,problem=?,updated_at=?,
                          request_count=request_count+1,native_requests=native_requests+?
                          WHERE id=?""", (reason, now, page.native_calls, job["scan_id"]))
            return "paused"
        _check_directory(db, job, snapshot_id)
        record_page(db, job, page, now, member=freeze)
        db.execute("""UPDATE pkg_snapshot SET batch_pages=batch_pages+1,
                      batch_objects=batch_objects+? WHERE id=?""", (len(page.items), snapshot_id))
    except CoverageError as error:
        db.execute("ROLLBACK TO package_page")
        db.execute("""UPDATE cloud_scans SET state='failed',problem=?,failure_count=failure_count+1,
                      request_count=request_count+1,native_requests=native_requests+?,updated_at=?
                      WHERE id=?""", (error.code, page.native_calls, now, job["scan_id"]))
        if error.code in ("provider_account_changed", "provider_account_unverified"):
            db.execute("UPDATE cloud_scope_accounts SET invalidated=1 WHERE scope_id=?", (job["scope_id"],))
        return "failed"
    finally:
        db.execute("RELEASE package_page")
    db.execute("UPDATE cloud_scans SET state='running',request_count=request_count+1 WHERE id=?",
               (job["scan_id"],))
    return "accepted"


def _check_receipts(db: sqlite3.Connection, directory: sqlite3.Row) -> int:
    total = directory["observed"]
    if (directory["state"] != "complete" or directory["problem"] is not None
            or directory["cursor"] is not None or directory["expected"] != total
            or type(total) is not int or total < 0):
        raise CoverageError("package_directory_incomplete")
    offset = pages = 0
    terminal = False
    for page in db.execute("""
        SELECT * FROM cloud_native_pages WHERE scan_id=? AND directory_id=? ORDER BY page_offset
    """, (directory["scan_id"], directory["provider_id"])):
        count = min(PAGE_SIZE, total - offset)
        if (terminal or page["page_offset"] != offset or page["page_limit"] != PAGE_SIZE
                or page["total"] != total or page["entry_count"] != count
                or page["terminal"] != (offset + count == total)
                or not re.fullmatch("[0-9a-f]{64}", page["content_hash"])):
            raise CoverageError("package_receipt_invalid")
        offset += count
        pages += 1
        terminal = page["terminal"]
    if not terminal:
        raise CoverageError("package_terminal_missing")
    return pages


def _check_tree(db: sqlite3.Connection, job: sqlite3.Row) -> None:
    scan = job["scan_id"]
    directories = children = members = pages = 0
    found_target = False
    for directory in db.execute("SELECT * FROM cloud_scan_dirs WHERE scan_id=?", (scan,)):
        directories += 1
        parent = directory["provider_id"]
        if parent == job["target_id"]:
            found_target = directory["path"] == job["target_path"]
        pages += _check_receipts(db, directory)
        seen = files = known = unknown = 0
        # 每条边必须指向本轮成员，子目录路径严格增长，排除环和脱离包的子树。
        for row in db.execute("""
            SELECT m.kind,m.size FROM cloud_scan_entries e
            JOIN cloud_objects o ON o.scope_id=? AND o.provider_id=e.provider_id
            JOIN pkg_member m ON m.snapshot_id=? AND m.object_id=o.id AND m.kind=o.kind
            JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL AND p.revision_id=m.revision_id
            JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=o.id
            JOIN cloud_memberships b ON b.object_id=o.id AND b.root_id=?
            LEFT JOIN cloud_scan_dirs child ON child.scan_id=e.scan_id AND child.provider_id=e.provider_id
            WHERE e.scan_id=? AND e.directory_id=? AND e.provider_id<>?
              AND m.parent_provider_id=e.directory_id AND p.parent_provider_id=e.directory_id
              AND m.name=p.name AND p.path=?||'/'||m.name AND p.path=?||'/'||m.relative_path
              AND v.size IS m.size AND v.modified IS m.modified
              AND (m.kind='file' OR child.path=p.path)
        """, (job["scope_id"], job["id"], job["root_id"], scan, parent, job["target_id"],
              directory["path"], job["target_path"])):
            seen += 1
            if row["kind"] == "file":
                files += 1
                known += row["size"] or 0
                unknown += row["size"] is None
            else:
                children += 1
        if (seen != directory["observed"] or files != directory["files"]
                or str(known) != directory["bytes_known"] or unknown != directory["unknown_sizes"]):
            raise CoverageError("package_member_mismatch")
        members += seen
    # 每个成员只允许一个父 ID，同一目录内条目唯一，因此总数相等即可证明集合相等。
    if (not found_target or children + 1 != directories or pages > job["request_count"]
            or members != db.execute("SELECT count(*) FROM pkg_member WHERE snapshot_id=?", (job["id"],)).fetchone()[0]
            or members != db.execute("SELECT count(*) FROM cloud_scan_entries WHERE scan_id=?", (scan,)).fetchone()[0]):
        raise CoverageError("package_tree_mismatch")


# v1 封存摘要未包含 relative_path，异常路径不能作为成员移位的证据。
_INVALID_MEMBER_PATH = """
    typeof(m.relative_path)<>'text' OR m.relative_path=''
    OR instr('/'||m.relative_path||'/', '//')>0
    OR instr('/'||m.relative_path||'/', '/./')>0
    OR instr('/'||m.relative_path||'/', '/../')>0
    OR m.relative_path IS NOT CASE WHEN m.parent_provider_id=s.target_id THEN m.name
        ELSE (
            SELECT parent.relative_path||'/'||m.name
            FROM cloud_objects child
            JOIN cloud_objects directory ON directory.scope_id=child.scope_id
                AND directory.provider_id=m.parent_provider_id AND directory.kind='dir'
            JOIN pkg_member parent ON parent.snapshot_id=m.snapshot_id
                AND parent.object_id=directory.id AND parent.kind='dir'
            WHERE child.id=m.object_id
        ) END
"""


def _digest_v1(db: sqlite3.Connection, snapshot_id: int) -> str:
    """按来源对象 ID 的二进制文本序排列，修订用内容指纹，未知值为 JSON null。"""
    digest = hashlib.sha256(b"pt115:package:v1\n")
    for row in db.execute("""
        SELECT o.provider_id,m.parent_provider_id,m.name,m.kind,m.size,v.fingerprint,m.modified
        FROM pkg_member m JOIN cloud_objects o ON o.id=m.object_id
        JOIN cloud_revisions v ON v.id=m.revision_id
        WHERE m.snapshot_id=? ORDER BY o.provider_id COLLATE BINARY
    """, (snapshot_id,)):
        digest.update(json.dumps(tuple(row), separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _snapshot_job(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                  auth_version: int, snapshot_id: int, enabled: bool, admin: bool,
                  role: str = "package") -> sqlite3.Row:
    _, grant = require_scope(db, root_id, proofs, auth_version=auth_version,
                             role=role, enabled=enabled, admin=admin)
    if type(snapshot_id) is not int or not 0 < snapshot_id < 2**63:
        raise ValueError("无效的快照")
    job = db.execute(f"""
        SELECT s.*,c.requested_at,c.root_id,c.state,c.request_count,c.target_path,c.coverage_level,r.scope_id,g.account_generation,
               p.object_id AS target_object_id,p.parent_provider_id AS target_parent,p.name AS target_name
        {_BOUND_TARGET}
        WHERE {_VALID_TARGET} AND c.paused=0
          AND c.failure_count=0 AND c.problem IS NULL AND s.digest_version=1
    """, (snapshot_id, grant["id"])).fetchone()
    if not job:
        raise PermissionError("资源包扫描已失效或暂停")
    return job


def checked_manifest(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                     auth_version: int, snapshot_id: int, enabled: bool, admin: bool,
                     max_members: int) -> tuple[sqlite3.Row, int]:
    """调用方在同一读事务内读取成员，并核对关联行数。"""
    job = _snapshot_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                        enabled=enabled, admin=admin)
    return job, _checked_seal(db, job, max_members)


def released_manifest(db: sqlite3.Connection, plan_id: int, root_id: int, proofs: tuple[RootProof, ...], *,
                      auth_version: int, snapshot_id: int, enabled: bool, admin: bool,
                      max_members: int) -> tuple[sqlite3.Row, int]:
    """仅供已释放计划追溯原包位置。当前根授权仍须有效，不查询改名后的路径。"""
    root, grant = require_scope(db, root_id, proofs, auth_version=auth_version,
                                role="package", enabled=enabled, admin=admin)
    job = db.execute("""
        SELECT s.*,c.requested_at,g.scope_id,g.account_generation,c.state,c.coverage_level,c.target_path,
               p.object_id AS target_object_id,p.parent_provider_id AS target_parent,p.name AS target_name
        FROM pkg_plan h JOIN pkg_plan_source x ON x.plan_id=h.id
        JOIN pkg_snapshot s ON s.id=x.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id AND g.scope_id=h.scope_id
            AND g.account_generation=h.account_generation
        JOIN pkg_package k ON k.id=s.package_id AND k.scope_id=g.scope_id
            AND k.account_generation=g.account_generation AND k.directory_id=s.target_id
        JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=g.root_id AND c.target_id=s.target_id AND c.mode='rescan'
        JOIN cloud_paths p ON p.id=s.position_id AND p.path=c.target_path
        JOIN cloud_objects o ON o.id=p.object_id AND o.scope_id=g.scope_id
            AND o.provider_id=s.target_id AND o.kind='dir'
        JOIN cloud_revisions v ON v.id=p.revision_id AND v.object_id=o.id
        WHERE h.id=? AND h.released_at IS NOT NULL AND s.id=? AND g.id=?
          AND p.parent_provider_id=? AND c.paused=0 AND c.failure_count=0
          AND c.problem IS NULL AND s.digest_version=1
    """, (plan_id, snapshot_id, grant["id"], root.chain[-1])).fetchone()
    if not job:
        raise PermissionError("计划原包位置不可用")
    path = absolute_path(job["target_path"])
    if (str(path) != job["target_path"] or path.parent != absolute_path(root.path)
            or path.name != job["target_name"] or len(path.name) > 255):
        raise PermissionError("计划原包路径不符")
    return job, _checked_seal(db, job, max_members)


def _require_sealed_scan(job: sqlite3.Row) -> None:
    if (job["sealed_at"] is None or job["state"] != "complete" or job["coverage_level"] < 2
            or job["requested_at"] != job["started_at"]):
        raise CoverageError("package_scan_incomplete")


def _checked_seal(db: sqlite3.Connection, job: sqlite3.Row, max_members: int) -> int:
    _require_sealed_scan(job)
    if type(max_members) is not int or not 1 <= max_members <= 10000:
        raise ValueError("无效的归组成员上限")
    count, valid = verify_manifest(db, job["id"], job["digest"], max_members, raise_on_unbound=True)
    if not valid:
        raise CoverageError("package_digest_mismatch")
    return count


def verify_manifest(db: sqlite3.Connection, snapshot_id: int, digest: str, remaining: int,
                    *, limit_code: str = "package_group_limit", raise_on_unbound: bool = False) -> tuple[int, bool]:
    """已核对绑定和封存版本。即使摘要不符也要计入本次读取预算。"""
    # 先限制主键扫描，超限时不排序、不计算摘要，也不返回部分成员。
    # v1 内连接会跳过缺失记录，且同一指纹可属于不同对象。
    count, bound = db.execute("""
        SELECT count(*),count(v.id) FROM (
            SELECT snapshot_id,object_id,revision_id,kind,size,modified
            FROM pkg_member WHERE snapshot_id=? LIMIT ?
        ) m
        LEFT JOIN pkg_snapshot s ON s.id=m.snapshot_id
        LEFT JOIN pkg_scope g ON g.id=s.grant_id
        LEFT JOIN cloud_objects o ON o.id=m.object_id AND o.scope_id=g.scope_id AND o.kind=m.kind
        LEFT JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=o.id
            AND v.size IS m.size AND v.modified IS m.modified
    """, (snapshot_id, remaining + 1)).fetchone()
    if count > remaining:
        raise CoverageError(limit_code)
    if bound != count:
        if raise_on_unbound:
            raise CoverageError("package_member_mismatch")
        return count, False
    return count, _digest_v1(db, snapshot_id) == digest


def check_final_scan_version(db: sqlite3.Connection, stamp: tuple) -> None:
    """在专用只读连接释放末次授权快照后核对期间的并发提交。"""
    if stamp and (db.in_transaction or _scan_version(db) != stamp[0]):
        raise PermissionError("模拟计划依赖在授权复核期间已变化")


def _scan_version(db: sqlite3.Connection) -> int:
    # 单个索引命中、父目录或成员可独立变化，扫描编号无法覆盖这些提交。
    # SQLite 只提供整库版本，调用方须在版本变化时重新核验或拒绝。
    version = db.execute("PRAGMA main.data_version").fetchone()
    if version is None or type(version[0]) is not int:
        raise PermissionError("正式库索引版本无法核验")
    return version[0]


@contextmanager
def _review_snapshot(db: sqlite3.Connection) -> Iterator[None]:
    # 时间回调可能结束事务后立即 BEGIN，单查 in_transaction 不能确认仍是同一快照。
    if not db.in_transaction:
        raise PermissionError("模拟报告复核快照已丢失")
    db.execute("SAVEPOINT report_review")
    try:
        yield
    finally:
        try:
            db.execute("RELEASE report_review")
        except sqlite3.Error as exc:
            raise PermissionError("模拟报告复核快照已丢失") from exc


@contextmanager
def _package_read_guard(store: Store) -> Iterator[Callable[[], None]]:
    """覆盖业务读连接关闭及结果组装，期间发生独立提交时拒绝旧结果。"""
    with store.guard_session() as check_session, store.watch_changes() as observer:
        stamp = (_scan_version(observer),)

        def recheck() -> None:
            check_final_scan_version(observer, stamp)
            check_session()

        yield recheck
        recheck()


def group_snapshot(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                   auth_version: int, snapshot_id: int, enabled: bool = False,
                   admin: bool = False, max_members: int = 10000) -> tuple[GroupedMember, ...]:
    """复算指定封存清单，允许历史轮次。结果不证明当前有效性或转存完成。"""
    with _snapshot_groups(store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                          enabled=enabled, admin=admin, max_members=max_members) as rows:
        return rows


@contextmanager
def _snapshot_groups(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                     auth_version: int, snapshot_id: int, enabled: bool, admin: bool,
                     max_members: int) -> Iterator[tuple[GroupedMember, ...]]:
    with _package_read_guard(store):
        with store.read() as db, _review_snapshot(db):
            rows = manifest_groups(db, root_id, proofs, auth_version=auth_version,
                                   snapshot_id=snapshot_id, enabled=enabled, admin=admin,
                                   max_members=max_members)
        yield rows


def manifest_groups(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                    auth_version: int, snapshot_id: int, enabled: bool, admin: bool,
                    max_members: int) -> tuple[GroupedMember, ...]:
    job, count = checked_manifest(db, root_id, proofs, auth_version=auth_version,
                                  snapshot_id=snapshot_id, enabled=enabled, admin=admin,
                                  max_members=max_members)
    root, members = _tree_members(db, job, snapshot_id, count)
    return group_tree(root, members)


def _tree_members(db: sqlite3.Connection, job: sqlite3.Row, snapshot_id: int,
                  count: int) -> tuple[Member, tuple[Member, ...]]:
    """仅读取同一事务中已核验的封存清单。"""
    root = Member(snapshot_id, job["target_object_id"], job["target_parent"],
                  job["target_name"], "dir", job["target_id"])
    members = tuple(Member(*row) for row in db.execute(f"""
        SELECT m.snapshot_id,m.object_id,m.parent_provider_id,m.name,m.kind,o.provider_id
        FROM pkg_member m JOIN cloud_objects o ON o.id=m.object_id AND o.kind=m.kind
        JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=m.object_id
        JOIN pkg_snapshot s ON s.id=m.snapshot_id
        WHERE m.snapshot_id=? AND o.scope_id=? AND v.size IS m.size AND v.modified IS m.modified
          AND NOT ({_INVALID_MEMBER_PATH})
    """, (snapshot_id, job["scope_id"])))
    if len(members) != count:
        raise CoverageError("package_member_mismatch")
    return root, members


@dataclass(frozen=True)
class EpisodeReview:
    """每个冻结成员一行。非普通主视频保留归组依据，check 为空。"""

    row: GroupedMember
    evidence_count: int
    check: HintCheck | None


_Source = TypeVar("_Source", MemberEvidence, MovieEvidence)


def _index_sources(snapshot_id: int, eligible: set[int], sources: tuple[_Source, ...],
                   expected: type[_Source]) -> tuple[dict[int, int], dict[int, _Source]]:
    """先校验整批绑定，仅保留能唯一定位的证据供核对。"""
    counts: dict[int, int] = {}
    unique: dict[int, _Source] = {}
    for source in sources:
        if (not isinstance(source, expected)
                or type(source.snapshot_id) is not int or source.snapshot_id != snapshot_id
                or type(source.object_id) is not int or source.object_id not in eligible):
            raise ValueError("证据类型不符或超出当前快照主视频范围")
        key = source.object_id
        counts[key] = counts.get(key, 0) + 1
        if counts[key] == 1:
            unique[key] = source
        else:
            unique.pop(key, None)
    return counts, unique


@dataclass(frozen=True)
class MovieReview:
    """每个成员独立保留归组、证据数量和实际核对的唯一来源。"""

    row: GroupedMember
    evidence_count: int
    source: MovieEvidence | None
    check: HintCheck | None


def review_snapshot_movies(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                           auth_version: int, snapshot_id: int, sources: tuple[MovieEvidence, ...],
                           enabled: bool = False, admin: bool = False,
                           max_members: int = 10000) -> tuple[MovieReview, ...]:
    """只核对无季集疑点的普通主视频，标记一致不能证明母版相同。"""
    with _snapshot_movie_reviews(
            store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
            sources=sources, enabled=enabled, admin=admin, max_members=max_members) as members:
        return members


@contextmanager
def _snapshot_movie_reviews(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                            auth_version: int, snapshot_id: int, sources: tuple[MovieEvidence, ...],
                            enabled: bool, admin: bool,
                            max_members: int) -> Iterator[tuple[MovieReview, ...]]:
    with _snapshot_groups(store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                          enabled=enabled, admin=admin, max_members=max_members) as rows:
        yield _review_movies(rows, snapshot_id, sources)


def _review_movies(rows: tuple[GroupedMember, ...], snapshot_id: int,
                   sources: tuple[MovieEvidence, ...]) -> tuple[MovieReview, ...]:
    eligible = {row.assignment.member.object_id for row in rows if row.movie_version_hint is not None}
    counts, evidence = _index_sources(snapshot_id, eligible, sources, MovieEvidence)
    result = []
    for row in rows:
        key = row.assignment.member.object_id
        count = counts.get(key, 0)
        source = evidence.get(key)
        check = None
        if source is not None:
            check = check_movie_hint(row, source)
        elif key in eligible:
            reason = "evidence_duplicate" if count else "evidence_missing"
            check = HintCheck("review", (reason,))
        result.append(MovieReview(row, count, source, check))
    return tuple(result)


@dataclass(frozen=True)
class MovieVersion:
    cut: str
    transfer: str
    object_ids: tuple[int, ...]


@dataclass(frozen=True)
class MovieWork:
    work_key: tuple[str, str, str] = field(repr=False)
    object_ids: tuple[int, ...]
    versions: tuple[MovieVersion, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class MovieReport:
    snapshot_id: int
    members: tuple[MovieReview, ...]
    works: tuple[MovieWork, ...]


def compare_snapshot_movies(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                            auth_version: int, snapshot_id: int, sources: tuple[MovieEvidence, ...],
                            enabled: bool = False, admin: bool = False,
                            max_members: int = 10000) -> MovieReport:
    """按作品列出核对一致的版本标记分布。相同标记不证明母版或内容相同。"""
    with _snapshot_movie_reviews(
            store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
            sources=sources, enabled=enabled, admin=admin, max_members=max_members) as members:
        return _movie_report(snapshot_id, members)


def _movie_report(snapshot_id: int, members: tuple[MovieReview, ...]) -> MovieReport:
    index: dict[tuple[str, str, str], list[MovieEvidence]] = {}
    for member in members:
        source = member.source
        if source is None or member.check is None or member.check.status != "consistent":
            continue
        key = compare(source.candidates).work_key
        if key is not None:
            index.setdefault(key, []).append(source)

    works = []
    for key, items in sorted(index.items()):
        # 在拆分不同剪辑之前核对整部作品，避免缺年份的文件桥接冲突年份。
        identity = compare(tuple(candidate for item in items for candidate in item.candidates))
        groups: dict[tuple[str, str], list[int]] = {}
        if identity.work_key == key:
            for item in items:
                assert item.cut is not None and item.transfer is not None
                groups.setdefault((item.cut, item.transfer), []).append(item.object_id)
        versions = tuple(MovieVersion(cut, transfer, tuple(sorted(ids)))
                         for (cut, transfer), ids in sorted(groups.items()))
        works.append(MovieWork(key, tuple(sorted(item.object_id for item in items)),
                               versions, identity.reasons))
    return MovieReport(snapshot_id, members, tuple(works))


def review_snapshot_episodes(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                             auth_version: int, snapshot_id: int, sources: tuple[MemberEvidence, ...],
                             enabled: bool = False, admin: bool = False,
                             max_members: int = 10000) -> tuple[EpisodeReview, ...]:
    """只接受同实例、同快照的普通主视频证据。重复项不按顺序择一。"""
    with _snapshot_groups(store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                          enabled=enabled, admin=admin, max_members=max_members) as rows:
        return _review_episodes(rows, snapshot_id, sources)


def _review_episodes(rows: tuple[GroupedMember, ...], snapshot_id: int,
                     sources: tuple[MemberEvidence, ...]) -> tuple[EpisodeReview, ...]:
    eligible = {row.assignment.member.object_id for row in rows
                if row.assignment.status == "primary" and row.review is None}
    counts, evidence = _index_sources(snapshot_id, eligible, sources, MemberEvidence)
    result = []
    for row in rows:
        key = row.assignment.member.object_id
        count = counts.get(key, 0)
        check = None
        if key in eligible:
            if count == 1:
                check = check_episode_hint(row, evidence[key])
            else:
                reason = "evidence_duplicate" if count else "evidence_missing"
                check = HintCheck("review", (reason,))
        result.append(EpisodeReview(row, count, check))
    return tuple(result)


@dataclass(frozen=True)
class EpisodePair:
    left_id: int
    right_id: int
    comparison: EpisodeComparison


@dataclass(frozen=True)
class EpisodeReport:
    snapshot_id: int
    members: tuple[EpisodeReview, ...]
    pairs: tuple[EpisodePair, ...]


def compare_snapshot_episodes(store: Store, root_id: int, proofs: tuple[RootProof, ...], *,
                              auth_version: int, snapshot_id: int, sources: tuple[MemberEvidence, ...],
                              enabled: bool = False, admin: bool = False,
                              max_members: int = 10000, max_pairs: int = 10000) -> EpisodeReport:
    """仅列同剧、同编号体系、同季的直接重叠候选。集号相同不证明内容相同。"""
    with _snapshot_groups(store, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                          enabled=enabled, admin=admin, max_members=max_members) as rows:
        members = _review_episodes(rows, snapshot_id, sources)
        return _episode_report(snapshot_id, members, sources, max_pairs)


def _episode_report(snapshot_id: int, members: tuple[EpisodeReview, ...],
                    sources: tuple[MemberEvidence, ...], max_pairs: int) -> EpisodeReport:
    if type(max_pairs) is not int or not 1 <= max_pairs <= 10000:
        raise ValueError("无效的剧集比较对数上限")

    # 只有单份且编号解释唯一的证据能进入索引。多个相同解释已由核对步骤验证。
    evidence = {source.object_id: source.evidence for source in sources}
    index: dict[tuple, list[int]] = {}
    pairs = []
    for member in members:
        if member.check is None or member.check.status != "consistent":
            continue
        current = member.row.assignment.member.object_id
        item = evidence[current]
        work = compare(item.candidates).work_key
        numbers = item.alternatives[0]
        previous = set()
        for episode in numbers.episodes:
            bucket = index.setdefault((work, numbers.group, numbers.season, episode), [])
            previous.update(bucket)
            bucket.append(current)
        if len(pairs) + len(previous) > max_pairs:
            raise CoverageError("package_episode_pair_limit")
        for other in sorted(previous):
            # 再核对双方年份等身份冲突，不沿重叠关系传递归组。
            pairs.append(EpisodePair(other, current, compare_episodes(evidence[other], item)))
    return EpisodeReport(snapshot_id, members, tuple(pairs))


def seal(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
         auth_version: int, snapshot_id: int, role: str = "package", enabled: bool = False, admin: bool = False) -> str:
    """在 Store.write 中封存完整遍历。缺证抛出 CoverageError，保留原检查点。"""
    job = _snapshot_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                        role=role, enabled=enabled, admin=admin)
    if job["sealed_at"] is not None:
        _require_sealed_scan(job)
        return job["digest"]
    if (job["state"] != "running" or job["coverage_level"] != 1
            or job["requested_at"] != job["started_at"]):
        raise CoverageError("package_scan_incomplete")
    _check_tree(db, job)
    digest = _digest_v1(db, snapshot_id)
    now = now_ms()
    _finish(db, job["scan_id"], now, package_digest=digest)
    db.execute("UPDATE pkg_snapshot SET sealed_at=?,digest=? WHERE id=?", (now, digest, snapshot_id))
    return digest


@dataclass(frozen=True)
class StabilityWindow:
    first_id: int
    latest_id: int
    observations: int
    elapsed_ms: int
    required_ms: int

    @property
    def candidate(self) -> bool:
        return self.observations >= 2 and self.elapsed_ms >= self.required_ms


def stability(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
              auth_version: int, snapshot_id: int, enabled: bool = False, admin: bool = False,
              quiet_ms: int = 30 * 60 * 1000) -> StabilityWindow:
    """只读复算最新包清单的连续观察窗口。候选资格不证明转存完成。"""
    job = _snapshot_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                        enabled=enabled, admin=admin)
    if type(quiet_ms) is not int or not 0 < quiet_ms < 2**63:
        raise ValueError("无效的静默时间")

    # 必须保留失败和未封存轮次。按快照序号回溯，不能像差异查询一样跳过缺口。
    history = db.execute("""
        SELECT s.id,s.started_at,s.sealed_at,s.digest_version,s.digest,s.package_id,s.position_id,
               c.state,c.coverage_level,c.failure_count,c.problem,c.paused,c.root_id,c.target_id,c.target_path
        FROM pkg_snapshot s LEFT JOIN cloud_scans c ON c.id=s.scan_id
          AND c.requested_at=s.started_at AND c.mode='rescan'
        WHERE s.grant_id=:grant_id AND s.target_id=:target_id
        ORDER BY s.id DESC
    """, dict(job))
    count = elapsed = 0
    first = snapshot_id
    boundary = None
    for row in history:
        if not count and row["id"] != snapshot_id:
            raise CoverageError("package_snapshot_superseded")
        if (row["sealed_at"] is None or row["state"] != "complete"
                or row["coverage_level"] < 2 or row["failure_count"] or row["paused"]
                or row["problem"] is not None
                or any(row[k] != job[k] for k in ("package_id", "position_id", "root_id",
                                                  "target_id", "target_path", "digest_version", "digest"))
                or (boundary is not None and row["sealed_at"] > boundary)):
            break
        if count:
            # 不计入首末两次扫描本身的耗时，也不使用查询时的系统时间。
            elapsed = job["started_at"] - row["sealed_at"]
        first = row["id"]
        boundary = row["started_at"]
        count += 1
    if not count:
        raise CoverageError("package_scan_incomplete")
    return StabilityWindow(first, snapshot_id, count, elapsed, quiet_ms)


@dataclass(frozen=True)
class MemberChange:
    object_id: int
    change: str
    previous_path: str | None
    current_path: str | None


@dataclass(frozen=True)
class DifferencePage:
    previous_id: int | None
    changes: tuple[MemberChange, ...]
    next_after: int | None


def differences(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                auth_version: int, snapshot_id: int, enabled: bool = False, admin: bool = False,
                after: int = 0, limit: int = 200, max_members: int | None = None) -> DifferencePage:
    """在 Store.read 内对照上次同范围完整清单。未再看到不表示已删除。"""
    job = _snapshot_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                        enabled=enabled, admin=admin)
    if (type(after) is not int or not 0 <= after < 2**63
            or type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError("无效的差异分页参数")
    # 未指定预算时沿用清单入口的每轮上限，首轮也要核对封存摘要。
    if max_members is None:
        max_members = 10000
    _checked_seal(db, job, max_members)

    # 同一目标不能同时扫描。用快照序号区分同毫秒封存的轮次。
    # 先选最近封存，再核验扫描，避免错绑时退回更早的基准。
    previous = db.execute("""
        SELECT s.id FROM pkg_snapshot s
        WHERE s.grant_id=:grant_id AND s.target_id=:target_id AND s.package_id=:package_id
          AND s.position_id=:position_id AND s.digest_version=:digest_version
          AND s.id<:id AND s.sealed_at IS NOT NULL
        ORDER BY s.id DESC LIMIT 1
    """, dict(job)).fetchone()
    if previous is not None:
        checked_manifest(db, root_id, proofs, auth_version=auth_version, snapshot_id=previous[0],
                         enabled=enabled, admin=admin, max_members=max_members)

    # v1 只记录修订指纹，不绑定修订所属对象，也不覆盖相对路径。
    # 父目录可能不在本页，首轮也须检查当前清单。
    old_id = previous[0] if previous is not None else snapshot_id
    invalid = db.execute(f"""
        SELECT CASE WHEN v.id IS NULL THEN 'package_member_mismatch'
                    ELSE 'package_digest_mismatch' END
        FROM pkg_member m JOIN pkg_snapshot s ON s.id=m.snapshot_id
        LEFT JOIN cloud_objects o ON o.id=m.object_id AND o.scope_id=? AND o.kind=m.kind
        LEFT JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=o.id
            AND v.size IS m.size AND v.modified IS m.modified
        WHERE m.snapshot_id IN (?,?) AND (v.id IS NULL OR ({_INVALID_MEMBER_PATH}))
        LIMIT 1
    """, (job["scope_id"], old_id, snapshot_id)).fetchone()
    if invalid:
        raise CoverageError(invalid[0])
    if previous is None:
        return DifferencePage(None, (), None)

    # 两侧按成员主键翻页。相同对象的修订指纹唯一，IS NOT 保留未知值差异。
    rows = db.execute("""
        SELECT n.object_id,CASE WHEN p.object_id IS NULL THEN 'added' ELSE 'changed' END,
               p.relative_path,n.relative_path
        FROM pkg_member n LEFT JOIN pkg_member p
          ON p.snapshot_id=:old AND p.object_id=n.object_id
        WHERE n.snapshot_id=:new AND n.object_id>:after AND (
            p.object_id IS NULL OR p.revision_id<>n.revision_id
            OR p.parent_provider_id<>n.parent_provider_id OR p.name<>n.name
            OR p.kind<>n.kind OR p.size IS NOT n.size OR p.modified IS NOT n.modified)
        UNION ALL
        SELECT p.object_id,'not_seen',p.relative_path,NULL FROM pkg_member p
        WHERE p.snapshot_id=:old AND p.object_id>:after AND NOT EXISTS (
            SELECT 1 FROM pkg_member n WHERE n.snapshot_id=:new AND n.object_id=p.object_id)
        ORDER BY 1 LIMIT :count
    """, dict(old=previous[0], new=snapshot_id, after=after, count=limit + 1)).fetchall()
    changes = tuple(MemberChange(*row) for row in rows[:limit])
    return DifferencePage(previous[0], changes, changes[-1].object_id if len(rows) > limit else None)


@dataclass(frozen=True)
class Completion:
    version: int = 0
    declared: bool = False
    actor_id: int | None = None
    recorded_at: int | None = None


def completion(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
               auth_version: int, snapshot_id: int, enabled: bool = False,
               admin: bool = False) -> Completion:
    """只读当前快照的手动声明。新一轮开始即停用旧证据，即使新一轮失败。"""
    job = _snapshot_job(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                        enabled=enabled, admin=admin)
    _require_sealed_scan(job)
    if db.execute("""SELECT 1 FROM pkg_snapshot
                     WHERE grant_id=:grant_id AND target_id=:target_id AND id>:id LIMIT 1""",
                  dict(job)).fetchone():
        raise CoverageError("package_snapshot_superseded")
    event = db.execute("""SELECT version,declared,actor_id,recorded_at FROM pkg_completion
                          WHERE snapshot_id=? ORDER BY version DESC LIMIT 1""", (snapshot_id,)).fetchone()
    if event is None:
        return Completion()
    return Completion(event["version"], bool(event["declared"]), event["actor_id"], event["recorded_at"])


def record_completion(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                      auth_version: int, snapshot_id: int, expected_version: int, declared: bool,
                      actor_id: int, enabled: bool = False, admin: bool = False) -> Completion:
    """在 Store.write 中追加声明或撤销。actor_id 和 admin 只能由服务端鉴权提供。"""
    current = completion(db, root_id, proofs, auth_version=auth_version, snapshot_id=snapshot_id,
                         enabled=enabled, admin=admin)
    if type(actor_id) is not int or not 0 < actor_id < 2**63:
        raise PermissionError("缺少管理员身份")
    if (type(expected_version) is not int or not 0 <= expected_version < 2**63 - 1
            or type(declared) is not bool):
        raise ValueError("无效的转存声明")
    # 只接受最新一次操作的原样重试。撤销后重放旧声明不能重新生效。
    if (current.version == expected_version + 1 and current.actor_id == actor_id
            and current.declared == declared):
        return current
    if current.version != expected_version or current.declared == declared:
        raise ValueError("转存声明版本或状态冲突")
    event = Completion(current.version + 1, declared, actor_id, now_ms())
    db.execute("""INSERT INTO pkg_completion(snapshot_id,version,declared,source,actor_id,recorded_at)
                  VALUES(?,?,?,'manual_admin',?,?)""",
               (snapshot_id, event.version, declared, actor_id, event.recorded_at))
    return event
