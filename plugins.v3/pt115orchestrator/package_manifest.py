"""管理员封存清单只读投影。"""

import hashlib
import json
import sqlite3

from .cloud_index import Root
from .package_plan import (MISSING_FILE_SQL, check_final_scan_version, check_summary_state, summary_scan_stamp,
                           snapshot_summary, summary_evidence_stamp, summary_plan_stamp)
from .package_plan import _review_snapshot as review_snapshot
from .package_discovery import _configured_scope
from .package_root_source import PackageRootSource, ProofWindow
from .package_scope import RootProof, package_position, require_scope
from . import package_snapshot


# 用分隔符绑定筛选，保留原游标和五个 SQLite 整数的 99 字符上限。
_STATUS_MARK = {"": ".", "primary": "p", "separate": "s", "protected": "r",
                "matched": "m", "unmatched": "u", "ambiguous": "a"}


_DECISION_MARK = {"all": "t", "proposed": "i", "retain": "k", "missing": "e"}


# 处置游标在原 119 字符之外增加 64 位十六进制指纹和一个分隔符。
_PLAN_MARK = {("unreleased", "held"): ".", ("expired", "expired_held"): "h",
              ("expired", "released"): "x", ("withdrawn", "released"): "w",
              ("invalidated", "released"): "v"}


def latest_snapshot(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...],
                    version: int, position_id: int | None, *, enabled: bool, admin: bool) -> int | None:
    root, grant = require_scope(db, root_id, proofs, role="package", auth_version=version,
                                enabled=enabled, admin=admin)
    target, _ = package_position(db, root, proofs, position_id)
    latest = db.execute("""
        SELECT id FROM pkg_snapshot WHERE grant_id=? AND position_id=? AND target_id=?
        AND sealed_at IS NOT NULL ORDER BY id DESC LIMIT 1
    """, (grant["id"], position_id, target)).fetchone()
    return latest[0] if latest else None


