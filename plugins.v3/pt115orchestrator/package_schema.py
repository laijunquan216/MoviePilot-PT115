"""资源包 V8–V21。历史索引不产生授权或清单。"""

SCHEMA_V8 = (
    "CREATE INDEX pkg_root_seen ON cloud_memberships(root_id,last_seen)",
    "CREATE INDEX pkg_object_seen ON cloud_memberships(object_id,last_seen)",
    """
    CREATE TABLE pkg_scope (
        id INTEGER PRIMARY KEY,
        root_id INTEGER NOT NULL REFERENCES cloud_roots(id),
        scope_id INTEGER NOT NULL REFERENCES cloud_native_scopes(scope_id),
        role TEXT NOT NULL CHECK(role IN ('package','library','pt')),
        account_generation INTEGER NOT NULL CHECK(account_generation > 0),
        account_fingerprint TEXT NOT NULL CHECK(length(account_fingerprint)=64
            AND account_fingerprint NOT GLOB '*[^0-9a-f]*'),
        auth_version INTEGER NOT NULL CHECK(auth_version > 0),
        chain_hash TEXT NOT NULL CHECK(length(chain_hash)=64 AND chain_hash NOT GLOB '*[^0-9a-f]*'),
        granted_at INTEGER NOT NULL,
        revoked_at INTEGER CHECK(revoked_at >= granted_at),
        UNIQUE(root_id, auth_version)
    )
    """,
    "CREATE UNIQUE INDEX pkg_active_scope ON pkg_scope(root_id) WHERE revoked_at IS NULL",
    """
    CREATE TRIGGER pkg_check_scope BEFORE INSERT ON pkg_scope
    WHEN NOT EXISTS (
        SELECT 1 FROM cloud_roots r JOIN cloud_scope_accounts a ON a.scope_id=r.scope_id
        WHERE r.id=NEW.root_id AND r.scope_id=NEW.scope_id AND r.role=NEW.role AND r.active=1
          AND a.invalidated=0 AND a.account_fingerprint=NEW.account_fingerprint
    )
    BEGIN SELECT RAISE(ABORT, 'invalid package scope'); END
    """,
    """
    CREATE TRIGGER pkg_revoke_only BEFORE UPDATE ON pkg_scope
    WHEN OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR NEW.id<>OLD.id
      OR NEW.root_id<>OLD.root_id OR NEW.scope_id<>OLD.scope_id OR NEW.role<>OLD.role
      OR NEW.account_generation<>OLD.account_generation OR NEW.auth_version<>OLD.auth_version
      OR NEW.account_fingerprint<>OLD.account_fingerprint OR NEW.chain_hash<>OLD.chain_hash
      OR NEW.granted_at<>OLD.granted_at
    BEGIN SELECT RAISE(ABORT, 'immutable package scope'); END
    """,
    """
    CREATE TRIGGER pkg_account_changed AFTER UPDATE ON cloud_scope_accounts
    WHEN NEW.invalidated<>0 OR NEW.account_fingerprint<>OLD.account_fingerprint
      OR NEW.scope_id<>OLD.scope_id
    BEGIN
        UPDATE pkg_scope SET revoked_at=max(granted_at,CAST(strftime('%s','now') AS INTEGER))
        WHERE scope_id=OLD.scope_id AND revoked_at IS NULL;
    END
    """,
    """
    CREATE TRIGGER pkg_account_removed AFTER DELETE ON cloud_scope_accounts
    BEGIN
        UPDATE pkg_scope SET revoked_at=max(granted_at,CAST(strftime('%s','now') AS INTEGER))
        WHERE scope_id=OLD.scope_id AND revoked_at IS NULL;
    END
    """,
    """
    CREATE TABLE pkg_package (
        id INTEGER PRIMARY KEY,
        scope_id INTEGER NOT NULL REFERENCES cloud_native_scopes(scope_id),
        account_generation INTEGER NOT NULL CHECK(account_generation > 0),
        directory_id TEXT NOT NULL CHECK(length(directory_id)>0),
        UNIQUE(scope_id, account_generation, directory_id)
    )
    """,
    """
    CREATE TRIGGER pkg_identity_immutable BEFORE UPDATE ON pkg_package
    BEGIN SELECT RAISE(ABORT, 'immutable package identity'); END
    """,
    """
    CREATE TABLE pkg_snapshot (
        id INTEGER PRIMARY KEY,
        grant_id INTEGER NOT NULL REFERENCES pkg_scope(id),
        package_id INTEGER REFERENCES pkg_package(id),
        scan_id INTEGER NOT NULL UNIQUE REFERENCES cloud_scans(id),
        target_id TEXT NOT NULL,
        position_id INTEGER REFERENCES cloud_paths(id),
        started_at INTEGER NOT NULL,
        page_budget INTEGER NOT NULL DEFAULT 100 CHECK(page_budget BETWEEN 1 AND 100),
        object_budget INTEGER NOT NULL DEFAULT 10000 CHECK(object_budget BETWEEN 200 AND 10000),
        batch_started_at INTEGER CHECK(batch_started_at >= started_at),
        batch_pages INTEGER NOT NULL DEFAULT 0 CHECK(batch_pages BETWEEN 0 AND page_budget),
        batch_objects INTEGER NOT NULL DEFAULT 0 CHECK(batch_objects BETWEEN 0 AND object_budget),
        sealed_at INTEGER CHECK(sealed_at >= started_at),
        digest_version INTEGER NOT NULL CHECK(digest_version > 0),
        digest TEXT CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
        CHECK((package_id IS NULL) = (position_id IS NULL)),
        CHECK((sealed_at IS NULL) = (digest IS NULL))
    )
    """,
    "CREATE INDEX pkg_position ON pkg_snapshot(position_id)",
    """
    CREATE TRIGGER pkg_position_closed AFTER UPDATE OF until ON cloud_paths
    WHEN OLD.until IS NULL AND NEW.until IS NOT NULL
    BEGIN
        UPDATE cloud_scans SET state='cancelled',problem='package_position_changed'
        WHERE id IN (SELECT scan_id FROM pkg_snapshot WHERE position_id=OLD.id)
          AND state IN ('queued','running');
    END
    """,
    """
    CREATE TRIGGER pkg_grant_closed AFTER UPDATE OF revoked_at ON pkg_scope
    WHEN NEW.revoked_at IS NOT NULL
    BEGIN
        UPDATE cloud_scans SET state='cancelled',problem='package_grant_revoked'
        WHERE id IN (SELECT scan_id FROM pkg_snapshot WHERE grant_id=OLD.id)
          AND state IN ('queued','running');
    END
    """,
    "CREATE INDEX pkg_history ON pkg_snapshot(grant_id,target_id,sealed_at)",
    """
    CREATE TRIGGER pkg_check_snapshot BEFORE INSERT ON pkg_snapshot
    WHEN NEW.sealed_at IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM pkg_scope g JOIN cloud_roots r ON r.id=g.root_id
        JOIN cloud_scans c ON c.root_id=r.id
        JOIN cloud_scope_accounts a ON a.scope_id=g.scope_id
        LEFT JOIN pkg_package p ON p.id=NEW.package_id
        WHERE g.id=NEW.grant_id AND g.revoked_at IS NULL AND r.active=1
          AND a.invalidated=0 AND a.account_fingerprint=g.account_fingerprint
          AND c.id=NEW.scan_id AND c.target_id=NEW.target_id AND c.state IN ('queued','running')
          AND ((g.role='library' AND NEW.package_id IS NULL AND r.provider_id=NEW.target_id)
            OR (g.role='package' AND p.scope_id=g.scope_id AND p.directory_id=NEW.target_id
                AND p.account_generation=g.account_generation AND EXISTS (
                    SELECT 1 FROM cloud_paths x JOIN cloud_objects o ON o.id=x.object_id
                    JOIN cloud_memberships m ON m.object_id=o.id AND m.root_id=r.id
                    WHERE x.id=NEW.position_id AND x.until IS NULL AND x.path=c.target_path
                      AND x.parent_provider_id=r.provider_id AND o.kind='dir'
                      AND o.provider_id=p.directory_id AND o.scope_id=g.scope_id
                )))
    )
    BEGIN SELECT RAISE(ABORT, 'invalid snapshot binding'); END
    """,
    """
    CREATE TABLE pkg_member (
        snapshot_id INTEGER NOT NULL REFERENCES pkg_snapshot(id),
        object_id INTEGER NOT NULL REFERENCES cloud_objects(id),
        revision_id INTEGER NOT NULL REFERENCES cloud_revisions(id),
        parent_provider_id TEXT NOT NULL,
        name TEXT NOT NULL CHECK(length(name)>0),
        relative_path TEXT NOT NULL CHECK(length(relative_path)>0),
        kind TEXT NOT NULL CHECK(kind IN ('file','dir')),
        size INTEGER CHECK(size>=0),
        modified INTEGER,
        PRIMARY KEY(snapshot_id,object_id)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX pkg_member_revision ON pkg_member(revision_id,snapshot_id)",
    """
    CREATE TRIGGER pkg_check_member BEFORE INSERT ON pkg_member
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
        JOIN cloud_roots r ON r.id=g.root_id AND r.active=1
        JOIN cloud_scope_accounts a ON a.scope_id=g.scope_id AND a.invalidated=0
          AND a.account_fingerprint=g.account_fingerprint
        JOIN cloud_objects o ON o.scope_id=g.scope_id
        JOIN cloud_revisions v ON v.object_id=o.id
        WHERE s.id=NEW.snapshot_id AND s.sealed_at IS NULL AND g.revoked_at IS NULL
          AND o.id=NEW.object_id AND o.kind=NEW.kind AND v.id=NEW.revision_id
          AND v.size IS NEW.size AND v.modified IS NEW.modified
    )
    BEGIN SELECT RAISE(ABORT, 'invalid snapshot member'); END
    """,
    """
    CREATE TRIGGER pkg_member_immutable BEFORE UPDATE ON pkg_member
    BEGIN SELECT RAISE(ABORT, 'immutable snapshot member'); END
    """,
    """
    CREATE TRIGGER pkg_member_keep BEFORE DELETE ON pkg_member
    WHEN EXISTS (SELECT 1 FROM pkg_snapshot WHERE id=OLD.snapshot_id AND sealed_at IS NOT NULL)
    BEGIN SELECT RAISE(ABORT, 'sealed snapshot member'); END
    """,
    """
    CREATE TRIGGER pkg_check_seal BEFORE UPDATE OF sealed_at ON pkg_snapshot
    WHEN NEW.sealed_at IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pkg_scope g JOIN cloud_roots r ON r.id=g.root_id
        JOIN cloud_scope_accounts a ON a.scope_id=g.scope_id
        JOIN cloud_scans c ON c.root_id=r.id
        WHERE g.id=OLD.grant_id AND g.revoked_at IS NULL AND r.active=1
          AND a.invalidated=0 AND a.account_fingerprint=g.account_fingerprint
          AND c.id=OLD.scan_id AND c.state='complete' AND c.target_id=OLD.target_id
    )
    BEGIN SELECT RAISE(ABORT, 'inactive grant or incomplete scan'); END
    """,
    """
    CREATE TRIGGER pkg_snapshot_immutable BEFORE UPDATE ON pkg_snapshot
    WHEN OLD.sealed_at IS NOT NULL OR NEW.id<>OLD.id OR NEW.grant_id<>OLD.grant_id
      OR NEW.position_id IS NOT OLD.position_id
      OR NEW.package_id IS NOT OLD.package_id OR NEW.scan_id<>OLD.scan_id
      OR NEW.target_id<>OLD.target_id OR NEW.started_at<>OLD.started_at
      OR NEW.page_budget<>OLD.page_budget OR NEW.object_budget<>OLD.object_budget
      OR NEW.digest_version<>OLD.digest_version
    BEGIN SELECT RAISE(ABORT, 'immutable snapshot binding'); END
    """,
    """
    CREATE TABLE pkg_completion (
        snapshot_id INTEGER NOT NULL REFERENCES pkg_snapshot(id),
        version INTEGER NOT NULL CHECK(version > 0),
        declared INTEGER NOT NULL CHECK(declared IN (0,1) AND declared=version%2),
        source TEXT NOT NULL CHECK(source='manual_admin'),
        actor_id INTEGER NOT NULL CHECK(typeof(actor_id)='integer' AND actor_id>0),
        recorded_at INTEGER NOT NULL,
        PRIMARY KEY(snapshot_id,version)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_completion_check BEFORE INSERT ON pkg_completion
    WHEN NEW.version<>1+COALESCE((SELECT MAX(version) FROM pkg_completion
                                  WHERE snapshot_id=NEW.snapshot_id),0)
      OR NOT EXISTS (
        SELECT 1 FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
        WHERE s.id=NEW.snapshot_id AND s.sealed_at IS NOT NULL AND g.revoked_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
                          AND n.target_id=s.target_id AND n.id>s.id)
      )
    BEGIN SELECT RAISE(ABORT, 'invalid completion event'); END
    """,
    """
    CREATE TRIGGER pkg_completion_update BEFORE UPDATE ON pkg_completion
    BEGIN SELECT RAISE(ABORT, 'immutable completion event'); END
    """,
    """
    CREATE TRIGGER pkg_completion_delete BEFORE DELETE ON pkg_completion
    BEGIN SELECT RAISE(ABORT, 'immutable completion event'); END
    """,
)

# 每行计划是一份不可改写的模拟输入版本。到期时间由计划统一持有，
# 时间流逝不会自动解除唯一约束，须在事务中显式关闭计划。
SCHEMA_V9 = (
    """
    CREATE TABLE pkg_plan (
        id INTEGER PRIMARY KEY,
        scope_id INTEGER NOT NULL REFERENCES cloud_native_scopes(scope_id),
        account_generation INTEGER NOT NULL CHECK(typeof(account_generation)='integer' AND account_generation>0),
        input_hash TEXT NOT NULL CHECK(typeof(input_hash)='text' AND length(input_hash)=64
            AND input_hash NOT GLOB '*[^0-9a-f]*'),
        created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0),
        expires_at INTEGER NOT NULL CHECK(typeof(expires_at)='integer' AND expires_at>created_at),
        released_at INTEGER,
        release_reason TEXT,
        CHECK((released_at IS NULL AND release_reason IS NULL) OR
              (typeof(released_at)='integer' AND released_at>=created_at AND release_reason IS NOT NULL
               AND release_reason IN ('expired','withdrawn','invalidated')
               AND (release_reason<>'expired' OR released_at>=expires_at))),
        UNIQUE(id,scope_id,account_generation)
    )
    """,
    """CREATE UNIQUE INDEX pkg_active_input ON pkg_plan(scope_id,account_generation,input_hash)
       WHERE released_at IS NULL""",
    "CREATE INDEX pkg_plan_expiry ON pkg_plan(expires_at) WHERE released_at IS NULL",
    """
    CREATE TABLE pkg_claim (
        plan_id INTEGER NOT NULL,
        scope_id INTEGER NOT NULL,
        account_generation INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('content','version','path')),
        fingerprint TEXT NOT NULL CHECK(typeof(fingerprint)='text' AND length(fingerprint)=64
            AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        released_at INTEGER,
        PRIMARY KEY(plan_id,kind,fingerprint),
        FOREIGN KEY(plan_id,scope_id,account_generation) REFERENCES pkg_plan(id,scope_id,account_generation)
    ) WITHOUT ROWID
    """,
    """CREATE UNIQUE INDEX pkg_active_claim ON pkg_claim(scope_id,account_generation,kind,fingerprint)
       WHERE released_at IS NULL""",
    """
    CREATE TRIGGER pkg_plan_create BEFORE INSERT ON pkg_plan
    WHEN NEW.released_at IS NOT NULL
    BEGIN SELECT RAISE(ABORT, 'closed plan'); END
    """,
    """
    CREATE TRIGGER pkg_claim_create BEFORE INSERT ON pkg_claim
    WHEN NEW.released_at IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM pkg_plan WHERE id=NEW.plan_id AND released_at IS NULL
    )
    BEGIN SELECT RAISE(ABORT, 'inactive plan'); END
    """,
    """
    CREATE TRIGGER pkg_plan_update BEFORE UPDATE ON pkg_plan
    WHEN OLD.released_at IS NOT NULL OR NEW.released_at IS NULL OR NEW.id<>OLD.id
      OR NEW.scope_id<>OLD.scope_id OR NEW.account_generation<>OLD.account_generation
      OR NEW.input_hash<>OLD.input_hash OR NEW.created_at<>OLD.created_at OR NEW.expires_at<>OLD.expires_at
    BEGIN SELECT RAISE(ABORT, 'immutable plan'); END
    """,
    """
    CREATE TRIGGER pkg_plan_release AFTER UPDATE OF released_at ON pkg_plan
    BEGIN UPDATE pkg_claim SET released_at=NEW.released_at WHERE plan_id=NEW.id; END
    """,
    """
    CREATE TRIGGER pkg_claim_update BEFORE UPDATE ON pkg_claim
    WHEN OLD.released_at IS NOT NULL OR NEW.released_at IS NULL OR NEW.plan_id<>OLD.plan_id
      OR NEW.scope_id<>OLD.scope_id OR NEW.account_generation<>OLD.account_generation
      OR NEW.kind<>OLD.kind OR NEW.fingerprint<>OLD.fingerprint
      OR NOT EXISTS (SELECT 1 FROM pkg_plan WHERE id=OLD.plan_id AND released_at=NEW.released_at)
    BEGIN SELECT RAISE(ABORT, 'immutable claim'); END
    """,
    """
    CREATE TRIGGER pkg_plan_delete BEFORE DELETE ON pkg_plan
    BEGIN SELECT RAISE(ABORT, 'retain plan'); END
    """,
    """
    CREATE TRIGGER pkg_claim_delete BEFORE DELETE ON pkg_claim
    BEGIN SELECT RAISE(ABORT, 'retain claim'); END
    """,
)

# V9 只有不可逆的输入摘要，不推断其来源。保留历史并经 V9 触发器释放占用。
_INVALIDATE = """
    UPDATE pkg_plan SET release_reason='invalidated',
        released_at=max(created_at,CAST(round((julianday('now')-2440587.5)*86400000) AS INTEGER))
    WHERE released_at IS NULL
