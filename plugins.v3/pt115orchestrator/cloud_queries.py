"""管理员索引查询，避免在页面请求中访问 115。"""

import sqlite3

from .cloud_index import identifier
from .cloud_verify import pt_candidates_for_revision


def query_index(db: sqlite3.Connection, page: int, page_size: int, role: str = "",
                name: str = "", file_id: str = "", tmdb_id: str = "") -> dict:
    where = ["p.until IS NULL"]
    params: list[str] = []
    binding = """
        SELECT DISTINCT m.object_id FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
        WHERE r.active=1
    """
    if role:
        binding += " AND r.role=?"
        params.append(role)
    # A moved object is retained across scans, but does not appear under its old root.
    binding += """
        AND EXISTS (SELECT 1 FROM cloud_paths here WHERE here.object_id=m.object_id
                    AND here.until IS NULL
                    AND (r.path='/' OR here.path=r.path OR substr(here.path,1,length(r.path)+1)=r.path||'/'))
    """
    if file_id:
        where.append("o.provider_id=?")
        params.append(identifier(file_id))
    if name:
        where.append("instr(lower(p.name),lower(?))>0")
        params.append(name)
    if tmdb_id:
        where.append("""
            EXISTS(SELECT 1 FROM cloud_media_facts f WHERE f.revision_id=v.id AND f.field='tmdb_id'
                   AND f.value=?)
        """)
        params.append(tmdb_id)
    selection = f"""
        FROM cloud_objects o JOIN cloud_paths p ON p.object_id=o.id
        JOIN cloud_revisions v ON v.id=p.revision_id JOIN cloud_scopes s ON s.id=o.scope_id
        LEFT JOIN cloud_native_scopes n ON n.scope_id=o.scope_id
        JOIN ({binding}) visible ON visible.object_id=o.id
        WHERE {" AND ".join(where)}
    """
    total = db.execute("SELECT COUNT(*)" + selection, params).fetchone()[0]
    rows = db.execute("""
        SELECT o.id,o.provider_id,o.kind,o.original_path,p.path,p.parent_provider_id,p.name,o.last_seen,
               EXISTS(SELECT 1 FROM cloud_paths other JOIN cloud_objects owner ON owner.id=other.object_id
                      WHERE other.until IS NULL AND other.path=p.path AND owner.scope_id=o.scope_id
                        AND other.object_id<>o.id) AS path_conflict,
               COALESCE(n.storage,s.storage) AS storage,
               CASE WHEN EXISTS(SELECT 1 FROM cloud_scope_accounts a WHERE a.scope_id=o.scope_id
                         AND a.invalidated=0) THEN 'confirmed' ELSE 'unknown' END AS account_identity,
               CASE WHEN n.scope_id IS NULL THEN 'public' ELSE 'native' END AS adapter,v.id AS revision_id,v.size,CASE WHEN v.sha1_source IN ('mp_u115_fileitem','host_u115_open_list','host_u115_open_detail')
                    AND NOT EXISTS(SELECT 1 FROM cloud_native_checks x WHERE x.revision_id=v.id AND x.outcome='mismatch') THEN v.sha1 END AS sha1,v.sha1_source,v.sha1_checked_at,v.pickcode IS NOT NULL AS has_pickcode,p.since AS path_since,
               CASE WHEN n.scope_id IS NOT NULL AND v.sha1 IS NOT NULL AND v.size IS NOT NULL
                         AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
                         AND EXISTS(SELECT 1 FROM cloud_scope_accounts a WHERE a.scope_id=o.scope_id AND a.invalidated=0)
                         AND NOT EXISTS(SELECT 1 FROM cloud_native_checks x WHERE x.revision_id=v.id AND x.outcome='mismatch')
                    THEN (SELECT count(*) FROM cloud_revisions d
                        JOIN cloud_paths q ON q.revision_id=d.id AND q.until IS NULL
                        JOIN cloud_objects o2 ON o2.id=q.object_id AND o2.scope_id=o.scope_id
                        WHERE o2.id<>o.id AND d.sha1=v.sha1 AND d.size=v.size
                          AND d.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
                          AND NOT EXISTS(SELECT 1 FROM cloud_native_checks x WHERE x.revision_id=d.id AND x.outcome='mismatch')
                          AND EXISTS(SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
                            WHERE m.object_id=o2.id AND r.active=1 AND
                            (r.path='/' OR q.path=r.path OR substr(q.path,1,length(r.path)+1)=r.path||'/')))
                    WHEN v.sha1 IS NULL OR v.size IS NULL OR v.sha1_source IS NOT 'mp_u115_fileitem'
                    OR EXISTS(SELECT 1 FROM cloud_scope_accounts a WHERE a.scope_id=o.scope_id AND a.invalidated=1)
                    THEN NULL ELSE
                   (SELECT count(*) FROM cloud_revisions d
                    JOIN cloud_paths current ON current.revision_id=d.id AND current.until IS NULL
                    JOIN cloud_objects peer ON peer.id=current.object_id
                    WHERE NOT EXISTS(SELECT 1 FROM cloud_scope_accounts a WHERE a.scope_id=peer.scope_id AND a.invalidated=1)
                      AND d.sha1=v.sha1 AND d.sha1_source='mp_u115_fileitem' AND d.size=v.size AND d.object_id<>o.id) END AS known_duplicates
        """ + selection + " ORDER BY o.last_seen DESC,o.id DESC LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    )
    items = []
    for row in rows:
        item = dict(row)
        item["size"] = str(row["size"]) if row["size"] is not None else None
        item["links"] = [dict(link) for link in db.execute("""
            SELECT l.kind,l.status,COUNT(*) AS count
            FROM cloud_links l WHERE l.revision_id=? AND (l.kind<>'strm' OR l.checked_at>=?)
            GROUP BY l.kind,l.status
        """, (row["revision_id"], row["path_since"]))]
        item["facts"] = [dict(fact) for fact in db.execute("""
            SELECT field,value,source FROM cloud_media_facts WHERE revision_id=? ORDER BY field
        """, (row["revision_id"],))]
        item["parallel_observation"] = None
        if item["kind"] == "file" and item["size"] is not None:
            other = db.execute("""
                SELECT twin.id,CASE WHEN n.scope_id IS NOT NULL AND a.invalidated=0
                    AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
                    AND d.outcome IS NOT 'mismatch' THEN v.sha1 END AS native_sha1
                FROM cloud_objects twin JOIN cloud_scopes s ON s.id=twin.scope_id
                JOIN cloud_paths p ON p.object_id=twin.id AND p.until IS NULL
                JOIN cloud_revisions v ON v.id=p.revision_id
                LEFT JOIN cloud_native_scopes n ON n.scope_id=s.id
                LEFT JOIN cloud_scope_accounts a ON a.scope_id=s.id
                LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
                LEFT JOIN cloud_scope_accounts own ON own.scope_id=(SELECT scope_id FROM cloud_objects WHERE id=?)
                WHERE s.storage=? AND twin.provider_id=? AND twin.kind='file' AND p.path=? AND v.size=?
                  AND COALESCE(a.invalidated,0)=0 AND COALESCE(own.invalidated,0)=0
                  AND (own.account_fingerprint IS NULL OR a.account_fingerprint IS NULL
                       OR own.account_fingerprint=a.account_fingerprint)
                  AND (v.sha1 IS NULL OR ? IS NULL OR v.sha1=?)
                  AND EXISTS(SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
                    WHERE m.object_id=twin.id AND r.active=1 AND substr(p.path,1,length(r.path)+1)=r.path||'/')
            """, (item["id"], ("native:" if item["adapter"] == "public" else "") + item["storage"],
                  item["provider_id"], item["path"], row["size"], item["sha1"], item["sha1"])).fetchone()
            if other:
                item["parallel_observation"] = dict(other)
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def scan_overview(db: sqlite3.Connection) -> dict:
    roots = [dict(row) for row in db.execute("""
        SELECT r.id,r.provider_id,r.role,r.path,COALESCE(n.storage,c.storage) AS storage,r.scope_id,last.paused AS paused,last.state AS coverage,last.updated_at,last.problem,
               COALESCE(last.coverage_level,0) AS coverage_level,
               CASE WHEN n.scope_id IS NULL THEN 'public' ELSE 'native' END AS adapter
        FROM cloud_roots r JOIN cloud_scopes c ON c.id=r.scope_id
        LEFT JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
        LEFT JOIN cloud_scans last ON last.id=(
            SELECT max(id) FROM cloud_scans WHERE root_id=r.id AND target_id=r.provider_id
              AND target_path=r.path
        )
        WHERE r.active=1 ORDER BY r.role,r.id
    """)]
    scans = [dict(row) for row in db.execute("""
        SELECT s.id,s.root_id,s.mode,s.state,s.target_id,s.target_path,s.updated_at,s.problem,s.request_count AS reader_batches,s.failure_count,s.coverage_level,s.native_requests,s.paused,
               (SELECT count(*) FROM cloud_native_pages p WHERE p.scan_id=s.id) AS committed_pages,
               (SELECT sum(d.observed) FROM cloud_scan_dirs d WHERE d.scan_id=s.id) AS observed,
               (SELECT count(*) FROM cloud_scan_dirs d WHERE d.scan_id=s.id AND d.state='queued') AS pending
        FROM cloud_scans s JOIN cloud_roots r ON r.id=s.root_id
        WHERE r.active=1 ORDER BY s.state IN ('queued','running') DESC,s.id DESC LIMIT 50
    """)]
    for scan in scans:
        directories = files = bytes_known = sizes_missing = 0
        complete_counts = True
        for row in db.execute("""
            SELECT files,bytes_known,unknown_sizes,state FROM cloud_scan_dirs WHERE scan_id=?
        """, (scan["id"],)):
            directories += row["state"] != "queued"
            files += row["files"] or 0
            bytes_known += int(row["bytes_known"] or 0)
            sizes_missing += row["unknown_sizes"] or 0
            complete_counts &= row["files"] is not None or row["state"] == "queued"
        scan.update(directories=directories, files=files if complete_counts else None,
                    known_bytes=str(bytes_known) if files and complete_counts and files > sizes_missing else None,
                    unknown_sizes=sizes_missing if complete_counts else None)
    for root in roots:
        root["observability"] = "native_offsets" if root["adapter"] == "native" else "host_list_snapshot"
        scope = root.pop("scope_id")
        root["account_identity"] = ("confirmed" if db.execute(
            "SELECT 1 FROM cloud_scope_accounts WHERE scope_id=? AND invalidated=0", (scope,)).fetchone() else "unknown")
        invalidated = db.execute("SELECT 1 FROM cloud_scope_accounts WHERE scope_id=? AND invalidated=1", (scope,)).fetchone()
        if invalidated or root["problem"] in {"provider_account_changed", "provider_account_unverified",
                              "historical_account_unconfirmed", "directory_identity_changed"}:
            root["coverage"] = "invalidated"
            root["coverage_level"] = 0
        elif root["problem"] == "snapshot_changed":
            root["coverage"] = "changed"
        if root["coverage"] is None:
            root["coverage"] = "unscanned"
    counts = db.execute("""
        SELECT COUNT(*) AS files,COALESCE(SUM(v.sha1 IS NOT NULL AND d.outcome IS NOT 'mismatch'),0) AS known
        FROM cloud_objects o JOIN cloud_native_scopes n ON n.scope_id=o.scope_id
        JOIN cloud_scope_accounts a ON a.scope_id=n.scope_id AND a.invalidated=0
        JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        JOIN cloud_revisions v ON v.id=p.revision_id
        LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
        WHERE o.kind='file' AND EXISTS (
          SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
          WHERE m.object_id=o.id AND r.active=1 AND
            (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/')
        )
    """).fetchone()
    return {"roots": roots, "scans": scans, "native_sha1": dict(counts)}


def media_row(db, object_id, root_id=None):
    return db.execute("""
        SELECT o.id,o.provider_id,o.kind,o.first_seen,o.last_seen,COALESCE(n.storage,s.storage) AS storage,p.path,
               CASE WHEN n.scope_id IS NULL THEN 'public' ELSE 'native' END AS adapter,p.parent_provider_id,o.scope_id,
               p.since,v.id AS revision_id,v.size,v.modified,v.sha1,v.sha1_source,v.sha1_checked_at,v.pickcode,
               r.path AS root_path,r.strm_root,r.id AS root_id,
               EXISTS(SELECT 1 FROM cloud_scope_accounts a WHERE a.scope_id=o.scope_id AND a.invalidated=1) AS account_invalidated
        FROM cloud_objects o JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        JOIN cloud_revisions v ON v.id=p.revision_id JOIN cloud_scopes s ON s.id=o.scope_id
        LEFT JOIN cloud_native_scopes n ON n.scope_id=o.scope_id
        JOIN cloud_memberships m ON m.object_id=o.id JOIN cloud_roots r ON r.id=m.root_id
        WHERE o.id=? AND r.active=1 AND (? IS NULL OR r.id=?)
          AND (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/')
        ORDER BY (r.strm_root IS NULL),length(r.path) DESC,r.id LIMIT 1
    """, (object_id, root_id, root_id)).fetchone()


def object_detail(db, object_id):
    row = media_row(db, object_id)
    if row is None:
        return None
    item = dict(row)
    for key in ("pickcode", "strm_root", "root_path", "scope_id", "account_invalidated"):
        item.pop(key)
    item["has_pickcode"] = bool(row["pickcode"])
    item["account_identity"] = ("confirmed" if db.execute(
        "SELECT 1 FROM cloud_scope_accounts WHERE scope_id=? AND invalidated=0", (row["scope_id"],)).fetchone() else "unknown")
    checked = db.execute("SELECT outcome FROM cloud_native_checks WHERE revision_id=?", (row["revision_id"],)).fetchone()
    item["detail_check"] = checked[0] if checked else None
    if item["sha1_source"] not in {"mp_u115_fileitem", "host_u115_open_list", "host_u115_open_detail"} or item["detail_check"] == "mismatch":
        item["sha1"] = None
    item["size"] = str(row["size"]) if row["size"] is not None else None
    item["paths"] = [dict(path) for path in db.execute("""
        SELECT path,since,until,revision_id FROM cloud_paths WHERE object_id=?
        ORDER BY id DESC LIMIT 50
    """, (object_id,))]
    item["revisions"] = [dict(version) for version in db.execute("""
        SELECT id,CAST(size AS TEXT) AS size,modified,observed_at,sha1_source,sha1_checked_at,
               CASE WHEN sha1_source IN ('mp_u115_fileitem','host_u115_open_list','host_u115_open_detail') THEN sha1 END AS sha1
        FROM cloud_revisions WHERE object_id=? ORDER BY id DESC LIMIT 50
    """, (object_id,))]
    item["checks"] = [dict(check) for check in db.execute("""
        SELECT l.kind,l.status,l.reference,c.check_kind,c.outcome,c.reason,c.checked_at
        FROM cloud_links l JOIN cloud_verifications c ON c.link_id=l.id
        WHERE l.revision_id=? AND (l.kind<>'strm' OR l.checked_at>=?) ORDER BY l.id,c.check_kind
    """, (row["revision_id"], row["since"]))]
    linkage = pt_candidates_for_revision(db, row["revision_id"])
    item["pt_candidates"] = linkage["pt_candidates"]
    item["pickcode_status"] = linkage["pickcode_status"]
    item["pickcode_changed"] = linkage["pickcode_changed"]
    item["strm_links"] = linkage["strm_links"]
    return item


def duplicate_groups(db, page=1):
    rows = db.execute("""
        SELECT min(o.id) AS example_id,n.scope_id,n.storage,v.sha1,CAST(v.size AS TEXT) AS size,COUNT(*) AS files
        FROM cloud_revisions v JOIN cloud_paths p ON p.revision_id=v.id AND p.until IS NULL
        JOIN cloud_objects o ON o.id=v.object_id
        JOIN cloud_native_scopes n ON n.scope_id=o.scope_id
        JOIN cloud_scope_accounts a ON a.scope_id=n.scope_id AND a.invalidated=0
        LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
        WHERE v.sha1 IS NOT NULL AND v.size IS NOT NULL
          AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
          AND d.outcome IS NOT 'mismatch' AND EXISTS (
            SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
            WHERE m.object_id=o.id AND r.active=1
              AND (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/')
          )
        GROUP BY n.scope_id,v.sha1,v.size HAVING COUNT(*)>1
        ORDER BY files DESC,n.scope_id,v.sha1,v.size LIMIT 21 OFFSET ?
    """, ((page-1)*20,)).fetchall()
    groups = []
    for row in rows[:20]:
        group = dict(row)
        scope = group.pop("scope_id")
        group["members"] = [dict(member) for member in db.execute("""
            SELECT o.id,o.provider_id,p.path FROM cloud_revisions v
            JOIN cloud_paths p ON p.revision_id=v.id AND p.until IS NULL
            JOIN cloud_objects o ON o.id=v.object_id
            LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
            WHERE o.scope_id=? AND v.sha1=? AND v.size=? AND d.outcome IS NOT 'mismatch'
              AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
              AND EXISTS(SELECT 1 FROM cloud_memberships m JOIN cloud_roots r ON r.id=m.root_id
                         WHERE m.object_id=o.id AND r.active=1 AND
                         (r.path='/' OR p.path=r.path OR substr(p.path,1,length(r.path)+1)=r.path||'/'))
            ORDER BY o.id LIMIT 12
        """, (scope, row["sha1"], int(row["size"])))]
        groups.append(group)
    return {"items": groups, "has_more": len(rows) > 20}


def native_diagnostics(db, reason="", page=1):
    rows = db.execute("""
        SELECT id,scan_id,reason,checked_at FROM cloud_native_diagnostics
        WHERE (?='' OR instr(reason,?)>0) ORDER BY id DESC LIMIT 21 OFFSET ?
    """, (reason,reason,(page-1)*20)).fetchall()
    return {"items": [dict(row) for row in rows[:20]], "has_more": len(rows)>20}