def manifest_page(db: sqlite3.Connection, source: PackageRootSource, root_id: int,
                  cursor: str, limit: int, *, position_id: int | None, roots: tuple[Root, ...],
                  group_status: str = "", changes: bool = False, disposition: str = "",
                  enabled: bool = False, admin: bool = False,
                  window: ProofWindow | None = None) -> tuple[dict, int]:
    """只读当前授权与位置的最近封存轮次。整树归组后分页，不以旧轮次掩盖损坏。"""
    proofs, version = _configured_scope(db, source, root_id, roots, enabled, admin, window=window)
    sid = latest_snapshot(db, root_id, proofs, version, position_id, enabled=enabled, admin=admin)
    if type(limit) is not int or not 1 <= limit <= 100 or type(cursor) is not str or len(cursor) > (184 if disposition else 119 if changes else 164):
        raise ValueError("无效清单分页")
    if type(group_status) is not str or group_status not in _STATUS_MARK or (changes and group_status):
        raise ValueError("无效归组状态")
    if disposition and (changes or group_status or disposition not in _DECISION_MARK):
        raise ValueError("无效模拟处置筛选")
    if sid is None:
        if cursor or disposition:
            raise PermissionError("封存轮次已失效")
        return {**({"previous": None} if changes else {}), "snapshot": None, "items": [], "next_cursor": None}, version
    prefix = f"{root_id}.{version}.{position_id}.{sid}" + ("d" if changes else _STATUS_MARK[group_status])
    summary = None if changes else snapshot_summary(
        db, sid, proofs, enabled=enabled, admin=admin,
        observe_ms=window.observe_plan_ms if window is not None else None)
    if disposition and not summary:
        raise PermissionError("无可核验的模拟计划")
    evidence = None
    if summary:
        mark = _PLAN_MARK.get((summary["state"], summary["claim_status"]))
        if not mark:
            raise PermissionError("模拟计划状态不可核验")
        # 在本次已核验的读快照内生成，续页始终按服务端记录重新计算。
        record = db.execute("SELECT input_hash,report_version,report_digest FROM pkg_plan WHERE id=?",
                            (int(summary["id"]),)).fetchone()
        if record is None or None in tuple(record):
            raise PermissionError("模拟计划证据缺失")
        evidence = tuple(record)
        if disposition:
            if summary.get("library_scan_changed"):
                evidence = (*evidence, "library_scan_changed")
            prefix = f"{root_id}.{version}.{position_id}.{sid}{_DECISION_MARK[disposition]}{summary['id']}{mark}"
        else:
            # 普通分组前缀不含计划编号及状态，连同展示计数一起绑定。
            evidence = (*evidence, summary)
    if not changes and not disposition:
        # 绑定整树展示结果，避免规则重载后跨页混用不同归组。
        groups = package_snapshot.manifest_groups(db, root_id, proofs, auth_version=version, snapshot_id=sid,
                                 enabled=enabled, admin=admin, max_members=10000)
        entries = []
        for group in sorted(groups, key=lambda g: g.assignment.member.object_id):
            entry = group.assignment
            status = "protected" if group.review else entry.status
            anchor = (group.review.anchor_id if group.review else
                      entry.candidates[0] if entry.status == "matched" else None)
            entries.append((entry.member.object_id, group.role, status, anchor))
        evidence = (evidence, entries)
    if evidence is not None:
        prefix += hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest() + "."
    previous = None
    after = 0
    if cursor:
        if not cursor.startswith(prefix):
            raise PermissionError("封存轮次已变化")
        value = cursor[len(prefix):]
        if changes:
            previous, _, value = value.partition(".")
        if not value.isascii() or not value.isdecimal() or value.startswith("0") or int(value) >= 2**63:
            raise ValueError("无效清单游标")
        after = int(value)
    if changes:
        page = package_snapshot.differences(
            db, root_id, proofs, auth_version=version, snapshot_id=sid, enabled=enabled,
            admin=admin, after=after, limit=limit, max_members=10000)
        old = str(page.previous_id) if page.previous_id is not None else None
        if cursor and previous != old:
            raise PermissionError("对照轮次已变化")
        return {"snapshot": str(sid), "previous": old,
                "items": [{"id": str(row.object_id), "change": row.change} for row in page.changes],
                "next_cursor": f"{prefix}{old}.{page.next_after}" if page.next_after else None}, version
    if disposition:
        decisions = db.execute(f"""
            SELECT d.object_id,d.role,d.disposition,d.reason,
                   CASE WHEN d.role='directory' THEN 'not_applicable'
                        ELSE coalesce(f.status,'unavailable') END
            FROM pkg_decision d LEFT JOIN pkg_file_evidence f
              USING(plan_id,snapshot_id,object_id)
            WHERE d.plan_id=? AND d.snapshot_id=? AND d.object_id>?
              AND CASE ?
                    WHEN 'all' THEN 1
                    WHEN 'missing' THEN {MISSING_FILE_SQL}
                    ELSE d.disposition=?
                  END
            ORDER BY d.object_id LIMIT ?
        """, (int(summary["id"]), sid, after, disposition, disposition, limit + 1)).fetchall()
        items = [{"id": str(obj), "role": role, "disposition": action,
                  "reason": reason, "evidence": evidence}
                 for obj, role, action, reason, evidence in decisions[:limit]]
        return {"snapshot": str(sid), "summary": summary, "items": items,
                "next_cursor": prefix + items[-1]["id"] if len(decisions) > limit else None}, version
    rows = []
    next_cursor = None
    for object_id, role, status, anchor in entries:
        if object_id <= after:
            continue
        if group_status and group_status != status:
            continue
        if len(rows) == limit:
            next_cursor = prefix + rows[-1]["id"]
            break
        rows.append({"id": str(object_id), "role": role,
                     "status": status,
                     "anchor": str(anchor) if anchor is not None else None})
    return {"snapshot": str(sid), "summary": summary, "items": rows, "next_cursor": next_cursor}, version
