"""本地资源包范围授权。授权证据仅由服务端提供，不接受客户端提交的父链。"""

from dataclasses import dataclass, field
import hashlib
import json
import re
import sqlite3
import time

from .cloud_index import identifier
from .config import absolute_path


@dataclass(frozen=True)
class RootProof:
    """已核验的增强根。chain 从顶层目录到根自身，不含云盘虚拟根。"""

    root_id: int
    scope_id: int
    storage: str
    role: str
    path: str
    chain: tuple[str, ...]
    account_fingerprint: str = field(repr=False)


def _check_proof_types(proofs: tuple[RootProof, ...]) -> None:
    if type(proofs) is not tuple:
        raise PermissionError("增强根证据无效")
    for proof in proofs:
        if (type(proof) is not RootProof or type(proof.root_id) is not int
                or type(proof.scope_id) is not int or type(proof.chain) is not tuple
                or type(proof.storage) is not str or type(proof.role) is not str
                or type(proof.account_fingerprint) is not str
                or type(proof.path) is not str or any(type(i) is not str for i in proof.chain)):
            raise PermissionError("增强根证据无效")


def _check_roots(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...]) -> RootProof:
    _check_proof_types(proofs)
    expected = {p.root_id: p for p in proofs}
    target = expected.get(root_id)
    if not target or target.role not in ("package", "library") or len(expected) != len(proofs):
        raise PermissionError("资源包根未授权")
    # V7 同时注册公开根及增强根，仅使用增强空间。未确认的别名不能排除重叠。
    rows = db.execute("""
        SELECT r.*, n.storage, s.storage AS source, a.account_fingerprint, a.invalidated
        FROM cloud_roots r JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
        JOIN cloud_scopes s ON s.id=r.scope_id
        LEFT JOIN cloud_scope_accounts a ON a.scope_id=r.scope_id
        WHERE r.active=1
    """)
    for row in rows:
        proof = expected.pop(row["id"], None)
        if (not proof or row["source"] != "native:" + row["storage"] or row["invalidated"] != 0
                or not re.fullmatch("[0-9a-f]{64}", row["account_fingerprint"] or "")
                or proof.account_fingerprint != row["account_fingerprint"]
                or proof.scope_id != row["scope_id"] or proof.storage != row["storage"]
                or proof.role != row["role"] or proof.path != row["path"]):
            raise PermissionError("索引根或账号证据已失效")
        path = absolute_path(proof.path)
        chain = proof.chain
        if (str(path) != proof.path or not chain or len(chain) != len(path.parts) - 1
                or chain[-1] != row["provider_id"] or len(set(chain)) != len(chain)
                or any(identifier(part) != part for part in chain)):
            raise PermissionError("目录父链无效")
        if proof != target and proof.account_fingerprint == target.account_fingerprint:
            other = absolute_path(target.path)
            if (proof.scope_id != target.scope_id or chain[-1] in target.chain
                    or target.chain[-1] in chain or path == other
                    or path in other.parents or other in path.parents):
                raise PermissionError("根范围重合或别名未确认")
    if expected:
        raise PermissionError("授权范围已变化")
    return target


def _boundary(proofs: tuple[RootProof, ...]) -> str:
    """绑定全部增强根，配置顺序不影响摘要。"""
    rows = [(p.root_id, p.scope_id, p.storage, p.role, p.path, p.chain, p.account_fingerprint)
            for p in sorted(proofs, key=lambda p: p.root_id)]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _guard(db: sqlite3.Connection, root_id: int, enabled: bool, admin: bool) -> None:
    if enabled is not True or admin is not True or type(root_id) is not int or not 0 < root_id < 2**63:
        raise PermissionError("资源包授权不可用")
    if not db.in_transaction:
        raise RuntimeError("授权检查需要一致事务")