"""

SCHEMA_V10 = (
    _INVALIDATE,
    # 封存快照已不可变，沿 grant_id 引用确切授权版本，无需复制根或账号信息。
    """
    CREATE TABLE pkg_plan_source (
        plan_id INTEGER NOT NULL REFERENCES pkg_plan(id),
        snapshot_id INTEGER NOT NULL REFERENCES pkg_snapshot(id),
        PRIMARY KEY(plan_id,snapshot_id)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX pkg_source_snapshot ON pkg_plan_source(snapshot_id,plan_id)",
    """
    CREATE TRIGGER pkg_source_create BEFORE INSERT ON pkg_plan_source
    WHEN EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_scope g
          ON g.scope_id=p.scope_id AND g.account_generation=p.account_generation
        JOIN pkg_snapshot s ON s.grant_id=g.id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND g.revoked_at IS NULL
          AND g.role='package' AND s.id=NEW.snapshot_id AND s.sealed_at IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
                          AND n.target_id=s.target_id AND n.id>s.id)
    )
    BEGIN SELECT RAISE(ABORT, 'invalid plan source'); END
    """,
    """
    CREATE TRIGGER pkg_source_update BEFORE UPDATE ON pkg_plan_source
    BEGIN SELECT RAISE(ABORT, 'immutable plan source'); END
    """,
    """
    CREATE TRIGGER pkg_source_delete BEFORE DELETE ON pkg_plan_source
    BEGIN SELECT RAISE(ABORT, 'retain plan source'); END
    """,
    """
    CREATE TRIGGER pkg_claim_source BEFORE INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_plan_source WHERE plan_id=NEW.plan_id)
    BEGIN SELECT RAISE(ABORT, 'missing plan source'); END
    """,
    f"""
    CREATE TRIGGER pkg_plan_revoke AFTER UPDATE OF revoked_at ON pkg_scope
    BEGIN
        {_INVALIDATE} AND id IN (
            SELECT x.plan_id FROM pkg_snapshot s JOIN pkg_plan_source x ON x.snapshot_id=s.id
            WHERE s.grant_id=NEW.id
        );
    END
    """,
    f"""
    CREATE TRIGGER pkg_plan_rescan AFTER INSERT ON pkg_snapshot
    BEGIN
        {_INVALIDATE} AND id IN (
            SELECT x.plan_id FROM pkg_snapshot s JOIN pkg_plan_source x ON x.snapshot_id=s.id
            WHERE s.grant_id=NEW.grant_id AND s.target_id=NEW.target_id AND s.id<NEW.id
        );
    END
    """,
)

