"""PT 自动化统一状态机、完整 qB 保种指标、清理审计与分批片单调度数据库迁移（SCHEMA_V31）。"""
from __future__ import annotations

SCHEMA_V31 = (
    # 1. 扩展 torrent_tasks 与 download_samples：补齐上传量、分享率、保种时长、Tracker 域名、标签、分类与保存路径
    "ALTER TABLE torrent_tasks ADD COLUMN tracker_host TEXT",
    "ALTER TABLE torrent_tasks ADD COLUMN tags TEXT",
    "ALTER TABLE torrent_tasks ADD COLUMN category TEXT",
    "ALTER TABLE torrent_tasks ADD COLUMN save_path TEXT",
    "ALTER TABLE torrent_tasks ADD COLUMN uploaded_bytes INTEGER",
    "ALTER TABLE torrent_tasks ADD COLUMN ratio REAL",
    "ALTER TABLE torrent_tasks ADD COLUMN seeding_time_sec INTEGER",
    "ALTER TABLE torrent_tasks ADD COLUMN time_active_sec INTEGER",
    "ALTER TABLE download_samples ADD COLUMN uploaded_bytes INTEGER",
    "ALTER TABLE download_samples ADD COLUMN ratio REAL",
    "ALTER TABLE download_samples ADD COLUMN seeding_time_sec INTEGER",
    "ALTER TABLE download_samples ADD COLUMN time_active_sec INTEGER",
    # 2. 扩展 mp_observations：补齐整理方式（hardlink/move/copy）与原始下载倍率
    "ALTER TABLE mp_observations ADD COLUMN transfer_mode TEXT",
    "ALTER TABLE mp_observations ADD COLUMN raw_volume_factor REAL",
    # 3. PT 自动化配置表
    """
    CREATE TABLE pt_pipeline_config (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    # 4. 统一任务 ID 状态机主表（打通 MP 下载/整理 + qB 种子/保种 + 115 上传/校验 + 正式库账本）
    """
    CREATE TABLE pt_pipeline_tasks (
        pipeline_id TEXT PRIMARY KEY,
        work_key TEXT NOT NULL DEFAULT '',
        media_type TEXT NOT NULL DEFAULT '',
        tmdb_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        year TEXT NOT NULL DEFAULT '',
        downloader TEXT NOT NULL DEFAULT '',
        info_hash TEXT NOT NULL DEFAULT '',
        torrent_task_id INTEGER REFERENCES torrent_tasks(id),
        site_name TEXT NOT NULL DEFAULT '',
        tracker_host TEXT NOT NULL DEFAULT '',
        transfer_mode TEXT NOT NULL DEFAULT '',
        save_path TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'DOWNLOADING',
        total_bytes INTEGER NOT NULL DEFAULT 0,
        downloaded_bytes INTEGER NOT NULL DEFAULT 0,
        uploaded_bytes INTEGER NOT NULL DEFAULT 0,
        ratio REAL NOT NULL DEFAULT 0.0,
        seeding_time_sec INTEGER NOT NULL DEFAULT 0,
        estimated_pt_bytes INTEGER NOT NULL DEFAULT 0,
        retry_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX idx_pt_pipeline_tasks_state ON pt_pipeline_tasks(state, updated_at DESC)",
    "CREATE INDEX idx_pt_pipeline_tasks_site ON pt_pipeline_tasks(site_name)",
    "CREATE UNIQUE INDEX idx_pt_pipeline_tasks_hash ON pt_pipeline_tasks(downloader, info_hash) WHERE info_hash<>''",
    # 5. 统一任务文件级状态与校验明细表
    """
    CREATE TABLE pt_pipeline_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pipeline_id TEXT NOT NULL REFERENCES pt_pipeline_tasks(pipeline_id) ON DELETE CASCADE,
        task_id INTEGER REFERENCES torrent_tasks(id),
        file_key TEXT NOT NULL DEFAULT '',
        local_src_path TEXT NOT NULL DEFAULT '',
        transfer_dest_path TEXT NOT NULL DEFAULT '',
        cloud_path TEXT NOT NULL DEFAULT '',
        strm_path TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        local_sha1 TEXT NOT NULL DEFAULT '',
        cloud_sha1 TEXT NOT NULL DEFAULT '',
        cloud_size INTEGER NOT NULL DEFAULT 0,
        cloud_fileid TEXT NOT NULL DEFAULT '',
        cloud_pickcode TEXT NOT NULL DEFAULT '',
        upload_status TEXT NOT NULL DEFAULT 'PENDING',
        verify_status TEXT NOT NULL DEFAULT 'PENDING',
        verify_detail_json TEXT NOT NULL DEFAULT '{}',
        strm_ok INTEGER NOT NULL DEFAULT 0,
        ffprobe_ok INTEGER NOT NULL DEFAULT 0,
        meta_ok INTEGER NOT NULL DEFAULT 0,
        local_cleaned INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'PENDING',
        updated_at INTEGER NOT NULL,
        UNIQUE(pipeline_id, file_key)
    )
    """,
    "CREATE INDEX idx_pt_pipeline_files_pipeline ON pt_pipeline_files(pipeline_id, state)",
    # 6. 安全清理 Dry-Run 与真实执行审计记录表（区分逻辑删除大小与实际释放磁盘空间）
    """
    CREATE TABLE pt_cleanup_runs (
        run_id TEXT PRIMARY KEY,
        phase TEXT NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        eligible_count INTEGER NOT NULL DEFAULT 0,
        cleaned_count INTEGER NOT NULL DEFAULT 0,
        blocked_count INTEGER NOT NULL DEFAULT 0,
        logical_bytes INTEGER NOT NULL DEFAULT 0,
        freed_bytes INTEGER NOT NULL DEFAULT 0,
        detail_json TEXT NOT NULL DEFAULT '[]',
        created_at INTEGER NOT NULL
    )
    """,
    # 7. 分批自动订阅片单队列（豆瓣 Top / 高分影视 / TMDB 批量导入）
    """
    CREATE TABLE pt_batch_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL DEFAULT 'manual',
        media_type TEXT NOT NULL,
        tmdb_id TEXT NOT NULL,
        douban_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        year INTEGER,
        rating REAL,
        priority INTEGER NOT NULL DEFAULT 100,
        status TEXT NOT NULL DEFAULT 'QUEUED',
        skip_reason TEXT NOT NULL DEFAULT '',
        subscribe_id INTEGER,
        submitted_at INTEGER,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        UNIQUE(media_type, tmdb_id)
    )
    """,
    "CREATE INDEX idx_pt_batch_queue_status ON pt_batch_queue(status, priority ASC, id ASC)",
)

# 记录最近一次成功完整核验时间。该时间与任务同步时间分离，避免每次刷新把清理冷却重置。
SCHEMA_V32 = (
    "ALTER TABLE pt_pipeline_tasks ADD COLUMN verified_at INTEGER NOT NULL DEFAULT 0",
)

# 调度队列原子认领与短租约，防止后台周期和手动调度重复提交同一项目。
SCHEMA_V33 = (
    "ALTER TABLE pt_batch_queue ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pt_batch_queue ADD COLUMN claim_until INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE pt_batch_queue ADD COLUMN claim_error TEXT NOT NULL DEFAULT ''",
)
