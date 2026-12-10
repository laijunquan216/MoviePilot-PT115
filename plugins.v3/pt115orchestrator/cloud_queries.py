"""管理员索引查询，避免在页面请求中访问 115。"""

import sqlite3

from .cloud_index import identifier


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
                    AND (here.path=r.path OR substr(here.path,1,length(r.path)+1)=r.path||'/'))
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
        JOIN ({binding}) visible ON visible.object_id=o.id
        WHERE {" AND ".join(where)}
    """
    total = db.execute("SELECT COUNT(*)" + selection, params).fetchone()[0]
    rows = db.execute("""
        SELECT o.id,o.provider_id,o.kind,o.original_path,p.path,p.parent_provider_id,p.name,o.last_seen,
               EXISTS(SELECT 1 FROM cloud_paths other JOIN cloud_objects owner ON owner.id=other.object_id
                      WHERE other.until IS NULL AND other.path=p.path AND owner.scope_id=o.scope_id
                        AND other.object_id<>o.id) AS path_conflict,
               s.storage,v.id AS revision_id,v.size,v.sha1,v.pickcode IS NOT NULL AS has_pickcode,p.since AS path_since,
               CASE WHEN v.sha1 IS NULL OR v.size IS NULL THEN NULL ELSE
                   (SELECT count(*) FROM cloud_revisions d
                    JOIN cloud_paths current ON current.revision_id=d.id AND current.until IS NULL
                    WHERE d.sha1=v.sha1 AND d.size=v.size AND d.object_id<>o.id) END AS known_duplicates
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
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def scan_overview(db: sqlite3.Connection) -> dict:
    roots = [dict(row) for row in db.execute("""
        SELECT r.id,r.provider_id,r.role,r.path,c.storage,last.state AS coverage,last.updated_at
        FROM cloud_roots r JOIN cloud_scopes c ON c.id=r.scope_id
        LEFT JOIN cloud_scans last ON last.id=(
            SELECT max(id) FROM cloud_scans WHERE root_id=r.id AND target_id=r.provider_id
              AND target_path=r.path
        )
        WHERE r.active=1 ORDER BY r.role,r.id
    """)]
    scans = [dict(row) for row in db.execute("""
        SELECT s.id,s.root_id,s.mode,s.state,s.target_id,s.target_path,s.updated_at,s.problem,
               (SELECT sum(d.observed) FROM cloud_scan_dirs d WHERE d.scan_id=s.id) AS observed,
               (SELECT count(*) FROM cloud_scan_dirs d WHERE d.scan_id=s.id AND d.state='queued') AS pending
        FROM cloud_scans s JOIN cloud_roots r ON r.id=s.root_id
        WHERE r.active=1 ORDER BY s.id DESC LIMIT 50
    """)]
    return {"roots": roots, "scans": scans}