# V10 无法区分没有授权库与未保存覆盖的计划。保留包来源，不补造逐根历史。
SCHEMA_V11 = (
    _INVALIDATE,
    """
    CREATE TABLE pkg_coverage (
        plan_id INTEGER NOT NULL REFERENCES pkg_plan(id),
        root_id INTEGER NOT NULL,
        auth_version INTEGER NOT NULL,
        scan_id INTEGER REFERENCES cloud_scans(id),
        updated_at INTEGER,
        level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 3),
        gaps TEXT NOT NULL,
        snapshot_id INTEGER REFERENCES pkg_snapshot(id),
        digest TEXT,
        PRIMARY KEY(plan_id,root_id),
        FOREIGN KEY(root_id,auth_version) REFERENCES pkg_scope(root_id,auth_version),
        CHECK((scan_id IS NULL)=(updated_at IS NULL)),
        CHECK((snapshot_id IS NULL)=(digest IS NULL)),
        CHECK(scan_id IS NOT NULL OR (snapshot_id IS NULL AND level=0))
    ) WITHOUT ROWID
    """,
    "CREATE INDEX pkg_coverage_root ON pkg_coverage(root_id,auth_version,plan_id)",
    "CREATE INDEX pkg_coverage_scan ON pkg_coverage(scan_id,plan_id)",
    """
    CREATE TRIGGER pkg_coverage_create BEFORE INSERT ON pkg_coverage
    WHEN EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_scope g
          ON g.scope_id=p.scope_id AND g.account_generation=p.account_generation
        JOIN cloud_roots r ON r.id=g.root_id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND g.revoked_at IS NULL
          AND g.role='library' AND g.root_id=NEW.root_id AND g.auth_version=NEW.auth_version
          AND NEW.scan_id IS (SELECT max(c.id) FROM cloud_scans c WHERE c.root_id=r.id
                              AND c.target_id=r.provider_id AND c.target_path=r.path)
          AND (NEW.scan_id IS NULL OR EXISTS (
              SELECT 1 FROM cloud_scans WHERE id=NEW.scan_id AND updated_at=NEW.updated_at))
          AND (NEW.snapshot_id IS NULL OR EXISTS (
              SELECT 1 FROM pkg_snapshot s WHERE s.id=NEW.snapshot_id AND s.grant_id=g.id
                AND s.scan_id=NEW.scan_id AND s.sealed_at=NEW.updated_at AND s.digest=NEW.digest))
    )
    BEGIN SELECT RAISE(ABORT, 'invalid library coverage'); END
    """,
    """
    CREATE TRIGGER pkg_coverage_update BEFORE UPDATE ON pkg_coverage
    BEGIN SELECT RAISE(ABORT, 'immutable library coverage'); END
    """,
    """
    CREATE TRIGGER pkg_coverage_delete BEFORE DELETE ON pkg_coverage
    BEGIN SELECT RAISE(ABORT, 'retain library coverage'); END
    """,
    """
    CREATE TRIGGER pkg_claim_coverage BEFORE INSERT ON pkg_claim
    WHEN EXISTS (
        SELECT 1 FROM pkg_scope g WHERE g.scope_id=NEW.scope_id AND g.role='library'
          AND g.revoked_at IS NULL AND NOT EXISTS (
              SELECT 1 FROM pkg_coverage x WHERE x.plan_id=NEW.plan_id
                AND x.root_id=g.root_id AND x.auth_version=g.auth_version)
    )
    BEGIN SELECT RAISE(ABORT, 'missing library coverage'); END
    """,
    f"""
    CREATE TRIGGER pkg_library_added AFTER INSERT ON pkg_scope
    WHEN NEW.role='library' AND NEW.revoked_at IS NULL
    BEGIN
        {_INVALIDATE} AND scope_id=NEW.scope_id;
    END
    """,
    f"""
    CREATE TRIGGER pkg_library_revoked AFTER UPDATE OF revoked_at ON pkg_scope
    WHEN NEW.role='library'
    BEGIN
        {_INVALIDATE} AND id IN (
            SELECT plan_id FROM pkg_coverage WHERE root_id=NEW.root_id AND auth_version=NEW.auth_version
        );
    END
    """,
    f"""
    CREATE TRIGGER pkg_library_rescan AFTER INSERT ON cloud_scans
    WHEN EXISTS (SELECT 1 FROM cloud_roots WHERE id=NEW.root_id AND role='library'
                 AND provider_id=NEW.target_id AND path=NEW.target_path)
    BEGIN
        {_INVALIDATE} AND id IN (SELECT plan_id FROM pkg_coverage WHERE root_id=NEW.root_id);
    END
    """,
    f"""
    CREATE TRIGGER pkg_library_progress AFTER UPDATE OF state,problem,paused,coverage_level,
        updated_at,requested_at,failure_count ON cloud_scans
    WHEN NEW.state IS NOT OLD.state OR NEW.problem IS NOT OLD.problem OR NEW.paused<>OLD.paused
      OR NEW.coverage_level<>OLD.coverage_level OR NEW.updated_at<>OLD.updated_at
      OR NEW.requested_at<>OLD.requested_at OR NEW.failure_count<>OLD.failure_count
    BEGIN
        {_INVALIDATE} AND id IN (SELECT plan_id FROM pkg_coverage WHERE scan_id=NEW.id);
    END
    """,
)


# 按开放计划查证，避免每次观察都遍历历史清单或已关闭的逐根覆盖。
_LIBRARY_OBJECT = """
    EXISTS (SELECT 1 FROM pkg_coverage c JOIN cloud_memberships b ON b.root_id=c.root_id
            WHERE c.plan_id=pkg_plan.id AND b.object_id={obj})
"""
_SOURCE_OBJECT = """
    EXISTS (SELECT 1 FROM pkg_plan_source x JOIN pkg_member m ON m.snapshot_id=x.snapshot_id
            WHERE x.plan_id=pkg_plan.id AND m.object_id={obj})
"""
_SOURCE_POSITION = """
    EXISTS (SELECT 1 FROM pkg_plan_source x JOIN pkg_snapshot s ON s.id=x.snapshot_id
            WHERE x.plan_id=pkg_plan.id AND s.position_id=OLD.id)
"""


