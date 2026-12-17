"""只使用宿主已存在的精确实例。每次管理员操作最多推进一页。"""
from hashlib import sha256
from shutil import disk_usage
from time import time
from uuid import uuid4

from . import cloud_index, package_discovery, package_scope, package_snapshot as snapshot
from .cloud_scan import PAGE_SIZE, now_ms
from .native_host import DETAIL, number, require
from .native_provider import NativeSession
from .package_root_source import (CollectionPermit, DirectoryMetadata, PackageRootSource,
                                  ProofWindow, RootProof, _budgeted_targets)

ACCESS = dict(enabled=True, admin=True)


def configured(db):
    return [dict(row) for row in db.execute("""
        SELECT r.id,r.scope_id,r.path,r.role,r.provider_id,n.storage,
            coalesce((SELECT max(auth_version) FROM pkg_scope WHERE root_id=r.id),0) AS version
        FROM cloud_roots r JOIN cloud_native_scopes n ON n.scope_id=r.scope_id
        WHERE r.active=1 ORDER BY r.id
    """)]


def fingerprint(uid: int) -> str:
    return sha256(f"u115:account:{uid}".encode()).hexdigest()


class PackageSession(NativeSession):
    verify_each_page = True

    def before_request(self):
        self.guard()
        require(self.calls < 60, "package_call_limit")
        self.check_expiry()

    def check_expiry(self):
        # 只取宿主记录的时间，禁止为核验而触发到期刷新。
        conf = self.client.get_conf()
        start, ttl = conf.get("refresh_time"), conf.get("expires_in")
        require(type(start) is int and type(ttl) is int and 0 < start <= time()
                and start + ttl > time() + 30, "authorization_expired")

    def directory(self, fid: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        data = self.get(DETAIL, params={"file_id": number(fid)}).get("data")
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        require(isinstance(data, dict) and str(data.get("file_category")) == "0"
                and str(number(data.get("file_id"))) == fid
                and isinstance(data.get("paths"), list), "directory_unconfirmed")
        # 115 开放接口会在真实祖先前附加虚拟根。仅剥离已核实的首项，
        # 目标和剩余祖先仍须通过非零、唯一、路径和身份检查。
        ancestors = data["paths"]
        if ancestors and ancestors[0] == {"file_id": "0", "file_name": "根目录"}:
            ancestors = ancestors[1:]
        rows = [*ancestors, data]
        require(all(isinstance(r, dict) and "file_id" in r and "file_name" in r for r in rows),
                "directory_chain_invalid")
        chain = tuple(str(number(r["file_id"])) for r in rows)
        names = tuple(r["file_name"] for r in rows)
        require(len(set(chain)) == len(chain) and "0" not in chain
                and all(type(n) is str and n not in ("", ".", "..") and "/" not in n
                        for n in names), "directory_chain_invalid")
        return chain, names

    def check_directory(self, cid, path):
        chain, names = self.directory(str(cid))
        require(chain == self.expected and "/" + "/".join(names) == path, "directory_changed")


class PackageHost:
    def __init__(self, plugin, worker):
        self.plugin, self.worker = plugin, worker
        self.store = worker.store
        self.session = self.source = None
        self.expires = self.root_id = 0

    def active(self):
        require(self.plugin._collector is not None and self.plugin._collector.cloud is self.worker
                and not self.worker.stopping.is_set() and self.plugin.get_state()
                and self.plugin._cloud.native and time() < self.expires, "package_inactive")

    def invalidate(self):
        if self.plugin._package_source is self.source:
            self.plugin._package_source = PackageRootSource()
        self.source = None

    def authorize(self, root_id: int, approval: str):
        self.invalidate()
        with self.store.read() as db:
            rows = configured(db)
        target = next(r for r in rows if r["id"] == root_id and r["role"] == "package")
        require(approval == scope_stamp(rows) and all(
            r["scope_id"] == target["scope_id"] and r["path"] != "/" and
            r["role"] in ("package", "library") and str(number(r["provider_id"])) == r["provider_id"]
            and r["provider_id"] != "0" for r in rows), "scope_changed")
        self.expires = int(time()) + 1800
        self.root_id = root_id
        self.active()
        self.session = None
        native = self.worker.native
        base = native.session(target["storage"])
        session = self.session = PackageSession(native, base.host, base.storage, base.client)
        session.guard = self.active
        identity = fingerprint(session.account())
        proofs = []
        expected = {}
        for row in rows:
            chain, names = session.directory(row["provider_id"])
            require("/" + "/".join(names) == row["path"], "root_changed")
            for i, fid in enumerate(chain, 1):
                prefix = (chain[:i], names[:i])
                require(expected.setdefault(fid, prefix) == prefix, "parent_changed")
            proofs.append(RootProof(row["id"], row["scope_id"], row["storage"], row["role"],
                                    row["path"], chain, identity))
        proofs = tuple(proofs)
        package_discovery.check_configured_roots(self.plugin._cloud.roots, proofs)
        require(fingerprint(session.account()) == identity, "account_changed")
        self.active()
        scope = target["scope_id"]
        with self.store.write() as db:
            require(rows == configured(db), "scope_changed")
            prior = db.execute("SELECT account_fingerprint,invalidated FROM cloud_scope_accounts WHERE scope_id=?",
                               (scope,)).fetchone()
            if prior:
                require(tuple(prior) == (identity, 0), "account_changed")
            else:
                require(not db.execute("SELECT 1 FROM cloud_objects WHERE scope_id=?", (scope,)).fetchone(),
                        "historical_account_unconfirmed")
                db.execute("INSERT INTO cloud_scope_accounts(scope_id,account_fingerprint,verified_at) VALUES (?,?,?)",
                           (scope, identity, now_ms()))
            version = package_scope.grant(db, root_id, proofs, expected_version=target["version"], **ACCESS)
            _, grant = package_scope.require_scope(db, root_id, proofs, auth_version=version, role="package", **ACCESS)
            permit = CollectionPermit(root_id, grant["account_generation"], version, self.expires,
                                      len(expected), proofs, uuid4().hex)
            _budgeted_targets(permit)

        last = next(reversed(expected))

        def read_id(fid):
            require(fid in expected, "outside_scope")
            chain, names = session.directory(fid)
            require((chain, names) == expected[fid], "chain_changed")
            if fid == last:
                require(fingerprint(session.account()) == identity, "account_changed")
            return DirectoryMetadata(session.storage, scope, identity, permit.account_generation,
                                     dict(fid=fid, pid=chain[-2] if len(chain) > 1 else "0", fc="0", fn=names[-1]))

        self.active()
        self.plugin._collect_package_roots(permit, read_id, enabled=True)
        self.source = self.plugin._package_source
        session.guard = self.guard
        self.guard()
        return dict(version=version, generation=permit.account_generation, calls=session.calls,
                    expires=self.expires, root_id=root_id)

    def scope(self, db):
        self.active()
        require(self.source is not None and self.plugin._package_source is self.source, "preview_required")
        return package_discovery._configured_scope(db, self.source, self.root_id,
                                                   self.plugin._cloud.roots, True, True, window=ProofWindow())

    def guard(self):
        with self.store.read() as db:
            self.scope(db)

    def page(self, directory, path, chain, offset, identity, guard):
        self.session.guard = guard
        self.session.expected = chain
        try:
            return self.worker.native.read_page(self.session, dict(path=path, account_fingerprint=identity),
                                                number(directory), offset)
        finally:
            self.session.guard = self.guard

    def directories(self, offset: int):
        require(0 <= offset < 2**63 and offset % PAGE_SIZE == 0, "offset")
        with self.store.read() as db:
            proofs, _ = self.scope(db)
            root = next(r for r in proofs if r.root_id == self.root_id)
        page = self.page(root.chain[-1], root.path, root.chain, offset, root.account_fingerprint, self.guard)
        choices = []
        with self.store.write() as db:
            self.scope(db)
            row = db.execute("SELECT * FROM cloud_roots WHERE id=?", (root.root_id,)).fetchone()
            for item in page.items:
                if item.kind != "dir":
                    continue
                require(item.provider_id not in {i for p in proofs for i in p.chain}, "root_overlap")
                obj, _ = cloud_index.observe(db, row, item.normalized(root.chain[-1], root.path), now_ms())
                position = db.execute("SELECT id FROM cloud_paths WHERE object_id=? AND until IS NULL", (obj,)).fetchone()[0]
                package_scope.package_position(db, root, proofs, position)
                choices.append(dict(position=position, path=item.path, directory=item.provider_id))
        return dict(items=choices, cursor=page.next_cursor, calls=self.session.calls)

    def control(self, action: str, position: int, task: int) -> int:
        with self.store.write() as db:
            proofs, version = self.scope(db)
            args = dict(auth_version=version, **ACCESS)
            if action == "create":
                root = next(r for r in proofs if r.root_id == self.root_id)
                target, _ = package_scope.package_position(db, root, proofs, position)
                task = snapshot.start(db, self.root_id, proofs, target_id=target, position_id=position, **args)
            require(action in ("create", "pause", "resume"), "action")
            snapshot.set_paused(db, self.root_id, proofs, snapshot_id=task, paused=action != "resume", **args)
            return task

    def advance(self, task: int):
        with self.store.write() as db:
            proofs, version = self.scope(db)
            root = next(r for r in proofs if r.root_id == self.root_id)
            args = dict(auth_version=version, snapshot_id=task, **ACCESS)
            row = db.execute("""
                SELECT d.*,s.target_id FROM pkg_snapshot s JOIN cloud_scan_dirs d ON d.scan_id=s.scan_id
                WHERE s.id=? AND d.state='queued' ORDER BY d.provider_id LIMIT 1
            """, (task,)).fetchone()
            require(row is not None, "scan_finished")
            directory = row["provider_id"]
            offset = snapshot.preflight(db, self.root_id, proofs, directory_id=directory,
                                        free_bytes=disk_usage(self.store.path.parent).free, **args)
            if offset is None:
                return
            parents = [directory]
            while parents[-1] != row["target_id"]:
                parents.append(db.execute("""
                    SELECT m.parent_provider_id FROM pkg_member m JOIN cloud_objects o ON m.object_id=o.id
                    WHERE m.snapshot_id=? AND o.provider_id=? AND o.kind='dir'
                """, (task, parents[-1])).fetchone()[0])
            chain = root.chain + tuple(reversed(parents))

        def current():
            with self.store.read() as db:
                self.scope(db)
                job = snapshot._page_job(db, self.root_id, proofs, directory_id=directory, role="package", **args)
                require(not job["paused"] and job["observed"] == offset, "scan_paused")
                snapshot._check_directory(db, job, task)

        before = self.session.calls
        try:
            page = self.page(directory, row["path"], chain, offset, root.account_fingerprint, current)
            with self.store.write() as db:
                self.scope(db)
                result = snapshot.accept_page(db, self.root_id, proofs, directory_id=directory, page=page, **args)
                if result == "accepted" and not db.execute(
                        "SELECT 1 FROM cloud_scan_dirs WHERE scan_id=? AND state='queued'", (row["scan_id"],)).fetchone():
                    snapshot.seal(db, self.root_id, proofs, **args)
        except Exception:
            with self.store.write() as db:
                db.execute("""UPDATE cloud_scans SET paused=1,native_requests=native_requests+?,updated_at=?
                    WHERE id=? AND state IN ('queued','running')""",
                           (self.session.calls - before, now_ms(), row["scan_id"]))
            raise

    def status(self, task: int, page: int):
        with self.store.read() as db:
            proofs, version = self.scope(db)
            rows = db.execute("""
                SELECT s.id,s.sealed_at,c.target_path,c.state,c.paused,c.native_requests,c.failure_count,
                       c.problem,c.request_count,c.id AS scan_id
                FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
                JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=g.root_id AND c.target_id=s.target_id
                WHERE g.root_id=? AND g.auth_version=? AND (?=0 OR s.id=?)
                ORDER BY s.id DESC LIMIT 1
            """, (self.root_id, version, task, task)).fetchone()
            if rows is None:
                require(task == 0, "task")
                return dict(task=None)
            info = dict(rows)
            sid = info["id"]
            info["complete"] = False
            if info["sealed_at"] is not None:
                snapshot.checked_manifest(db, self.root_id, proofs, auth_version=version,
                                          snapshot_id=sid, max_members=10000, **ACCESS)
                info["complete"] = True
            stats = db.execute("""SELECT count(*) AS members,count(*) FILTER(WHERE kind='file') AS files,
                    count(*) FILTER(WHERE kind='dir') AS dirs,
                    count(*) FILTER(WHERE kind='file' AND size IS NULL) AS unknown_sizes
                    FROM pkg_member WHERE snapshot_id=?""", (sid,)).fetchone()
            info.update(stats)
            info["bytes"] = str(sum(int(r[0] or 0) for r in db.execute(
                "SELECT bytes_known FROM cloud_scan_dirs WHERE scan_id=?", (info["scan_id"],))))
            info["items"] = [dict(r) for r in db.execute("""
                SELECT o.provider_id,m.parent_provider_id,m.kind,m.relative_path,CAST(m.size AS TEXT) AS size,
                       CASE WHEN v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
                            AND d.outcome IS NOT 'mismatch' THEN v.sha1 END AS sha1
                FROM pkg_member m JOIN cloud_objects o ON o.id=m.object_id
                JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=m.object_id
                LEFT JOIN cloud_native_checks d ON d.revision_id=v.id
                WHERE m.snapshot_id=? ORDER BY m.object_id LIMIT 50 OFFSET ?
            """, (sid, (page-1)*50))]
            self.scope(db)
            packages = [dict(r) for r in db.execute("""
                SELECT max(s.id) AS id,c.target_path AS path
                FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
                JOIN cloud_scans c ON c.id=s.scan_id AND c.root_id=g.root_id AND c.target_id=s.target_id
                WHERE g.root_id=? AND g.auth_version=? AND s.sealed_at IS NOT NULL
                GROUP BY s.package_id ORDER BY id DESC LIMIT 100
            """, (self.root_id, version))]
            return dict(task=info, packages=packages, calls=self.session.calls)


def scope_stamp(rows: list) -> str:
    import json
    return sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
