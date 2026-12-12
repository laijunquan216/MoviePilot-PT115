"""V5 增量表。V1–V4 的观察表和数据保持原样。"""

SCHEMA_V5 = (
    """
    CREATE TABLE cloud_scopes (
        id INTEGER PRIMARY KEY,
        storage TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE cloud_roots (
        id INTEGER PRIMARY KEY,
        scope_id INTEGER NOT NULL REFERENCES cloud_scopes(id),
        provider_id TEXT NOT NULL,
        path TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('library','package','pt')),
        strm_root TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        UNIQUE(scope_id, provider_id, role)
    )
    """,
    """
    CREATE TABLE cloud_objects (
        id INTEGER PRIMARY KEY,
        scope_id INTEGER NOT NULL REFERENCES cloud_scopes(id),
        provider_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('file','dir')),
        original_path TEXT NOT NULL,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        UNIQUE(scope_id, provider_id)
    )
    """,
    """
    CREATE TABLE cloud_revisions (
        id INTEGER PRIMARY KEY,
        object_id INTEGER NOT NULL REFERENCES cloud_objects(id),
        fingerprint TEXT NOT NULL,
        size INTEGER CHECK(size IS NULL OR size>=0),
        modified INTEGER,
        sha1 TEXT CHECK(sha1 IS NULL OR length(sha1)=40),
        pickcode TEXT,
        observed_at INTEGER NOT NULL,
        UNIQUE(object_id, fingerprint)
    )
    """,
    "CREATE INDEX cloud_digest ON cloud_revisions(sha1,size) WHERE sha1 IS NOT NULL",
    """
    CREATE TABLE cloud_paths (
        id INTEGER PRIMARY KEY,
        object_id INTEGER NOT NULL REFERENCES cloud_objects(id),
        revision_id INTEGER NOT NULL REFERENCES cloud_revisions(id),
        path TEXT NOT NULL,
        parent_provider_id TEXT,
        name TEXT NOT NULL,
        since INTEGER NOT NULL,
        until INTEGER
    )
    """,
    "CREATE UNIQUE INDEX cloud_current_path ON cloud_paths(object_id) WHERE until IS NULL",
    "CREATE INDEX cloud_path_lookup ON cloud_paths(path) WHERE until IS NULL",
    """
    CREATE TABLE cloud_memberships (
        root_id INTEGER NOT NULL REFERENCES cloud_roots(id),
        object_id INTEGER NOT NULL REFERENCES cloud_objects(id),
        last_seen INTEGER NOT NULL,
        PRIMARY KEY(root_id, object_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE cloud_scans (
        id INTEGER PRIMARY KEY,
        root_id INTEGER NOT NULL REFERENCES cloud_roots(id),
        target_id TEXT NOT NULL,
        target_path TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('incremental','rescan')),
        state TEXT NOT NULL CHECK(state IN ('queued','running','complete','partial','failed','cancelled')),
        requested_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        problem TEXT
    )
    """,
    """CREATE UNIQUE INDEX cloud_active_scan ON cloud_scans(root_id,target_id)
       WHERE state IN ('queued','running')""",
    """
    CREATE TABLE cloud_scan_dirs (
        scan_id INTEGER NOT NULL REFERENCES cloud_scans(id),
        provider_id TEXT NOT NULL,
        path TEXT NOT NULL,
        cursor TEXT,
        snapshot TEXT,
        expected INTEGER,
        observed INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        retry_at INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK(state IN ('queued','complete','partial')),
        problem TEXT,
        PRIMARY KEY(scan_id,provider_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE cloud_scan_entries (
        scan_id INTEGER NOT NULL,
        directory_id TEXT NOT NULL,
        provider_id TEXT NOT NULL,
        PRIMARY KEY(scan_id,directory_id,provider_id),
        FOREIGN KEY(scan_id,directory_id) REFERENCES cloud_scan_dirs(scan_id,provider_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE cloud_links (
        id INTEGER PRIMARY KEY,
        revision_id INTEGER NOT NULL REFERENCES cloud_revisions(id),
        kind TEXT NOT NULL CHECK(kind IN ('pt_upload','strm')),
        reference TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('candidate','verified','unknown','mismatch')),
        checked_at INTEGER NOT NULL,
        UNIQUE(revision_id,kind,reference)
    )
    """,
    """
    CREATE TABLE cloud_verifications (
        link_id INTEGER NOT NULL REFERENCES cloud_links(id),
        check_kind TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK(outcome IN ('pass','fail','unknown')),
        reason TEXT NOT NULL,
        checked_at INTEGER NOT NULL,
        PRIMARY KEY(link_id,check_kind)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE cloud_media_facts (
        revision_id INTEGER NOT NULL REFERENCES cloud_revisions(id),
        field TEXT NOT NULL,
        value TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        PRIMARY KEY(revision_id,field)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX cloud_fact_search ON cloud_media_facts(field,value)",
)


SCHEMA_V6 = (
    """
    CREATE TABLE cloud_scope_accounts (
        scope_id INTEGER PRIMARY KEY REFERENCES cloud_scopes(id),
        account_fingerprint TEXT NOT NULL,
        verified_at INTEGER NOT NULL,
        invalidated INTEGER NOT NULL DEFAULT 0
    )
    """,
    "ALTER TABLE cloud_revisions ADD COLUMN sha1_source TEXT",
    "ALTER TABLE cloud_revisions ADD COLUMN sha1_checked_at INTEGER",
    "ALTER TABLE cloud_scans ADD COLUMN request_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE cloud_scans ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE cloud_scan_dirs ADD COLUMN files INTEGER",
    "ALTER TABLE cloud_scan_dirs ADD COLUMN bytes_known TEXT",
    "ALTER TABLE cloud_scan_dirs ADD COLUMN unknown_sizes INTEGER",
)

SCHEMA_V7 = (
    """
    CREATE TABLE cloud_native_scopes (
        scope_id INTEGER PRIMARY KEY REFERENCES cloud_scopes(id),
        storage TEXT NOT NULL UNIQUE
    )
    """,
    "ALTER TABLE cloud_scans ADD COLUMN coverage_level INTEGER NOT NULL DEFAULT 0 CHECK(coverage_level BETWEEN 0 AND 3)",
    "ALTER TABLE cloud_scans ADD COLUMN paused INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE cloud_scans ADD COLUMN native_requests INTEGER NOT NULL DEFAULT 0",
    """
    CREATE TABLE cloud_native_pages (
        scan_id INTEGER NOT NULL,
        directory_id TEXT NOT NULL,
        page_offset INTEGER NOT NULL,
        page_limit INTEGER NOT NULL,
        total INTEGER NOT NULL,
        entry_count INTEGER NOT NULL,
        terminal INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        PRIMARY KEY(scan_id,directory_id,page_offset),
        FOREIGN KEY(scan_id,directory_id) REFERENCES cloud_scan_dirs(scan_id,provider_id)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX cloud_scan_seen_by_object ON cloud_scan_entries(scan_id,provider_id)",
    """
    CREATE TABLE cloud_native_checks (
        revision_id INTEGER PRIMARY KEY REFERENCES cloud_revisions(id),
        outcome TEXT NOT NULL CHECK(outcome IN ('matched','detail_only','unknown','mismatch')),
        checked_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE cloud_native_diagnostics (
        id INTEGER PRIMARY KEY,
        scope_id INTEGER NOT NULL REFERENCES cloud_scopes(id),
        scan_id INTEGER REFERENCES cloud_scans(id),
        reason TEXT NOT NULL,
        checked_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX cloud_native_diagnostic_reason ON cloud_native_diagnostics(reason,id)",
)