def _observation_trigger(name: str, event: str, affected: str, condition: str = "1") -> str:
    return f"""
    CREATE TRIGGER pkg_observed_{name} {event}
    WHEN ({condition}) AND EXISTS (SELECT 1 FROM pkg_plan WHERE released_at IS NULL)
    BEGIN
        {_INVALIDATE} AND ({affected});
    END
    """


# observe 在改名、换父级或切换修订时关闭旧位置。跨根观察也影响原库的归属证明。
_BOUND_OBJECT = _SOURCE_OBJECT + " OR " + _LIBRARY_OBJECT
_CURRENT_REVISION = "(SELECT object_id FROM cloud_paths WHERE revision_id={revision} AND until IS NULL)"

SCHEMA_V12 = (
    # V11 无法证明开放期间没有发生过成员变化。保留证据，要求重新计算。
    _INVALIDATE,
    "CREATE INDEX pkg_current_revision ON cloud_paths(revision_id) WHERE until IS NULL",
    _observation_trigger("position", "AFTER UPDATE OF until ON cloud_paths",
                         _BOUND_OBJECT.format(obj="OLD.object_id") + " OR " + _SOURCE_POSITION,
                         "OLD.until IS NULL AND NEW.until IS NOT NULL"),
    _observation_trigger("join", "AFTER INSERT ON cloud_memberships",
                         _LIBRARY_OBJECT.format(obj="NEW.object_id")),
    _observation_trigger("seen", "AFTER UPDATE OF last_seen ON cloud_memberships",
                         _LIBRARY_OBJECT.format(obj="NEW.object_id"), "NEW.last_seen<>OLD.last_seen"),
    _observation_trigger("leave", "BEFORE DELETE ON cloud_memberships",
                         _BOUND_OBJECT.format(obj="OLD.object_id")),
    _observation_trigger("digest", "AFTER UPDATE OF sha1_source ON cloud_revisions",
                         _BOUND_OBJECT.format(obj=_CURRENT_REVISION.format(revision="NEW.id")),
                         "NEW.sha1_source IS NOT OLD.sha1_source"),
    *(_observation_trigger(name, event + " ON cloud_native_checks",
                           _BOUND_OBJECT.format(obj=_CURRENT_REVISION.format(revision=revision)),
                           condition)
      for name, event, revision, condition in (
          ("checked", "AFTER INSERT", "NEW.revision_id", "1"),
          ("outcome", "AFTER UPDATE OF outcome", "NEW.revision_id", "NEW.outcome<>OLD.outcome"),
          ("unchecked", "AFTER DELETE", "OLD.revision_id", "1"),
      )),
)


# observe 最后写入根成员关系。即使 last_seen 未变，当前位置也可能已换父级。
_SOURCE_EXTRA = """
    EXISTS (SELECT 1 FROM pkg_plan_source x JOIN pkg_source_extra e ON e.snapshot_id=x.snapshot_id
            WHERE x.plan_id=pkg_plan.id AND e.root_id=NEW.root_id AND e.object_id=NEW.object_id)
"""

SCHEMA_V13 = (
    # 旧草稿未核对清单外成员，升级后须重新取得占用。
    _INVALIDATE,
    """
    CREATE VIEW pkg_source_extra AS
    SELECT s.id AS snapshot_id,b.root_id,b.object_id
    FROM pkg_snapshot s JOIN pkg_scope g ON g.id=s.grant_id
    JOIN cloud_memberships b ON b.root_id=g.root_id AND b.last_seen>=s.started_at
    JOIN cloud_paths p ON p.object_id=b.object_id AND p.until IS NULL
    WHERE g.role='package' AND s.sealed_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM pkg_member m
                      WHERE m.snapshot_id=s.id AND m.object_id=b.object_id)
      AND (p.parent_provider_id=s.target_id OR EXISTS (
          SELECT 1 FROM cloud_objects d JOIN pkg_member m ON m.object_id=d.id
          WHERE d.scope_id=g.scope_id AND d.provider_id=p.parent_provider_id
            AND m.snapshot_id=s.id AND m.kind='dir'
      ))
    """,
    _observation_trigger("source_join", "AFTER INSERT ON cloud_memberships", _SOURCE_EXTRA),
    _observation_trigger("source_seen", "AFTER UPDATE OF last_seen ON cloud_memberships", _SOURCE_EXTRA),
)


SCHEMA_V14 = (
    # 旧输入摘要不可逆，历史计划保留空引用，禁止补造策略。
    _INVALIDATE,
    """
    CREATE TABLE pkg_policy (
        id INTEGER PRIMARY KEY CHECK(id>0),
        scope_id INTEGER NOT NULL REFERENCES cloud_native_scopes(scope_id),
        account_generation INTEGER NOT NULL CHECK(typeof(account_generation)='integer' AND account_generation>0),
        digest TEXT NOT NULL CHECK(typeof(digest)='text' AND length(digest)=64
            AND digest NOT GLOB '*[^0-9a-f]*'),
        config TEXT NOT NULL CHECK(typeof(config)='text' AND length(config)>0),
        UNIQUE(scope_id,account_generation,digest)
    )
    """,
    "ALTER TABLE pkg_plan ADD COLUMN policy_id INTEGER REFERENCES pkg_policy(id)",
    """
    CREATE TRIGGER pkg_policy_create BEFORE INSERT ON pkg_policy
    WHEN EXISTS (SELECT 1 FROM pkg_policy WHERE id=NEW.id)
      OR EXISTS (SELECT 1 FROM pkg_policy WHERE scope_id=NEW.scope_id
                 AND account_generation=NEW.account_generation AND digest=NEW.digest)
    BEGIN SELECT RAISE(ABORT, 'duplicate policy'); END
    """,
    """
    CREATE TRIGGER pkg_policy_update BEFORE UPDATE ON pkg_policy
    BEGIN SELECT RAISE(ABORT, 'immutable policy'); END
    """,
    """
    CREATE TRIGGER pkg_policy_delete BEFORE DELETE ON pkg_policy
    BEGIN SELECT RAISE(ABORT, 'retain policy'); END
    """,
    """
    CREATE TRIGGER pkg_plan_policy_create BEFORE INSERT ON pkg_plan
    WHEN NOT EXISTS (SELECT 1 FROM pkg_policy WHERE id=NEW.policy_id AND scope_id=NEW.scope_id
                     AND account_generation=NEW.account_generation)
      OR EXISTS (SELECT 1 FROM pkg_plan WHERE id=NEW.id)
      OR EXISTS (SELECT 1 FROM pkg_plan WHERE scope_id=NEW.scope_id
                 AND account_generation=NEW.account_generation AND input_hash=NEW.input_hash
                 AND released_at IS NULL)
    BEGIN SELECT RAISE(ABORT, 'invalid plan policy or duplicate plan'); END
    """,
    """
    CREATE TRIGGER pkg_plan_policy_update BEFORE UPDATE OF policy_id ON pkg_plan
    WHEN NEW.policy_id IS NOT OLD.policy_id
    BEGIN SELECT RAISE(ABORT, 'immutable plan policy'); END
    """,
)


SCHEMA_V15 = (
    # 旧草稿没有冻结报告，保留历史及策略引用，不能以当前证据补签。
    _INVALIDATE,
    "ALTER TABLE pkg_plan ADD COLUMN report_version TEXT",
    "ALTER TABLE pkg_plan ADD COLUMN report_digest TEXT",
    """
    CREATE TRIGGER pkg_plan_report_create BEFORE INSERT ON pkg_plan
    WHEN NEW.report_version IS NOT 'movie-plan-report:v1'
      OR typeof(NEW.report_digest)!='text' OR length(NEW.report_digest)!=64
      OR instr(NEW.report_digest,char(0))>0 OR NEW.report_digest GLOB '*[^0-9a-f]*'
    BEGIN SELECT RAISE(ABORT, 'invalid plan report'); END
    """,
    """
    CREATE TRIGGER pkg_plan_report_update BEFORE UPDATE OF report_version,report_digest ON pkg_plan
    WHEN NEW.report_version IS NOT OLD.report_version OR NEW.report_digest IS NOT OLD.report_digest
    BEGIN SELECT RAISE(ABORT, 'immutable plan report'); END
    """,
)