def grant(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
          expected_version: int, enabled: bool = False, admin: bool = False) -> int:
    """Store.write 内显式授权。首次传 0，重授权传最后撤销的版本。"""
    _guard(db, root_id, enabled, admin)
    root = _check_roots(db, root_id, proofs)
    digest = _boundary(proofs)
    last = db.execute("SELECT * FROM pkg_scope WHERE root_id=? ORDER BY auth_version DESC LIMIT 1",
                      (root_id,)).fetchone()
    version = last["auth_version"] if last else 0
    if type(expected_version) is not int or expected_version != version:
        raise PermissionError("授权版本不符")
    if last and last["revoked_at"] is None:
        if last["chain_hash"] != digest:
            raise PermissionError("范围变化，须先撤销旧授权")
        return version

    # V7 对象没有账号维度，禁止在同一空间重新绑定另一个账号。
    history = db.execute("""
        SELECT max(account_generation), max(CASE WHEN revoked_at IS NULL THEN account_generation END),
               max(account_fingerprint <> ?)
        FROM pkg_scope WHERE scope_id=?
    """, (root.account_fingerprint, root.scope_id)).fetchone()
    if history[2]:
        raise PermissionError("账号切换需要独立索引空间")
    # 同空间的活动授权共享代次。全部撤销后不再复用旧包身份。
    generation = history[1] or (history[0] or 0) + 1
    db.execute("""
        INSERT INTO pkg_scope(root_id,scope_id,role,account_generation,account_fingerprint,
                              auth_version,chain_hash,granted_at) VALUES(?,?,?,?,?,?,?,?)
    """, (root_id, root.scope_id, root.role, generation, root.account_fingerprint,
          version + 1, digest, int(time.time())))
    return version + 1


def revoke(db: sqlite3.Connection, root_id: int, *, auth_version: int,
           enabled: bool = False, admin: bool = False) -> None:
    """失去父链证明后仍允许管理员撤销指定版本，不影响后续授权。"""
    _guard(db, root_id, enabled, admin)
    if type(auth_version) is not int or not 0 < auth_version < 2**63:
        raise PermissionError("授权版本不符")
    db.execute("""UPDATE pkg_scope SET revoked_at=max(granted_at,?)
                  WHERE root_id=? AND auth_version=? AND revoked_at IS NULL""",
               (int(time.time()), root_id, auth_version))


def require_scope(db: sqlite3.Connection, root_id: int, proofs: tuple[RootProof, ...], *,
                  auth_version: int | None, role: str, enabled: bool = False,
                  admin: bool = False) -> tuple[RootProof, sqlite3.Row]:
    """读写操作与授权复核共用同一事务。"""
    _guard(db, root_id, enabled, admin)
    if type(role) is not str:
        raise PermissionError("授权角色无效")
    root = _check_roots(db, root_id, proofs)
    row = db.execute("SELECT * FROM pkg_scope WHERE root_id=? AND revoked_at IS NULL",
                     (root_id,)).fetchone()
    if (not row or type(auth_version) is not int or row["auth_version"] != auth_version
            or root.role != role or row["role"] != role or row["scope_id"] != root.scope_id
            or row["account_fingerprint"] != root.account_fingerprint or row["chain_hash"] != _boundary(proofs)):
        raise PermissionError("授权缺失或已失效")
    return root, row


def package_position(db: sqlite3.Connection, root: RootProof, proofs: tuple[RootProof, ...],
                     position_id: int | None) -> tuple[str, str]:
    """从当前一级位置读取上游 ID，路径只用于一致性检查。"""
    if (type(position_id) is not int or not 0 < position_id < 2**63):
        raise PermissionError("资源包位置无效")
    position = db.execute("""
        SELECT p.path,p.name,o.provider_id FROM cloud_paths p JOIN cloud_objects o ON o.id=p.object_id
        JOIN cloud_memberships m ON m.object_id=o.id
        WHERE p.id=? AND p.until IS NULL AND p.parent_provider_id=? AND m.root_id=?
          AND o.scope_id=? AND o.kind='dir'
    """, (position_id, root.chain[-1], root.root_id, root.scope_id)).fetchone()
    if not position or any(position["provider_id"] in p.chain for p in proofs if p.scope_id == root.scope_id):
        raise PermissionError("资源包位置已失效")
    path = absolute_path(position["path"])
    if (str(path) != position["path"] or path.parent != absolute_path(root.path)
            or path.name != position["name"] or len(path.name) > 255):
        raise PermissionError("资源包路径越界")
    return identifier(position["provider_id"]), str(path)
