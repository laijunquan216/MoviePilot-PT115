"""同一 SQLite 内的 115 对象、位置与内容证据。"""

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
import sqlite3

from .config import absolute_path


IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
SHA1 = re.compile(r"[a-fA-F0-9]{40}")
PICKCODE = re.compile(r"[A-Za-z0-9]{1,64}")
ROLES = {"library", "package", "pt"}


def identifier(value: object) -> str:
    if type(value) is int and value >= 0:
        value = str(value)
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("无效的存储或对象标识")
    return value


def bounded_int(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


@dataclass(frozen=True)
class Root:
    storage: str
    provider_id: str
    path: str
    role: str
    strm_root: str | None = None

    @classmethod
    def load(cls, row: dict) -> "Root":
        if not isinstance(row, dict) or set(row) - {"storage", "id", "path", "role", "strm_root"}:
            raise ValueError("索引根需要 storage、id、path、role 和可选 strm_root")
        role = row.get("role")
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("索引根类型须为 library、package 或 pt")
        source, local = row.get("path"), row.get("strm_root")
        if not isinstance(source, str) or local is not None and not isinstance(local, str):
            raise ValueError("索引路径需要绝对路径文本")
        return cls(identifier(row.get("storage")), identifier(row.get("id")), str(absolute_path(source)),
                   role, str(absolute_path(local)) if local else None)


def register_roots(db: sqlite3.Connection, roots: tuple[Root, ...], native: bool = False) -> None:
    db.execute("UPDATE cloud_roots SET active=0")
    for root in roots:
        for enhanced in ((False, True) if native else (False,)):
            storage = f"native:{root.storage}" if enhanced else root.storage
            db.execute("INSERT INTO cloud_scopes(storage) VALUES (?) ON CONFLICT DO NOTHING", (storage,))
            scope_id = db.execute("SELECT id FROM cloud_scopes WHERE storage=?", (storage,)).fetchone()[0]
            if enhanced:
                db.execute("INSERT INTO cloud_native_scopes VALUES (?,?) ON CONFLICT DO NOTHING",
                           (scope_id, root.storage))
            db.execute("""
                INSERT INTO cloud_roots(scope_id,provider_id,path,role,strm_root) VALUES (?,?,?,?,?)
                ON CONFLICT(scope_id,provider_id,role) DO UPDATE SET
                    path=excluded.path,strm_root=excluded.strm_root,active=1
            """, (scope_id, root.provider_id, root.path, root.role, root.strm_root))
    db.execute("""
        UPDATE cloud_scans SET state='cancelled',problem='root_configuration_changed'
        WHERE state IN ('queued','running') AND NOT EXISTS (
            SELECT 1 FROM cloud_roots r WHERE r.id=cloud_scans.root_id AND r.active=1
            AND (r.path='/' OR cloud_scans.target_path=r.path OR substr(cloud_scans.target_path,1,length(r.path)+1)=r.path||'/')
        )
    """)


@dataclass(frozen=True)
class Item:
    provider_id: str
    parent_id: str | None
    kind: str
    path: str
    size: int | None
    modified: int | None
    sha1: str | None = None
    pickcode: str | None = None
    sha1_source: str | None = None

    def normalized(self, directory_id: str, directory_path: str) -> "Item":
        parsed = absolute_path(self.path)
        if parsed.parent != PurePosixPath(directory_path):
            raise ValueError("条目未处于请求的直接目录")
        if self.parent_id is not None and identifier(self.parent_id) != directory_id:
            raise ValueError("条目父目录标识不符")
        if self.kind not in ("dir", "file"):
            raise ValueError("未知文件类型")
        digest = self.sha1.lower() if isinstance(self.sha1, str) and SHA1.fullmatch(self.sha1) else None
        pick = self.pickcode if isinstance(self.pickcode, str) and PICKCODE.fullmatch(self.pickcode) else None
        return Item(identifier(self.provider_id), directory_id, self.kind, str(parsed),
                    bounded_int(self.size) if self.kind == "file" else None,
                    bounded_int(self.modified), digest if self.kind == "file" else None, pick,
                    self.sha1_source if digest and self.kind == "file" else None)


def revision_fingerprint(size: int | None, modified: int | None, digest: str | None) -> str:
    return hashlib.sha256(json.dumps((size, modified, digest)).encode()).hexdigest()


def observe(db: sqlite3.Connection, root: sqlite3.Row, item: Item, now: int) -> tuple[int, int]:
    """按账号与对象 ID 合并，路径变化只产生位置历史。"""
    found = db.execute(
        """
        SELECT o.id,o.kind,p.id AS position,p.path,p.parent_provider_id,r.*
        FROM cloud_objects o LEFT JOIN cloud_paths p ON p.object_id=o.id AND p.until IS NULL
        LEFT JOIN cloud_revisions r ON r.id=p.revision_id
        WHERE o.scope_id=? AND o.provider_id=?
        """, (root["scope_id"], item.provider_id),
    ).fetchone()
    if found is None:
        object_id = db.execute(
            """
            INSERT INTO cloud_objects(scope_id,provider_id,kind,original_path,first_seen,last_seen)
            VALUES (?,?,?,?,?,?) RETURNING id
            """, (root["scope_id"], item.provider_id, item.kind, item.path, now, now),
        ).fetchone()[0]
    else:
        if found["kind"] != item.kind:
            raise ValueError("同一对象标识的类型发生冲突")
        object_id = found["id"]
        db.execute("UPDATE cloud_objects SET last_seen=? WHERE id=?", (now, object_id))
    # 当前来源没有摘要时保留未知，不能用相同大小和时间冒充内容证明。
    digest = item.sha1
    key = revision_fingerprint(item.size, item.modified, digest)
    revision = db.execute(
        """
        INSERT INTO cloud_revisions(object_id,fingerprint,size,modified,sha1,pickcode,observed_at,
                                    sha1_source,sha1_checked_at)
        VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(object_id,fingerprint) DO UPDATE SET
          observed_at=excluded.observed_at,pickcode=excluded.pickcode,
          sha1_source=COALESCE(excluded.sha1_source,cloud_revisions.sha1_source),
          sha1_checked_at=COALESCE(excluded.sha1_checked_at,cloud_revisions.sha1_checked_at)
        RETURNING id
        """, (object_id, key, item.size, item.modified, digest, item.pickcode, now,
              item.sha1_source if digest else None, now if digest and item.sha1_source else None),
    ).fetchone()[0]
    if found is not None and found["fingerprint"] == key and found["pickcode"] != item.pickcode:
        db.execute("UPDATE cloud_links SET status='unknown' WHERE revision_id=? AND kind='strm'", (revision,))
        db.execute("""
            UPDATE cloud_verifications SET outcome='unknown',reason='pickcode_changed',checked_at=?
            WHERE link_id IN (SELECT id FROM cloud_links WHERE revision_id=? AND kind='strm')
        """, (now, revision))
    if found is None or (found["fingerprint"], found["path"], found["parent_provider_id"]) != (
        key, item.path, item.parent_id,
    ):
        db.execute("UPDATE cloud_paths SET until=? WHERE object_id=? AND until IS NULL", (now, object_id))
        db.execute(
            "INSERT INTO cloud_paths(object_id,revision_id,path,parent_provider_id,name,since) VALUES (?,?,?,?,?,?)",
            (object_id, revision, item.path, item.parent_id, PurePosixPath(item.path).name, now),
        )
    db.execute(
        """
        INSERT INTO cloud_memberships(root_id,object_id,last_seen) VALUES (?,?,?)
        ON CONFLICT(root_id,object_id) DO UPDATE SET last_seen=excluded.last_seen
        """, (root["id"], object_id, now),
    )
    # 当前路径是定位依据，不使用旧的根成员关系推断对象丢失。
    return object_id, revision


def duplicate_count(db: sqlite3.Connection, revision: int) -> int | None:
    candidate = db.execute("""
        SELECT r.sha1,r.size,r.sha1_source,coalesce(a.invalidated,0) AS invalidated
        FROM cloud_revisions r JOIN cloud_objects o ON o.id=r.object_id
        LEFT JOIN cloud_scope_accounts a ON a.scope_id=o.scope_id WHERE r.id=?
    """, (revision,)).fetchone()
    if (candidate is None or candidate["sha1"] is None or candidate["size"] is None
            or candidate["sha1_source"] != "mp_u115_fileitem" or candidate["invalidated"]):
        return None
    return db.execute(
        """
        SELECT count(*) FROM cloud_paths p JOIN cloud_revisions r ON r.id=p.revision_id
        JOIN cloud_objects o ON o.id=p.object_id LEFT JOIN cloud_scope_accounts a ON a.scope_id=o.scope_id
        WHERE p.until IS NULL AND r.id<>? AND r.sha1=? AND r.size=? AND r.sha1_source='mp_u115_fileitem'
          AND coalesce(a.invalidated,0)=0
        """, (revision, candidate["sha1"], candidate["size"]),
    ).fetchone()[0]