SCHEMA_V16 = (
    # 旧报告只保留摘要，不用当前归组结果补写历史处置。
    _INVALIDATE,
    """
    CREATE TABLE pkg_decision (
        plan_id INTEGER NOT NULL,
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('directory','primary','subtitle','audio','other')),
        disposition TEXT NOT NULL CHECK(disposition IN ('proposed','retain')),
        reason TEXT NOT NULL,
        assignment TEXT NOT NULL CHECK(assignment IN
            ('primary','matched','ambiguous','unmatched','separate','protected_candidate')),
        protection_anchor INTEGER,
        PRIMARY KEY(plan_id,snapshot_id,object_id),
        FOREIGN KEY(plan_id,snapshot_id) REFERENCES pkg_plan_source(plan_id,snapshot_id),
        FOREIGN KEY(snapshot_id,object_id) REFERENCES pkg_member(snapshot_id,object_id),
        FOREIGN KEY(snapshot_id,protection_anchor) REFERENCES pkg_member(snapshot_id,object_id),
        CHECK((disposition='proposed' AND protection_anchor IS NULL AND (
                  (reason='selected_primary' AND role='primary' AND assignment='primary')
               OR (reason='matched_attachment' AND role IN ('subtitle','audio') AND assignment='matched')))
           OR (disposition='retain' AND reason IN ('directory','unselected_group','separate',
               'ambiguous','unmatched','disc_tree','iso','sample','extra','disc_uncertain',
               'disc_missing','disc_conflict','disc_unverified')))
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_decision_create BEFORE INSERT ON pkg_decision
    WHEN NOT EXISTS (SELECT 1 FROM pkg_plan WHERE id=NEW.plan_id AND released_at IS NULL)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_decision WHERE plan_id=NEW.plan_id
                 AND snapshot_id=NEW.snapshot_id AND object_id=NEW.object_id)
    BEGIN SELECT RAISE(ABORT, 'invalid plan decision'); END
    """,
    """
    CREATE TRIGGER pkg_decision_update BEFORE UPDATE ON pkg_decision
    BEGIN SELECT RAISE(ABORT, 'immutable plan decision'); END
    """,
    """
    CREATE TRIGGER pkg_decision_delete BEFORE DELETE ON pkg_decision
    BEGIN SELECT RAISE(ABORT, 'immutable plan decision'); END
    """,
    # 第一条占用锁定来源及处置。复合外键和主键保证无多余或重复成员。
    """
    CREATE TRIGGER pkg_claim_decisions AFTER INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id
                     AND (kind<>NEW.kind OR fingerprint<>NEW.fingerprint))
      AND EXISTS (
          SELECT 1 FROM pkg_plan_source s JOIN pkg_member m ON m.snapshot_id=s.snapshot_id
          WHERE s.plan_id=NEW.plan_id AND NOT EXISTS (
              SELECT 1 FROM pkg_decision d WHERE d.plan_id=s.plan_id
                AND d.snapshot_id=m.snapshot_id AND d.object_id=m.object_id))
    BEGIN SELECT RAISE(ABORT, 'missing plan decision'); END
    """,
)


SCHEMA_V17 = (
    # NULL 仅表示旧处置未冻结候选，不能按零个候选解释。
    _INVALIDATE,
    "ALTER TABLE pkg_decision ADD COLUMN candidate_count INTEGER",
    """
    CREATE TRIGGER pkg_decision_count BEFORE INSERT ON pkg_decision
    WHEN typeof(NEW.candidate_count)<>'integer' OR NOT CASE NEW.assignment
        WHEN 'matched' THEN NEW.candidate_count=1
        WHEN 'protected_candidate' THEN NEW.candidate_count=1
        WHEN 'ambiguous' THEN NEW.candidate_count>=2
        ELSE NEW.candidate_count=0 END
    BEGIN SELECT RAISE(ABORT, 'invalid candidate count'); END
    """,
    """
    CREATE TABLE pkg_candidate (
        plan_id INTEGER NOT NULL,
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        candidate_id INTEGER NOT NULL CHECK(candidate_id<>object_id),
        PRIMARY KEY(plan_id,snapshot_id,object_id,candidate_id),
        FOREIGN KEY(plan_id,snapshot_id,object_id)
            REFERENCES pkg_decision(plan_id,snapshot_id,object_id),
        FOREIGN KEY(plan_id,snapshot_id,candidate_id)
            REFERENCES pkg_decision(plan_id,snapshot_id,object_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_candidate_create BEFORE INSERT ON pkg_candidate
    WHEN NOT EXISTS (SELECT 1 FROM pkg_plan WHERE id=NEW.plan_id AND released_at IS NULL)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_candidate WHERE plan_id=NEW.plan_id
                 AND snapshot_id=NEW.snapshot_id AND object_id=NEW.object_id
                 AND candidate_id=NEW.candidate_id)
    BEGIN SELECT RAISE(ABORT, 'invalid plan candidate'); END
    """,
    """
    CREATE TRIGGER pkg_candidate_update BEFORE UPDATE ON pkg_candidate
    BEGIN SELECT RAISE(ABORT, 'immutable plan candidate'); END
    """,
    """
    CREATE TRIGGER pkg_candidate_delete BEFORE DELETE ON pkg_candidate
    BEGIN SELECT RAISE(ABORT, 'immutable plan candidate'); END
    """,
    """
    CREATE TRIGGER pkg_claim_candidates AFTER INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id
                     AND (kind<>NEW.kind OR fingerprint<>NEW.fingerprint))
      AND EXISTS (
          SELECT 1 FROM pkg_decision d WHERE d.plan_id=NEW.plan_id
            AND d.candidate_count IS NOT (SELECT count(*) FROM pkg_candidate c
                WHERE c.plan_id=d.plan_id AND c.snapshot_id=d.snapshot_id AND c.object_id=d.object_id))
    BEGIN SELECT RAISE(ABORT, 'incomplete plan candidates'); END
    """,
)


SCHEMA_V18 = (
    _INVALIDATE,
    # 同计划、对象、修订、比较状态的各行共同记录关联快照，避免逐行复制整个集合。
    """
    CREATE TABLE pkg_file_evidence (
        plan_id INTEGER NOT NULL,
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        revision_id INTEGER NOT NULL,
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        sha1_source TEXT CHECK(sha1_source IN ('host_u115_open_list','host_u115_open_detail','mp_u115_fileitem')),
        outcome TEXT CHECK(outcome IN ('matched','detail_only','unknown','mismatch')),
        status TEXT NOT NULL CHECK(status IN ('stale_member','digest_conflict','digest_unknown',
            'source_untrusted','size_unknown','size_conflict','exact','no_package_match')),
        exact_sha1 TEXT CHECK(length(exact_sha1)=40 AND exact_sha1 NOT GLOB '*[^0-9a-f]*'),
        verified_size INTEGER CHECK(verified_size>=0 AND typeof(verified_size)='integer' OR verified_size IS NULL),
        CHECK((status='exact')=(exact_sha1 IS NOT NULL)),
        CHECK((status IN ('exact','no_package_match'))=(verified_size IS NOT NULL)),
        PRIMARY KEY(plan_id,snapshot_id,object_id),
        FOREIGN KEY(plan_id,snapshot_id,object_id)
            REFERENCES pkg_decision(plan_id,snapshot_id,object_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_file_create BEFORE INSERT ON pkg_file_evidence
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_member m ON m.snapshot_id=NEW.snapshot_id
        JOIN cloud_revisions v ON v.id=m.revision_id AND v.object_id=m.object_id
        LEFT JOIN cloud_native_checks c ON c.revision_id=v.id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND m.kind='file'
          AND m.object_id=NEW.object_id AND m.revision_id=NEW.revision_id
          AND NEW.fingerprint=v.fingerprint AND NEW.sha1_source IS v.sha1_source
          AND NEW.outcome IS c.outcome
          AND (NEW.verified_size IS NULL OR (NEW.verified_size=m.size AND m.size IS NOT NULL
              AND v.sha1_source IN ('host_u115_open_list','host_u115_open_detail')
              AND c.outcome IS NOT 'mismatch'))
          AND (NEW.exact_sha1 IS NULL OR NEW.exact_sha1=lower(v.sha1)))
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_file_evidence WHERE plan_id=NEW.plan_id
                 AND snapshot_id=NEW.snapshot_id AND object_id=NEW.object_id)
    BEGIN SELECT RAISE(ABORT, 'invalid file evidence'); END
    """,
    """
    CREATE TRIGGER pkg_file_update BEFORE UPDATE ON pkg_file_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable file evidence'); END
    """,
    """
    CREATE TRIGGER pkg_file_delete BEFORE DELETE ON pkg_file_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable file evidence'); END
    """,
    """
    CREATE TRIGGER pkg_claim_files AFTER INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id
                     AND (kind<>NEW.kind OR fingerprint<>NEW.fingerprint))
      AND EXISTS (
          SELECT 1 FROM pkg_decision d JOIN pkg_member m
            ON m.snapshot_id=d.snapshot_id AND m.object_id=d.object_id
          WHERE d.plan_id=NEW.plan_id AND m.kind='file' AND NOT EXISTS (
              SELECT 1 FROM pkg_file_evidence f WHERE f.plan_id=d.plan_id
                AND f.snapshot_id=d.snapshot_id AND f.object_id=d.object_id))
    BEGIN SELECT RAISE(ABORT, 'missing file evidence'); END
    """,
)


