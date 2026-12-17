"""手动预览本地索引。授权证据仅由服务端提供，不接受客户端提交的父链。"""

from dataclasses import dataclass, replace
import sqlite3

from .cloud_index import Root, identifier
from .config import absolute_path
from .package_root_source import PackageRootSource, ProofWindow
from .package_scope import RootProof, package_position, require_scope


@dataclass(frozen=True)
class Entry:
    provider_id: str
    name: str
    position_id: int
    last_seen: int


@dataclass(frozen=True)
class Preview:
    """仅表示当前索引中可见的条目，不推断完整性或转存状态。"""

    directories: tuple[Entry, ...]
    loose_files: tuple[Entry, ...]
    next_after: int | None


def discover(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
             auth_version: int | None = None, enabled: bool = False, admin: bool = False,
             after: int = 0, limit: int = 200, position_id: int | None = None) -> Preview:
    """在同一个 Store.read 事务内复核授权和读取一页。每次翻页重新授权。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包预览不可用")
    if (type(root_id) is not int or type(after) is not int or not 0 <= after < 2**63
            or type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError("无效根或分页参数")
    root, _ = require_scope(db, root_id, proofs, auth_version=auth_version,
                            role="package", enabled=enabled, admin=admin)
    parent, location = (root.chain[-1], root.path) if position_id is None else package_position(
        db, root, proofs, position_id)
    rows = db.execute("""
        SELECT m.object_id,m.last_seen,o.provider_id,o.kind,p.id AS position_id,p.path,p.name
        FROM cloud_memberships m
        JOIN cloud_objects o ON o.id=m.object_id AND o.scope_id=?
        JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        WHERE m.root_id=? AND m.object_id>? AND p.parent_provider_id=?
        ORDER BY m.object_id LIMIT ?
    """, (root.scope_id, root_id, after, parent, limit + 1)).fetchall()
    directories, loose = [], []
    for row in rows[:limit]:
        path = absolute_path(row["path"])
        if (str(path) != row["path"] or path.parent != absolute_path(location)
                or row["provider_id"] == parent
                or path.name != row["name"] or len(path.name) > 255
                or any(row["provider_id"] in p.chain for p in proofs if p.scope_id == root.scope_id)):
            raise PermissionError("索引位置与授权范围冲突")
        group = directories if row["kind"] == "dir" else loose
        group.append(Entry(identifier(row["provider_id"]), path.name, row["position_id"], row["last_seen"]))
    return Preview(tuple(directories), tuple(loose), rows[limit - 1]["object_id"] if len(rows) > limit else None)


def _configured_scope(db: sqlite3.Connection, source: PackageRootSource, root_id: int,
                      roots: tuple[Root, ...], enabled: bool, admin: bool,
                      window: ProofWindow | None = None) -> tuple[tuple[RootProof, ...], int]:
    proofs, version = source.resolve(db, root_id, enabled=enabled, admin=admin, window=window)
    check_configured_roots(roots, proofs)
    return proofs, version


def check_configured_roots(roots: tuple[Root, ...], proofs: tuple[RootProof, ...]) -> None:
    # 配置与索引可能处在不同的刷新阶段。仅比较已验证的根，不用路径生成父链。
    configured = {(r.storage, r.provider_id, r.path, r.role) for r in roots}
    verified = {(p.storage, p.chain[-1], p.path, p.role) for p in proofs}
    if len(configured) != len(roots) or len(verified) != len(proofs) or configured != verified:
        raise PermissionError("增强根配置已变化")


def root_overview(db: sqlite3.Connection, source: PackageRootSource, *, roots: tuple[Root, ...],
                  enabled: bool = False, admin: bool = False,
                  window: ProofWindow | None = None) -> tuple[dict, dict[int, int]]:
    """只查已授权包根自身的最近扫描，子目录扫描不能代表整根。"""
    if enabled is not True or admin is not True:
        raise PermissionError("资源包范围不可用")
    versions = {}
    items = []
    for (root_id,) in db.execute("""
        SELECT root_id FROM pkg_scope WHERE role='package' AND revoked_at IS NULL ORDER BY root_id
    """):
        # 被排除的候选根不能改变可见根的共同期限。
        candidate = replace(window) if window is not None else ProofWindow()
        try:
            proofs, version = _configured_scope(db, source, root_id, roots, enabled, admin, candidate)
        except PermissionError:
            continue
        if window is not None:
            window.start, window.end = candidate.start, candidate.end
        root = next(p for p in proofs if p.root_id == root_id)
        scan = db.execute("""
            SELECT state,coverage_level,native_requests,problem,paused,failure_count
            FROM cloud_scans WHERE root_id=? AND target_id=? AND target_path=?
            ORDER BY id DESC LIMIT 1
        """, (root_id, root.chain[-1], root.path)).fetchone()
        level, estimate = 0, None
        if (scan and scan["state"] == "complete" and scan["problem"] is None
                and not scan["paused"] and not scan["failure_count"]):
            level = scan["coverage_level"]
            if type(level) is not int or level not in range(4):
                raise ValueError("覆盖等级无效")
            calls = scan["native_requests"]
            if level >= 2 and type(calls) is int and 0 < calls < 2**53:
                estimate = calls
        versions[root_id] = version
        items.append({"root_id": str(root_id), "coverage_level": level, "estimated_calls": estimate})
    if not versions:
        raise PermissionError("无可用资源包根")
    return {"items": items}, versions


def preview_page(db: sqlite3.Connection, source: PackageRootSource, root_id: int,
                 cursor: str, limit: int, *, position_id: int | None = None, roots: tuple[Root, ...],
                 enabled: bool = False, admin: bool = False,
                 window: ProofWindow | None = None) -> tuple[dict, int]:
    """每页在同一读事务内复核范围。只返回本地位置和观察时间，避免暴露原始名称。"""
    proofs, version = _configured_scope(db, source, root_id, roots, enabled, admin, window)
    if type(cursor) is not str or len(cursor) > 79 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("无效分页参数")
    after = 0
    if cursor:
        parts = cursor.split(".")
        if len(parts) != (3 if position_id is None else 4) or any(not p.isascii() or not p.isdecimal() or p.startswith("0") for p in parts):
            raise ValueError("无效游标")
        target, revision, *selection, after = map(int, parts)
        if selection and selection != [position_id]:
            raise PermissionError("所选资源包已变化")
        if (target, revision) != (root_id, version):
            raise PermissionError("授权范围已变更")
    page = discover(db, root_id, proofs, auth_version=version, enabled=enabled,
                    admin=admin, after=after, limit=limit, position_id=position_id)

    def summaries(entries: tuple[Entry, ...]) -> list[dict]:
        # SQLite 的 INTEGER 列仍可存放文本或 BLOB。只发布前端 Date 可表示的毫秒值。
        if any(type(item.last_seen) is not int or abs(item.last_seen) > 8_640_000_000_000_000
               for item in entries):
            raise ValueError("索引观察时间无效")
        return [{"position_id": str(item.position_id), "last_seen": item.last_seen} for item in entries]

    prefix = f"{root_id}.{version}" + ("" if position_id is None else f".{position_id}")
    result = {"directories": summaries(page.directories), "loose_files": summaries(page.loose_files),
              "next_cursor": f"{prefix}.{page.next_after}" if page.next_after is not None else None}
    return result, version