SCHEMA_V19 = (
    _INVALIDATE,
    "DROP TRIGGER pkg_plan_report_create",
    """
    CREATE TRIGGER pkg_plan_report_create BEFORE INSERT ON pkg_plan
    WHEN NEW.report_version IS NOT 'movie-plan-report:v2'
      OR typeof(NEW.report_digest)!='text' OR length(NEW.report_digest)!=64
      OR instr(NEW.report_digest,char(0))>0 OR NEW.report_digest GLOB '*[^0-9a-f]*'
    BEGIN SELECT RAISE(ABORT, 'invalid plan report'); END
    """,
    """
    CREATE TABLE pkg_movie_evidence (
        plan_id INTEGER NOT NULL,
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        candidates TEXT NOT NULL CHECK(typeof(candidates)='text' AND length(candidates)>2),
        cut TEXT NOT NULL CHECK(cut IN ('director','extended','theatrical')),
        transfer TEXT NOT NULL CHECK(transfer IN ('remastered','restored')),
        observed_at INTEGER NOT NULL CHECK(typeof(observed_at)='integer'),
        expires_at INTEGER NOT NULL CHECK(typeof(expires_at)='integer' AND expires_at>observed_at),
        PRIMARY KEY(plan_id,snapshot_id),
        FOREIGN KEY(plan_id,snapshot_id,object_id)
            REFERENCES pkg_decision(plan_id,snapshot_id,object_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_movie_create BEFORE INSERT ON pkg_movie_evidence
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_decision d ON d.plan_id=p.id
        JOIN pkg_snapshot s ON s.id=d.snapshot_id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND p.report_version='movie-plan-report:v2'
          AND d.snapshot_id=NEW.snapshot_id AND d.object_id=NEW.object_id
          AND d.role='primary' AND d.reason='selected_primary' AND d.disposition='proposed'
          AND s.sealed_at<=NEW.observed_at AND NEW.observed_at<=p.created_at
          AND NEW.expires_at>=p.expires_at)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_movie_evidence WHERE plan_id=NEW.plan_id AND snapshot_id=NEW.snapshot_id)
    BEGIN SELECT RAISE(ABORT, 'invalid movie evidence'); END
    """,
    """
    CREATE TRIGGER pkg_movie_update BEFORE UPDATE ON pkg_movie_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable movie evidence'); END
    """,
    """
    CREATE TRIGGER pkg_movie_delete BEFORE DELETE ON pkg_movie_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable movie evidence'); END
    """,
    """
    CREATE TRIGGER pkg_claim_movies AFTER INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id
                     AND (kind<>NEW.kind OR fingerprint<>NEW.fingerprint))
      AND EXISTS (
          SELECT 1 FROM pkg_plan_source x WHERE x.plan_id=NEW.plan_id AND NOT EXISTS (
              SELECT 1 FROM pkg_movie_evidence e WHERE e.plan_id=x.plan_id AND e.snapshot_id=x.snapshot_id))
    BEGIN SELECT RAISE(ABORT, 'missing movie evidence'); END
    """,
)


# chain_hash 覆盖全部授权边界，无法拆回报告使用的逐根父链。
SCHEMA_V20 = (
    _INVALIDATE,
    """
    ALTER TABLE pkg_plan ADD COLUMN root_count INTEGER
        CHECK(root_count IS NULL OR (typeof(root_count)='integer' AND root_count>0))
    """,
    """
    CREATE TRIGGER pkg_plan_root_count BEFORE INSERT ON pkg_plan WHEN NEW.root_count IS NULL
    BEGIN SELECT RAISE(ABORT, 'missing root count'); END
    """,
    """
    CREATE TRIGGER pkg_plan_root_count_update BEFORE UPDATE ON pkg_plan
    WHEN NEW.root_count IS NOT OLD.root_count
    BEGIN SELECT RAISE(ABORT, 'immutable root count'); END
    """,
    """
    CREATE TABLE pkg_root_evidence (
        plan_id INTEGER NOT NULL REFERENCES pkg_plan(id),
        root_id INTEGER NOT NULL,
        auth_version INTEGER NOT NULL,
        storage TEXT NOT NULL CHECK(typeof(storage)='text' AND length(storage)>0),
        chain TEXT NOT NULL CHECK(typeof(chain)='text' AND length(chain)>2),
        PRIMARY KEY(plan_id,root_id),
        FOREIGN KEY(root_id,auth_version) REFERENCES pkg_scope(root_id,auth_version)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_root_create BEFORE INSERT ON pkg_root_evidence
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN cloud_native_scopes n ON n.scope_id=p.scope_id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND n.storage=NEW.storage)
      OR NOT EXISTS (
          SELECT 1 FROM pkg_plan_source x JOIN pkg_snapshot s ON s.id=x.snapshot_id
          JOIN pkg_scope g ON g.id=s.grant_id WHERE x.plan_id=NEW.plan_id
            AND g.root_id=NEW.root_id AND g.auth_version=NEW.auth_version
          UNION ALL SELECT 1 FROM pkg_coverage WHERE plan_id=NEW.plan_id
            AND root_id=NEW.root_id AND auth_version=NEW.auth_version)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_root_evidence WHERE plan_id=NEW.plan_id AND root_id=NEW.root_id)
    BEGIN SELECT RAISE(ABORT, 'invalid root evidence'); END
    """,
    """
    CREATE TRIGGER pkg_root_update BEFORE UPDATE ON pkg_root_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable root evidence'); END
    """,
    """
    CREATE TRIGGER pkg_root_delete BEFORE DELETE ON pkg_root_evidence
    BEGIN SELECT RAISE(ABORT, 'immutable root evidence'); END
    """,
    """
    CREATE TRIGGER pkg_claim_roots AFTER INSERT ON pkg_claim
    WHEN NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id
                     AND (kind<>NEW.kind OR fingerprint<>NEW.fingerprint))
      AND ((SELECT count(*) FROM pkg_root_evidence WHERE plan_id=NEW.plan_id)
             <> (SELECT root_count FROM pkg_plan WHERE id=NEW.plan_id)
        OR EXISTS (
            SELECT g.root_id,g.auth_version FROM pkg_plan_source x JOIN pkg_snapshot s ON s.id=x.snapshot_id
            JOIN pkg_scope g ON g.id=s.grant_id WHERE x.plan_id=NEW.plan_id
            UNION SELECT root_id,auth_version FROM pkg_coverage WHERE plan_id=NEW.plan_id
            EXCEPT SELECT root_id,auth_version FROM pkg_root_evidence WHERE plan_id=NEW.plan_id))
    BEGIN SELECT RAISE(ABORT, 'missing root evidence'); END
    """,
)


# 单组跨包推荐可选存档。V20 报告仍有效，不补造推荐，不释放已有占用。
SCHEMA_V21 = (
    """
    CREATE TABLE pkg_choice_archive (
        plan_id INTEGER PRIMARY KEY,
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        report_digest TEXT NOT NULL,
        evidence_version TEXT NOT NULL CHECK(evidence_version='movie-choice-evidence:v1'),
        evidence_digest TEXT NOT NULL CHECK(typeof(evidence_digest)='text'
            AND length(evidence_digest)=64 AND instr(evidence_digest,char(0))=0
            AND evidence_digest NOT GLOB '*[^0-9a-f]*'),
        expires_at INTEGER NOT NULL CHECK(typeof(expires_at)='integer'),
        payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND 16777216),
        FOREIGN KEY(plan_id,snapshot_id) REFERENCES pkg_movie_evidence(plan_id,snapshot_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_choice_create BEFORE INSERT ON pkg_choice_archive
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_movie_evidence m ON m.plan_id=p.id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL AND p.root_count IS NOT NULL
          AND p.report_version='movie-plan-report:v2' AND p.report_digest=NEW.report_digest
          AND m.snapshot_id=NEW.snapshot_id AND m.object_id=NEW.object_id
          AND p.expires_at<=NEW.expires_at AND NEW.expires_at<=m.expires_at)
      OR EXISTS (SELECT 1 FROM pkg_plan_source WHERE plan_id=NEW.plan_id AND snapshot_id<>NEW.snapshot_id)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_choice_archive WHERE plan_id=NEW.plan_id)
    BEGIN SELECT RAISE(ABORT, 'invalid choice archive'); END
    """,
    """
    CREATE TRIGGER pkg_choice_single_source BEFORE INSERT ON pkg_plan_source
    WHEN EXISTS (SELECT 1 FROM pkg_choice_archive WHERE plan_id=NEW.plan_id)
    BEGIN SELECT RAISE(ABORT, 'sealed choice source'); END
    """,
    """
    CREATE TRIGGER pkg_choice_update BEFORE UPDATE ON pkg_choice_archive
    BEGIN SELECT RAISE(ABORT, 'immutable choice archive'); END
    """,
    """
    CREATE TRIGGER pkg_choice_delete BEFORE DELETE ON pkg_choice_archive
    BEGIN SELECT RAISE(ABORT, 'immutable choice archive'); END
    """,
)


# 未选包只提供比较证据，不进入 pkg_plan_source 或占用。旧存档不补造依赖。
SCHEMA_V22 = (
    """
    CREATE TABLE pkg_choice_dependency (
        plan_id INTEGER NOT NULL REFERENCES pkg_choice_archive(plan_id),
        snapshot_id INTEGER NOT NULL REFERENCES pkg_snapshot(id),
        PRIMARY KEY(plan_id,snapshot_id)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX pkg_dependency_snapshot ON pkg_choice_dependency(snapshot_id,plan_id)",
    """
    CREATE TRIGGER pkg_dependency_create BEFORE INSERT ON pkg_choice_dependency
    WHEN EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_choice_dependency
                 WHERE plan_id=NEW.plan_id AND snapshot_id=NEW.snapshot_id)
      OR NOT EXISTS (
        SELECT 1 FROM pkg_choice_archive a JOIN pkg_plan p ON p.id=a.plan_id
        JOIN pkg_scope g ON g.scope_id=p.scope_id AND g.account_generation=p.account_generation
        JOIN pkg_snapshot s ON s.grant_id=g.id
        WHERE a.plan_id=NEW.plan_id AND p.released_at IS NULL AND g.revoked_at IS NULL
          AND g.role='package' AND s.id=NEW.snapshot_id AND s.id<>a.snapshot_id
          AND s.sealed_at IS NOT NULL AND s.sealed_at<=p.created_at
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
                          AND n.target_id=s.target_id AND n.id>s.id)
    )
    BEGIN SELECT RAISE(ABORT, 'invalid choice dependency'); END
    """,
    """
    CREATE TRIGGER pkg_dependency_update BEFORE UPDATE ON pkg_choice_dependency
    BEGIN SELECT RAISE(ABORT, 'immutable choice dependency'); END
    """,
    """
    CREATE TRIGGER pkg_dependency_delete BEFORE DELETE ON pkg_choice_dependency
    BEGIN SELECT RAISE(ABORT, 'retain choice dependency'); END
    """,
)

# V22 可能已发生重扫或撤权。只处理有明确依赖的活动计划，旧存档不推断。
SCHEMA_V23 = (
    f"""
    {_INVALIDATE} AND EXISTS (
        SELECT 1 FROM pkg_choice_dependency d JOIN pkg_snapshot s ON s.id=d.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id
        WHERE d.plan_id=pkg_plan.id AND (g.revoked_at IS NOT NULL OR EXISTS (
            SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
              AND n.target_id=s.target_id AND n.id>s.id
        ))
    )
    """,
    f"""
    CREATE TRIGGER pkg_dependency_revoke AFTER UPDATE OF revoked_at ON pkg_scope
    WHEN NEW.revoked_at IS NOT NULL
    BEGIN
        {_INVALIDATE} AND id IN (
            SELECT d.plan_id FROM pkg_snapshot s JOIN pkg_choice_dependency d ON d.snapshot_id=s.id
            WHERE s.grant_id=NEW.id
        );
    END
    """,
    f"""
    CREATE TRIGGER pkg_dependency_rescan AFTER INSERT ON pkg_snapshot
    BEGIN
        {_INVALIDATE} AND id IN (
            SELECT d.plan_id FROM pkg_snapshot s JOIN pkg_choice_dependency d ON d.snapshot_id=s.id
            WHERE s.grant_id=NEW.grant_id AND s.target_id=NEW.target_id AND s.id<NEW.id
        );
    END
    """,
)

# V23 的成员没有冻结位置 ID。核对当前路径与修订，位置在计划创建后
# 重新打开时，即使已经改回原名也要求重新计算。
SCHEMA_V24 = (
    f"""
    {_INVALIDATE} AND EXISTS (
        SELECT 1 FROM pkg_choice_dependency d JOIN pkg_snapshot s ON s.id=d.snapshot_id
        JOIN cloud_paths t ON t.id=s.position_id
        WHERE d.plan_id=pkg_plan.id AND (t.until IS NOT NULL OR EXISTS (
            SELECT 1 FROM pkg_member m
            LEFT JOIN cloud_paths p ON p.object_id=m.object_id AND p.until IS NULL
            WHERE m.snapshot_id=s.id AND (
                p.id IS NULL OR p.since>pkg_plan.created_at OR p.revision_id<>m.revision_id
                OR p.parent_provider_id IS NOT m.parent_provider_id OR p.name<>m.name
                OR p.path<>t.path||'/'||m.relative_path
            )
        ))
    )
    """,
    _observation_trigger("dependency_position", "AFTER UPDATE OF until ON cloud_paths", """
        EXISTS (SELECT 1 FROM pkg_choice_dependency d JOIN pkg_snapshot s ON s.id=d.snapshot_id
                WHERE d.plan_id=pkg_plan.id AND (s.position_id=OLD.id OR EXISTS (
                    SELECT 1 FROM pkg_member m
                    WHERE m.snapshot_id=d.snapshot_id AND m.object_id=OLD.object_id
                )))
    """, "OLD.until IS NULL AND NEW.until IS NOT NULL"),
)

# 只匹配未选快照中仍在当前位置的修订。按快照和对象走成员主键。
_DEPENDENCY_REVISION = """
    EXISTS (SELECT 1 FROM pkg_choice_dependency d JOIN pkg_member m ON m.snapshot_id=d.snapshot_id
            WHERE d.plan_id=pkg_plan.id AND m.object_id=(SELECT object_id FROM cloud_paths
                WHERE revision_id={revision} AND until IS NULL) AND m.revision_id={revision})
"""

SCHEMA_V25 = (
    # V24 没有逐成员冻结未选包的摘要来源与校验结果，无法排除中途变化。
    _INVALIDATE + " AND EXISTS (SELECT 1 FROM pkg_choice_dependency WHERE plan_id=pkg_plan.id)",
    _observation_trigger("dependency_digest", "AFTER UPDATE OF sha1_source ON cloud_revisions",
                         _DEPENDENCY_REVISION.format(revision="NEW.id"),
                         "NEW.sha1_source IS NOT OLD.sha1_source"),
    *(_observation_trigger("dependency_" + name, event + " ON cloud_native_checks",
                           _DEPENDENCY_REVISION.format(revision=revision), condition)
      for name, event, revision, condition in (
          ("checked", "AFTER INSERT", "NEW.revision_id", "1"),
          ("outcome", "AFTER UPDATE OF outcome", "NEW.revision_id", "NEW.outcome<>OLD.outcome"),
          ("unchecked", "AFTER DELETE", "OLD.revision_id", "1"),
      )),
)

# 与拟选来源共用清单外成员判据，包括同毫秒换父级的重复观察。
_DEPENDENCY_EXTRA = """
    EXISTS (SELECT 1 FROM pkg_choice_dependency d JOIN pkg_source_extra e ON e.snapshot_id=d.snapshot_id
            WHERE d.plan_id=pkg_plan.id AND e.root_id=NEW.root_id AND e.object_id=NEW.object_id)
"""

SCHEMA_V26 = (
    f"""
    {_INVALIDATE} AND EXISTS (
        SELECT 1 FROM pkg_choice_dependency d JOIN pkg_snapshot s ON s.id=d.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id JOIN cloud_paths t ON t.id=s.position_id
        WHERE d.plan_id=pkg_plan.id AND (
            NOT EXISTS (SELECT 1 FROM cloud_memberships b
                        WHERE b.root_id=g.root_id AND b.object_id=t.object_id)
            OR EXISTS (SELECT 1 FROM pkg_member m WHERE m.snapshot_id=s.id AND NOT EXISTS (
                SELECT 1 FROM cloud_memberships b WHERE b.root_id=g.root_id AND b.object_id=m.object_id
            ))
            OR EXISTS (SELECT 1 FROM pkg_source_extra e WHERE e.snapshot_id=s.id)
        )
    )
    """,
    _observation_trigger("dependency_leave", "BEFORE DELETE ON cloud_memberships", """
        EXISTS (SELECT 1 FROM pkg_choice_dependency d JOIN pkg_snapshot s ON s.id=d.snapshot_id
                JOIN pkg_scope g ON g.id=s.grant_id JOIN cloud_paths t ON t.id=s.position_id
                WHERE d.plan_id=pkg_plan.id AND g.root_id=OLD.root_id AND (
                    t.object_id=OLD.object_id OR EXISTS (SELECT 1 FROM pkg_member m
                        WHERE m.snapshot_id=s.id AND m.object_id=OLD.object_id)
                ))
    """),
    _observation_trigger("dependency_join", "AFTER INSERT ON cloud_memberships", _DEPENDENCY_EXTRA),
    _observation_trigger("dependency_seen", "AFTER UPDATE OF last_seen ON cloud_memberships", _DEPENDENCY_EXTRA),
)

# 拟选包的目录自身不在 pkg_member 中，须按冻结位置及授权根核对归属。
_SOURCE_TARGET = """
    SELECT 1 FROM pkg_plan_source x JOIN pkg_snapshot s ON s.id=x.snapshot_id
    JOIN pkg_scope g ON g.id=s.grant_id JOIN cloud_paths t ON t.id=s.position_id
    WHERE x.plan_id=pkg_plan.id
"""

SCHEMA_V27 = (
    f"""
    {_INVALIDATE} AND EXISTS (
        {_SOURCE_TARGET} AND NOT EXISTS (
            SELECT 1 FROM cloud_memberships b WHERE b.root_id=g.root_id AND b.object_id=t.object_id
        )
    )
    """,
    _observation_trigger("source_target_leave", "BEFORE DELETE ON cloud_memberships",
                         f"EXISTS ({_SOURCE_TARGET} AND g.root_id=OLD.root_id AND t.object_id=OLD.object_id)"),
)


SCHEMA_V28 = (
    """
    CREATE TABLE pkg_review (
        plan_id INTEGER NOT NULL REFERENCES pkg_choice_archive(plan_id),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
        report_version TEXT NOT NULL,
        report_digest TEXT NOT NULL,
        evidence_digest TEXT NOT NULL,
        actor_id INTEGER NOT NULL CHECK(typeof(actor_id)='integer' AND actor_id>0),
        opinion TEXT NOT NULL CHECK(opinion IN ('acknowledged','needs_revision')),
        reason TEXT NOT NULL CHECK(reason IN ('checked','identity','coverage','selection','evidence')),
        reviewed_at INTEGER NOT NULL CHECK(typeof(reviewed_at)='integer'),
        CHECK((opinion='acknowledged')=(reason='checked')),
        PRIMARY KEY(plan_id,revision)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_review_create BEFORE INSERT ON pkg_review
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_plan p JOIN pkg_choice_archive a ON a.plan_id=p.id
        WHERE p.id=NEW.plan_id AND p.released_at IS NULL
          AND p.created_at<=NEW.reviewed_at AND NEW.reviewed_at<p.expires_at
          AND p.report_version=NEW.report_version AND p.report_digest=NEW.report_digest
          AND a.report_digest=NEW.report_digest AND a.evidence_digest=NEW.evidence_digest)
      OR NEW.revision<>1+coalesce((SELECT max(revision) FROM pkg_review WHERE plan_id=NEW.plan_id),0)
      OR NEW.reviewed_at<(SELECT reviewed_at FROM pkg_review WHERE plan_id=NEW.plan_id
                          ORDER BY revision DESC LIMIT 1)
      OR NOT EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id)
      OR EXISTS (SELECT 1 FROM pkg_claim WHERE plan_id=NEW.plan_id AND released_at IS NOT NULL)
    BEGIN SELECT RAISE(ABORT, 'invalid review'); END
    """,
    """
    CREATE TRIGGER pkg_review_update BEFORE UPDATE ON pkg_review
    BEGIN SELECT RAISE(ABORT, 'immutable review'); END
    """,
    """
    CREATE TRIGGER pkg_review_delete BEFORE DELETE ON pkg_review
    BEGIN SELECT RAISE(ABORT, 'immutable review'); END
    """,
)


# 身份异议只阻断本快照的模拟。撤回另记一行，不恢复旧占用。
SCHEMA_V29 = (
    """
    CREATE TABLE pkg_correction (
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        revision_id INTEGER NOT NULL REFERENCES cloud_revisions(id),
        version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>0),
        actor_id INTEGER NOT NULL CHECK(typeof(actor_id)='integer' AND actor_id>0),
        action TEXT NOT NULL CHECK(action IN ('dispute_identity','withdraw')),
        recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>0),
        PRIMARY KEY(snapshot_id,object_id,version),
        FOREIGN KEY(snapshot_id,object_id) REFERENCES pkg_member(snapshot_id,object_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_correction_create BEFORE INSERT ON pkg_correction
    WHEN NOT EXISTS (
        SELECT 1 FROM pkg_member m JOIN pkg_snapshot s ON s.id=m.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id
        WHERE m.snapshot_id=NEW.snapshot_id AND m.object_id=NEW.object_id
          AND m.revision_id=NEW.revision_id AND m.kind='file'
          AND s.sealed_at<=NEW.recorded_at AND g.role='package' AND g.revoked_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
                          AND n.target_id=s.target_id AND n.id>s.id)
    )
    OR NEW.version<>1+coalesce((SELECT max(version) FROM pkg_correction
        WHERE snapshot_id=NEW.snapshot_id AND object_id=NEW.object_id),0)
    OR (NEW.version%2=1)<>(NEW.action='dispute_identity')
    OR NEW.recorded_at<(SELECT recorded_at FROM pkg_correction WHERE snapshot_id=NEW.snapshot_id
                        AND object_id=NEW.object_id AND version=NEW.version-1)
    BEGIN SELECT RAISE(ABORT,'invalid correction'); END
    """,
    """
    CREATE TRIGGER pkg_correction_update BEFORE UPDATE ON pkg_correction
    BEGIN SELECT RAISE(ABORT,'immutable correction'); END
    """,
    """
    CREATE TRIGGER pkg_correction_delete BEFORE DELETE ON pkg_correction
    BEGIN SELECT RAISE(ABORT,'immutable correction'); END
    """,
    "CREATE TRIGGER pkg_correction_release AFTER INSERT ON pkg_correction BEGIN " + _INVALIDATE + """
        AND id IN (SELECT plan_id FROM pkg_plan_source WHERE snapshot_id=NEW.snapshot_id
                   UNION SELECT plan_id FROM pkg_choice_dependency WHERE snapshot_id=NEW.snapshot_id);
    END
    """,
)


# 每次异议最多一条电影替代提案。修订由不可变异议绑定，撤回一并终止提案。
SCHEMA_V30 = (
    """
    CREATE TABLE pkg_movie_replacement (
        snapshot_id INTEGER NOT NULL,
        object_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        actor_id INTEGER NOT NULL CHECK(typeof(actor_id)='integer' AND actor_id>0),
        original_digest TEXT NOT NULL CHECK(length(original_digest)=64
            AND instr(original_digest,char(0))=0 AND original_digest NOT GLOB '*[^0-9a-f]*'),
        source TEXT NOT NULL CHECK(source IN ('tmdb','douban')),
        native_id TEXT NOT NULL CHECK(length(native_id) BETWEEN 1 AND 32
            AND instr(native_id,char(0))=0 AND native_id NOT GLOB '*[^0-9]*' AND native_id NOT LIKE '0%'),
        recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>0),
        PRIMARY KEY(snapshot_id,object_id,version),
        FOREIGN KEY(snapshot_id,object_id,version) REFERENCES pkg_correction(snapshot_id,object_id,version)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER pkg_movie_replacement_create BEFORE INSERT ON pkg_movie_replacement
    WHEN EXISTS (SELECT 1 FROM pkg_movie_replacement WHERE snapshot_id=NEW.snapshot_id
                 AND object_id=NEW.object_id AND version=NEW.version)
    OR NOT EXISTS (
        SELECT 1 FROM pkg_correction c JOIN pkg_snapshot s ON s.id=c.snapshot_id
        JOIN pkg_scope g ON g.id=s.grant_id
        WHERE c.snapshot_id=NEW.snapshot_id AND c.object_id=NEW.object_id AND c.version=NEW.version
          AND c.action='dispute_identity' AND c.recorded_at<=NEW.recorded_at AND g.revoked_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM pkg_correction n WHERE n.snapshot_id=c.snapshot_id
                          AND n.object_id=c.object_id AND n.version>c.version)
          AND NOT EXISTS (SELECT 1 FROM pkg_snapshot n WHERE n.grant_id=s.grant_id
                          AND n.target_id=s.target_id AND n.id>s.id)
    )
    BEGIN SELECT RAISE(ABORT,'invalid movie replacement'); END
    """,
    """
    CREATE TRIGGER pkg_movie_replacement_update BEFORE UPDATE ON pkg_movie_replacement
    BEGIN SELECT RAISE(ABORT,'immutable movie replacement'); END
    """,
    """
    CREATE TRIGGER pkg_movie_replacement_delete BEFORE DELETE ON pkg_movie_replacement
    BEGIN SELECT RAISE(ABORT,'immutable movie replacement'); END
    """,
    """
    CREATE TRIGGER pkg_movie_replacement_time BEFORE INSERT ON pkg_correction
    WHEN NEW.recorded_at<(SELECT recorded_at FROM pkg_movie_replacement WHERE snapshot_id=NEW.snapshot_id
                          AND object_id=NEW.object_id AND version=NEW.version-1)
    BEGIN SELECT RAISE(ABORT,'withdrawal before movie replacement'); END
    """,
)
