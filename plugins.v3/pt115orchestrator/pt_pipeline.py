"""PT 自动化统一任务 ID 状态机、默认配置、站点贡献统计与失败聚合重试引擎（Phase P1）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path, PurePosixPath
from time import time
from typing import Any

from .presentation import VIDEO

VALID_PIPELINE_STATES = (
    "SUBSCRIBED",
    "DOWNLOADING",
    "DOWNLOADED",
    "TRANSFERRED",
    "UPLOADING",
    "UPLOADED",
    "VERIFYING",
    "VERIFIED",
    "LOCAL_CLEANED",
    "SEEDING",
    "TORRENT_CLEANED",
    "FAILED",
    "BLOCKED",
)


@dataclass(frozen=True)
class PtAutomationConfig:
    """PT 自动化全链路默认配置（所有危险操作默认关闭 / Dry-Run / 暂停）。"""

    cleanup_enabled: bool = False
    cleanup_dry_run: bool = True
    schedule_enabled: bool = False
    schedule_paused: bool = True
    min_seed_hours: float = 168.0
    seed_buffer_hours: float = 2.0
    min_ratio: float = 0.0
    site_seed_rules: dict[str, dict[str, float]] = field(default_factory=dict)
    min_free_disk_gb: float = 150.0
    max_concurrent_downloads: int = 5
    max_inflight_tasks: int = 10
    pt_monthly_budget_gb: float = 0.0
    download_root_path: str = ""
    observe_all_qb_torrents: bool = True
    count_ordinary_1x: bool = True
    delay_cleanup_minutes: int = 30
    site_whitelist: list[str] = field(default_factory=list)
    batch_submit_size: int = 3

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PtAutomationConfig":
        raw = data if isinstance(data, dict) else {}
        site_rules: dict[str, dict[str, float]] = {}
        if isinstance(raw.get("site_seed_rules"), dict):
            for site, rule in raw["site_seed_rules"].items():
                sname = str(site or "").strip()
                if not sname or not isinstance(rule, dict):
                    continue
                entry: dict[str, float] = {}
                if rule.get("min_seed_hours") is not None:
                    entry["min_seed_hours"] = max(0.0, float(rule["min_seed_hours"]))
                if rule.get("min_ratio") is not None:
                    entry["min_ratio"] = max(0.0, float(rule["min_ratio"]))
                if entry:
                    site_rules[sname] = entry

        whitelist = [
            str(s).strip()
            for s in (raw.get("site_whitelist") or [])
            if str(s).strip()
        ] if isinstance(raw.get("site_whitelist"), list) else []

        return cls(
            cleanup_enabled=bool(raw.get("cleanup_enabled", False)),
            cleanup_dry_run=bool(raw.get("cleanup_dry_run", True)),
            schedule_enabled=bool(raw.get("schedule_enabled", False)),
            schedule_paused=bool(raw.get("schedule_paused", True)),
            min_seed_hours=max(0.0, float(raw.get("min_seed_hours", 168.0) or 0.0)),
            seed_buffer_hours=max(0.0, float(raw.get("seed_buffer_hours", 2.0) or 0.0)),
            min_ratio=max(0.0, float(raw.get("min_ratio", 0.0) or 0.0)),
            site_seed_rules=site_rules,
            min_free_disk_gb=max(1.0, float(raw.get("min_free_disk_gb", 150.0) or 150.0)),
            max_concurrent_downloads=max(1, min(50, int(raw.get("max_concurrent_downloads", 5) or 5))),
            max_inflight_tasks=max(1, min(200, int(raw.get("max_inflight_tasks", 10) or 10))),
            pt_monthly_budget_gb=max(0.0, float(raw.get("pt_monthly_budget_gb", 0.0) or 0.0)),
            download_root_path=str(raw.get("download_root_path") or "").strip(),
            observe_all_qb_torrents=bool(raw.get("observe_all_qb_torrents", True)),
            count_ordinary_1x=bool(raw.get("count_ordinary_1x", True)),
            delay_cleanup_minutes=max(0, int(raw.get("delay_cleanup_minutes", 30) or 0)),
            site_whitelist=whitelist,
            batch_submit_size=max(1, min(20, int(raw.get("batch_submit_size", 3) or 3))),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def required_seed_seconds(self, site_name: str) -> int:
        rule = self.site_seed_rules.get(str(site_name or "").strip()) or {}
        hours = float(rule.get("min_seed_hours", self.min_seed_hours))
        return int(round((hours + self.seed_buffer_hours) * 3600))

    def required_ratio(self, site_name: str) -> float:
        rule = self.site_seed_rules.get(str(site_name or "").strip()) or {}
        return float(rule.get("min_ratio", self.min_ratio))


def _table_exists(db, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def load_pt_config(store) -> PtAutomationConfig:
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_config"):
            return PtAutomationConfig()
        row = db.execute(
            "SELECT value_json FROM pt_pipeline_config WHERE key='default'"
        ).fetchone()
    if not row or not row["value_json"]:
        return PtAutomationConfig()
    try:
        return PtAutomationConfig.from_dict(json.loads(row["value_json"]))
    except Exception:
        return PtAutomationConfig()


def save_pt_config(store, payload: dict[str, Any], *, now: int | None = None) -> PtAutomationConfig:
    cfg = PtAutomationConfig.from_dict(payload)
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        db.execute(
            """
            INSERT INTO pt_pipeline_config(key, value_json, updated_at)
            VALUES ('default', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """,
            (json.dumps(cfg.to_dict(), ensure_ascii=False), stamp),
        )
    return cfg


def _derive_work_key(media_type: str, tmdb_id: str) -> str:
    mt = "tv" if ("剧" in str(media_type or "") or str(media_type or "").lower() == "tv") else ("movie" if media_type else "")
    tid = str(tmdb_id or "").strip()
    if mt and tid:
        return f"{mt}:{tid}"
    return ""


def _compute_estimated_pt(db, task_id: int, downloader: str, info_hash: str, downloaded: int, *, count_ordinary_1x: bool) -> int:
    known_row = db.execute(
        """
        SELECT COALESCE(SUM(u.estimated_bytes), 0) AS est,
               COALESCE(SUM(u.estimated_remainder), 0) AS rem,
               COUNT(*) AS cnt
        FROM download_samples s JOIN pt_usage u ON u.sample_id=s.id
        WHERE s.task_id=? AND u.attribution='known'
        """,
        (task_id,),
    ).fetchone()
    if known_row and int(known_row["cnt"] or 0) > 0:
        return int(known_row["est"] or 0) + int(known_row["rem"] or 0) // 1_000_000

    obs = db.execute(
        """
        SELECT multiplier_ppm, raw_volume_factor FROM mp_observations
        WHERE kind='download' AND downloader=? AND info_hash=?
        ORDER BY first_observed DESC LIMIT 1
        """,
        (downloader, info_hash),
    ).fetchone()
    if obs is None or downloaded <= 0:
        return 0
    if obs["multiplier_ppm"] is not None:
        return (downloaded * int(obs["multiplier_ppm"])) // 1_000_000
    if count_ordinary_1x and obs["raw_volume_factor"] is not None:
        return int(round(downloaded * float(obs["raw_volume_factor"])))
    return 0


def sync_pipeline_state(store, *, now: int | None = None) -> dict[str, Any]:
    """将 mp_observations + torrent_tasks + task_files + upload_attempts 同步汇聚至统一状态机表。"""
    stamp = int(time() * 1000) if now is None else int(now)
    cfg = load_pt_config(store)
    synced_tasks = 0
    synced_files = 0

    with store.write() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {"synced_tasks": 0, "synced_files": 0, "real_115_writes": 0}

        tasks = db.execute(
            """
            SELECT t.*, s.revision, s.total_bytes, s.selected_bytes, s.completed_bytes, s.downloaded_bytes
            FROM torrent_tasks t
            LEFT JOIN download_samples s ON s.id=(
                SELECT max(id) FROM download_samples WHERE task_id=t.id
            )
            WHERE t.id=(
                SELECT max(t2.id) FROM torrent_tasks t2
                WHERE t2.downloader=t.downloader AND t2.info_hash=t.info_hash
            )
            ORDER BY t.last_seen DESC
            """
        ).fetchall()

        for t in tasks:
            downloader = str(t["downloader"] or "")
            info_hash = str(t["info_hash"] or "")
            pipeline_id = f"pt:{downloader}:{info_hash}"
            task_id = int(t["id"])
            revision = int(t["revision"] or 1)

            dl_obs = db.execute(
                """
                SELECT * FROM mp_observations
                WHERE kind='download' AND downloader=? AND info_hash=?
                ORDER BY first_observed DESC LIMIT 1
                """,
                (downloader, info_hash),
            ).fetchone()
            tr_obs = db.execute(
                """
                SELECT * FROM mp_observations
                WHERE kind='transfer' AND (downloader=? OR downloader IS NULL) AND info_hash=?
                ORDER BY COALESCE(occurred_at, first_observed) DESC LIMIT 1
                """,
                (downloader, info_hash),
            ).fetchone()

            raw_mtype = str((dl_obs["media_type"] if dl_obs else None) or (tr_obs["media_type"] if tr_obs else None) or "")
            media_type = "tv" if ("剧" in raw_mtype or raw_mtype.lower() == "tv") else ("movie" if raw_mtype else "")
            tmdb_id = str((dl_obs["media_id"] if dl_obs else None) or (tr_obs["media_id"] if tr_obs else None) or "")
            title = str(
                (dl_obs["title"] if dl_obs and dl_obs["title"] else None)
                or (tr_obs["title"] if tr_obs and tr_obs["title"] else None)
                or t["title"]
                or info_hash[:12]
            )
            year = str((dl_obs["year"] if dl_obs and dl_obs["year"] else None) or (tr_obs["year"] if tr_obs and tr_obs["year"] else None) or "")
            site_name = str(
                (dl_obs["site_name"] if dl_obs and dl_obs["site_name"] else None)
                or t["tracker_host"]
                or "未知站点"
            )
            tracker_host = str(t["tracker_host"] or "")
            transfer_mode = str((tr_obs["transfer_mode"] if tr_obs and tr_obs["transfer_mode"] else "") or "")
            save_path = str(t["save_path"] or "")
            work_key = _derive_work_key(media_type, tmdb_id)

            total_bytes = int(t["total_bytes"] or 0)
            downloaded_bytes = int(t["downloaded_bytes"] or t["completed_bytes"] or 0)
            uploaded_bytes = int(t["uploaded_bytes"] or 0)
            ratio = float(t["ratio"] or 0.0)
            seeding_time_sec = int(t["seeding_time_sec"] or 0)
            estimated_pt_bytes = _compute_estimated_pt(
                db, task_id, downloader, info_hash, downloaded_bytes, count_ordinary_1x=cfg.count_ordinary_1x,
            )

            existing_pt = db.execute(
                "SELECT state, retry_count, last_error FROM pt_pipeline_tasks WHERE pipeline_id=?",
                (pipeline_id,),
            ).fetchone()
            prev_state = str(existing_pt["state"]) if existing_pt else ""
            last_error = str(existing_pt["last_error"]) if existing_pt else ""

            # 汇总文件级上传/整理/校验状态
            file_rows = db.execute(
                "SELECT * FROM task_files WHERE task_id=? AND revision=? ORDER BY file_key ASC",
                (task_id, revision),
            ).fetchall()

            video_file_states: list[str] = []
            pending_file_rows: list[tuple[Any, ...]] = []
            for f in file_rows:
                fname = str(f["name"] or "")
                is_video = PurePosixPath(fname).suffix.lower() in VIDEO
                if not f["selected"] or not is_video:
                    continue
                fkey = str(f["file_key"])
                local_src = str(f["full_path"] or "")
                f_size = int(f["size"] or 0)

                f_tr = db.execute(
                    """
                    SELECT dest, success, transfer_mode FROM mp_observations
                    WHERE kind='transfer' AND src=?
                    ORDER BY COALESCE(occurred_at, first_observed) DESC LIMIT 1
                    """,
                    (local_src,),
                ).fetchone() if local_src else None
                tr_dest = str(f_tr["dest"] or "") if f_tr else ""
                if f_tr and f_tr["transfer_mode"] and not transfer_mode:
                    transfer_mode = str(f_tr["transfer_mode"])

                attempt = db.execute(
                    """
                    SELECT * FROM upload_attempts
                    WHERE task_id=? AND file_key=? AND revision=?
                    ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                    """,
                    (task_id, fkey, revision),
                ).fetchone()
                if attempt is None and tr_dest:
                    attempt = db.execute(
                        """
                        SELECT * FROM upload_attempts
                        WHERE src=?
                        ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC LIMIT 1
                        """,
                        (tr_dest,),
                    ).fetchone()

                upload_status = str(attempt["result"]) if attempt else ("PENDING" if f["complete"] else "WAITING")
                cloud_path = str(attempt["dest"] or "") if attempt else ""

                old_pf = db.execute(
                    "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? AND file_key=?",
                    (pipeline_id, fkey),
                ).fetchone()
                verify_status = str(old_pf["verify_status"]) if old_pf else "PENDING"
                local_cleaned = int(old_pf["local_cleaned"]) if old_pf else 0

                if local_cleaned:
                    f_state = "LOCAL_CLEANED"
                elif verify_status == "VERIFIED":
                    f_state = "VERIFIED"
                elif verify_status == "FAILED":
                    f_state = "FAILED"
                elif upload_status == "SUCCESS":
                    f_state = "UPLOADED"
                elif upload_status in ("FAILED", "TIMED_OUT"):
                    f_state = "FAILED"
                elif upload_status == "UPLOADING":
                    f_state = "UPLOADING"
                elif f_tr and f_tr["success"] == 1:
                    f_state = "TRANSFERRED"
                elif f_tr and f_tr["success"] == 0:
                    f_state = "FAILED"
                elif f["complete"]:
                    f_state = "DOWNLOADED"
                else:
                    f_state = "DOWNLOADING"

                video_file_states.append(f_state)
                pending_file_rows.append((
                    pipeline_id, task_id, fkey, local_src, tr_dest,
                    cloud_path, f_size, upload_status, verify_status, f_state, stamp,
                ))

            # 推导任务级状态机（绝不用单文件成功代表整任务成功）
            qb_status = str(t["status"] or "UNKNOWN")
            if prev_state == "TORRENT_CLEANED" and qb_status == "MISSING":
                task_state = "TORRENT_CLEANED"
            elif qb_status == "ERROR":
                task_state = "FAILED"
                last_error = "qBittorrent 任务状态异常 (ERROR)"
            elif tr_obs and tr_obs["success"] == 0 and not video_file_states:
                task_state = "FAILED"
                last_error = "MoviePilot 媒体整理失败"
            elif video_file_states and any(s == "FAILED" for s in video_file_states):
                task_state = "FAILED"
                last_error = last_error or "存在上传或校验失败的媒体文件"
            elif video_file_states and all(s == "LOCAL_CLEANED" for s in video_file_states):
                task_state = "SEEDING" if qb_status in ("COMPLETE", "SELECTION_COMPLETE") else "LOCAL_CLEANED"
            elif video_file_states and all(s in ("VERIFIED", "LOCAL_CLEANED") for s in video_file_states):
                task_state = "VERIFIED"
            elif video_file_states and all(s in ("UPLOADED", "VERIFIED", "LOCAL_CLEANED") for s in video_file_states):
                task_state = "UPLOADED"
            elif video_file_states and any(s == "UPLOADING" for s in video_file_states):
                task_state = "UPLOADING"
            elif (video_file_states and all(s in ("TRANSFERRED", "UPLOADING", "UPLOADED", "VERIFIED", "LOCAL_CLEANED") for s in video_file_states)) or (tr_obs and tr_obs["success"] == 1):
                task_state = "TRANSFERRED"
            elif qb_status in ("COMPLETE", "SELECTION_COMPLETE"):
                task_state = "DOWNLOADED"
            else:
                task_state = "DOWNLOADING"

            db.execute(
                """
                INSERT INTO pt_pipeline_tasks(
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, torrent_task_id, site_name, tracker_host,
                    transfer_mode, save_path, state, total_bytes, downloaded_bytes,
                    uploaded_bytes, ratio, seeding_time_sec, estimated_pt_bytes,
                    retry_count, last_error, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
                ON CONFLICT(pipeline_id) DO UPDATE SET
                    work_key=CASE WHEN excluded.work_key<>'' THEN excluded.work_key ELSE pt_pipeline_tasks.work_key END,
                    media_type=CASE WHEN excluded.media_type<>'' THEN excluded.media_type ELSE pt_pipeline_tasks.media_type END,
                    tmdb_id=CASE WHEN excluded.tmdb_id<>'' THEN excluded.tmdb_id ELSE pt_pipeline_tasks.tmdb_id END,
                    title=excluded.title,
                    year=CASE WHEN excluded.year<>'' THEN excluded.year ELSE pt_pipeline_tasks.year END,
                    torrent_task_id=excluded.torrent_task_id,
                    site_name=excluded.site_name,
                    tracker_host=CASE WHEN excluded.tracker_host<>'' THEN excluded.tracker_host ELSE pt_pipeline_tasks.tracker_host END,
                    transfer_mode=CASE WHEN excluded.transfer_mode<>'' THEN excluded.transfer_mode ELSE pt_pipeline_tasks.transfer_mode END,
                    save_path=CASE WHEN excluded.save_path<>'' THEN excluded.save_path ELSE pt_pipeline_tasks.save_path END,
                    state=excluded.state,
                    total_bytes=excluded.total_bytes,
                    downloaded_bytes=excluded.downloaded_bytes,
                    uploaded_bytes=excluded.uploaded_bytes,
                    ratio=excluded.ratio,
                    seeding_time_sec=excluded.seeding_time_sec,
                    estimated_pt_bytes=excluded.estimated_pt_bytes,
                    last_error=CASE WHEN excluded.state='FAILED' THEN excluded.last_error ELSE '' END,
                    updated_at=excluded.updated_at
                """,
                (
                    pipeline_id, work_key, media_type, tmdb_id, title, year,
                    downloader, info_hash, task_id, site_name, tracker_host,
                    transfer_mode, save_path, task_state, total_bytes, downloaded_bytes,
                    uploaded_bytes, ratio, seeding_time_sec, estimated_pt_bytes,
                    last_error if task_state == "FAILED" else "", stamp, stamp,
                ),
            )
            for pf_params in pending_file_rows:
                db.execute(
                    """
                    INSERT INTO pt_pipeline_files(
                        pipeline_id, task_id, file_key, local_src_path, transfer_dest_path,
                        cloud_path, size, upload_status, verify_status, state, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(pipeline_id, file_key) DO UPDATE SET
                        task_id=excluded.task_id,
                        local_src_path=CASE WHEN excluded.local_src_path<>'' THEN excluded.local_src_path ELSE pt_pipeline_files.local_src_path END,
                        transfer_dest_path=CASE WHEN excluded.transfer_dest_path<>'' THEN excluded.transfer_dest_path ELSE pt_pipeline_files.transfer_dest_path END,
                        cloud_path=CASE WHEN excluded.cloud_path<>'' THEN excluded.cloud_path ELSE pt_pipeline_files.cloud_path END,
                        size=CASE WHEN excluded.size>0 THEN excluded.size ELSE pt_pipeline_files.size END,
                        upload_status=excluded.upload_status,
                        state=excluded.state,
                        updated_at=excluded.updated_at
                    """,
                    pf_params,
                )
                synced_files += 1
            synced_tasks += 1

    return {"synced_tasks": synced_tasks, "synced_files": synced_files, "real_115_writes": 0}


def get_site_contribution_stats(store, *, days: int = 0) -> dict[str, Any]:
    """按 PT 站点聚合任务数、下载量、上传量、分享率、预计消耗、平均保种时长及本地空间释放统计。"""
    days_int = max(0, int(days or 0))
    cutoff_ms = int(time() * 1000) - days_int * 86400 * 1000 if days_int > 0 else 0
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {
                "summary": {
                    "site_count": 0, "task_count": 0, "seeding_count": 0,
                    "verified_count": 0, "failed_count": 0, "local_cleaned_count": 0,
                    "torrent_cleaned_count": 0, "total_size_bytes": 0,
                    "downloaded_bytes": 0, "uploaded_bytes": 0, "overall_ratio": 0.0,
                    "estimated_pt_usage_bytes": 0, "free_download_bytes": 0,
                    "discount_download_bytes": 0, "logical_cleanup_bytes": 0,
                    "actual_freed_bytes": 0, "cleanup_run_count": 0,
                },
                "sites": [],
                "state_counts": {},
                "days": days_int,
                "real_115_writes": 0,
            }
        if cutoff_ms > 0:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM pt_pipeline_tasks WHERE updated_at >= ?",
                    (cutoff_ms,),
                ).fetchall()
            ]
        else:
            rows = [dict(r) for r in db.execute("SELECT * FROM pt_pipeline_tasks").fetchall()]
        cleanup_totals = db.execute(
            """
            SELECT COUNT(*) AS run_cnt,
                   COALESCE(SUM(logical_bytes), 0) AS logical_b,
                   COALESCE(SUM(freed_bytes), 0) AS freed_b
            FROM pt_cleanup_runs WHERE mode='live'
            """
        ).fetchone()

    state_counts: dict[str, int] = {}
    by_site: dict[str, dict[str, Any]] = {}
    total_size = 0
    total_dl = 0
    total_ul = 0
    total_est = 0
    total_free = 0
    total_discount = 0
    seeding_cnt = 0
    verified_cnt = 0
    failed_cnt = 0
    local_cleaned_cnt = 0
    torrent_cleaned_cnt = 0

    for r in rows:
        st = str(r.get("state") or "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1
        sz = int(r.get("total_bytes") or 0)
        dl = int(r.get("downloaded_bytes") or 0)
        ul = int(r.get("uploaded_bytes") or 0)
        est = int(r.get("estimated_pt_bytes") or 0)
        seed_sec = int(r.get("seeding_time_sec") or 0)
        free_b = dl if (dl > 0 and est == 0) else 0
        discount_b = dl if (0 < est < dl) else 0

        total_size += sz
        total_dl += dl
        total_ul += ul
        total_est += est
        total_free += free_b
        total_discount += discount_b
        if st in ("SEEDING", "LOCAL_CLEANED", "VERIFIED", "UPLOADED", "TRANSFERRED", "DOWNLOADED") and seed_sec > 0:
            seeding_cnt += 1
        if st in ("VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"):
            verified_cnt += 1
        if st == "LOCAL_CLEANED":
            local_cleaned_cnt += 1
        if st == "TORRENT_CLEANED":
            torrent_cleaned_cnt += 1
        if st in ("FAILED", "BLOCKED"):
            failed_cnt += 1

        sname = str(r.get("site_name") or r.get("tracker_host") or "未知站点")
        bucket = by_site.setdefault(sname, {
            "site_name": sname,
            "task_count": 0,
            "seeding_count": 0,
            "failed_count": 0,
            "total_size_bytes": 0,
            "downloaded_bytes": 0,
            "uploaded_bytes": 0,
            "estimated_pt_usage_bytes": 0,
            "free_download_bytes": 0,
            "discount_download_bytes": 0,
            "seed_time_sum_sec": 0,
        })
        bucket["task_count"] += 1
        if seed_sec > 0 and st != "TORRENT_CLEANED":
            bucket["seeding_count"] += 1
        if st in ("FAILED", "BLOCKED"):
            bucket["failed_count"] += 1
        bucket["total_size_bytes"] += sz
        bucket["downloaded_bytes"] += dl
        bucket["uploaded_bytes"] += ul
        bucket["estimated_pt_usage_bytes"] += est
        bucket["free_download_bytes"] += free_b
        bucket["discount_download_bytes"] += discount_b
        bucket["seed_time_sum_sec"] += seed_sec

    sites: list[dict[str, Any]] = []
    for b in by_site.values():
        cnt = max(1, b["task_count"])
        b_dl = b["downloaded_bytes"]
        b_ul = b["uploaded_bytes"]
        ratio = round(b_ul / b_dl, 3) if b_dl > 0 else 0.0
        sites.append({
            "site_name": b["site_name"],
            "task_count": b["task_count"],
            "seeding_count": b["seeding_count"],
            "failed_count": b["failed_count"],
            "total_size_bytes": b["total_size_bytes"],
            "downloaded_bytes": b_dl,
            "uploaded_bytes": b_ul,
            "estimated_pt_usage_bytes": b["estimated_pt_usage_bytes"],
            "free_download_bytes": b["free_download_bytes"],
            "discount_download_bytes": b["discount_download_bytes"],
            "ratio": ratio,
            "avg_ratio": ratio,
            "avg_seed_hours": round((b["seed_time_sum_sec"] / cnt) / 3600.0, 1),
            "total_seed_hours": round(b["seed_time_sum_sec"] / 3600.0, 1),
        })
    sites.sort(key=lambda x: (-x["uploaded_bytes"], -x["downloaded_bytes"], x["site_name"]))

    return {
        "summary": {
            "site_count": len(sites),
            "task_count": len(rows),
            "seeding_count": seeding_cnt,
            "verified_count": verified_cnt,
            "failed_count": failed_cnt,
            "local_cleaned_count": local_cleaned_cnt,
            "torrent_cleaned_count": torrent_cleaned_cnt,
            "total_size_bytes": total_size,
            "downloaded_bytes": total_dl,
            "uploaded_bytes": total_ul,
            "overall_ratio": round(total_ul / total_dl, 3) if total_dl > 0 else 0.0,
            "estimated_pt_usage_bytes": total_est,
            "free_download_bytes": total_free,
            "discount_download_bytes": total_discount,
            "logical_cleanup_bytes": int(cleanup_totals["logical_b"] or 0) if cleanup_totals else 0,
            "actual_freed_bytes": int(cleanup_totals["freed_b"] or 0) if cleanup_totals else 0,
            "cleanup_run_count": int(cleanup_totals["run_cnt"] or 0) if cleanup_totals else 0,
        },
        "sites": sites,
        "state_counts": state_counts,
        "days": days_int,
        "real_115_writes": 0,
    }


def translate_error_message(raw_error: str, qb_status: str = "", local_paths: list[str] | None = None) -> str:
    """将 qB/MP/校验底层错误翻译为普通用户一眼看懂的大白话说明。"""
    err = str(raw_error or "").strip()
    low = err.lower()
    if "missingfiles" in low or "missing_files" in low:
        return "本地文件已不存在（可能已手动移动或删除），如云端已保存可直接清理该种子"
    if qb_status == "ERROR" or "任务状态异常 (error)" in low:
        paths = [p for p in (local_paths or []) if p]
        if paths and all(not Path(p).exists() for p in paths):
            return "本地文件已不存在（missingFiles），如已上传至 115 可直接在 qB 或空间清理中移除该种子"
        return "qBittorrent 报告任务异常（常见为本地文件被移动/删除、磁盘权限不足或路径失效），请检查下载目录或清理无效种子"
    if "媒体整理失败" in err:
        return "MoviePilot 自动整理未成功，请检查媒体识别或目标目录权限后点重试"
    if "sha1" in low and ("不匹配" in err or "mismatch" in low):
        return "本地文件与 115 云端 SHA1 指纹不一致，建议重新上传后再核验"
    if "403" in low or "429" in low or "风控" in err or "限流" in err:
        return "115 接口触发限流保护，已自动暂停核验，请稍后再试"
    if "strm" in low and ("不存在" in err or "未配置" in err):
        return "本地尚未生成对应的 .strm 文件，请等待 115 助手同步或检查 STRM 目录配置"
    return err or "处理遇到异常，可展开文件明细查看原因或点击重试"


STATE_GROUPS: dict[str, set[str]] = {
    "in_progress": {"DOWNLOADING", "DOWNLOADED", "TRANSFERRED", "UPLOADING"},
    "pending_verify": {"UPLOADED"},
    "done_seeding": {"VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"},
    "abnormal": {"FAILED", "BLOCKED"},
}


def _state_to_group(state: str) -> str:
    st = str(state or "").upper()
    for g, members in STATE_GROUPS.items():
        if st in members:
            return g
    return "in_progress"


def build_progress_steps(state: str) -> list[dict[str, str]]:
    """生成 4 步直观进度条：下载 -> 传 115 -> 核验完整 -> 可清理。"""
    st = str(state or "").upper()
    if st == "DOWNLOADING":
        statuses = ("active", "pending", "pending", "pending")
    elif st in ("DOWNLOADED", "TRANSFERRED", "UPLOADING"):
        statuses = ("done", "active", "pending", "pending")
    elif st == "UPLOADED":
        statuses = ("done", "done", "active", "pending")
    elif st == "VERIFIED":
        statuses = ("done", "done", "done", "active")
    elif st in ("LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED"):
        statuses = ("done", "done", "done", "done")
    elif st in ("FAILED", "BLOCKED"):
        statuses = ("error", "pending", "pending", "pending")
    else:
        statuses = ("pending", "pending", "pending", "pending")
    labels = ("下载", "传 115", "核验完整", "可清理")
    keys = ("download", "upload", "verify", "cleanup")
    return [{"key": k, "label": l, "status": s} for k, l, s in zip(keys, labels, statuses)]


def list_pipeline_tasks(
    store,
    *,
    state: str = "",
    group: str = "",
    site: str = "",
    query: str = "",
    search: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    with store.read() as db:
        if not _table_exists(db, "pt_pipeline_tasks"):
            return {
                "total": 0, "page": page, "page_size": page_size, "total_pages": 0,
                "items": [], "state_counts": {},
                "group_counts": {"all": 0, "in_progress": 0, "pending_verify": 0, "done_seeding": 0, "abnormal": 0},
                "real_115_writes": 0,
            }
        rows = [
            dict(r)
            for r in db.execute(
                """
                SELECT pt.*, tt.status AS qb_status
                FROM pt_pipeline_tasks pt
                LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
                ORDER BY pt.updated_at DESC, pt.pipeline_id ASC
                """
            ).fetchall()
        ]
        files_by_pid: dict[str, list[dict[str, Any]]] = {}
        for f in db.execute("SELECT * FROM pt_pipeline_files ORDER BY id ASC").fetchall():
            fd = dict(f)
            try:
                fd["verify_detail"] = json.loads(fd.get("verify_detail_json") or "{}")
            except Exception:
                fd["verify_detail"] = {}
            files_by_pid.setdefault(fd["pipeline_id"], []).append(fd)

    state_counts: dict[str, int] = {}
    group_counts = {"all": len(rows), "in_progress": 0, "pending_verify": 0, "done_seeding": 0, "abnormal": 0}
    for r in rows:
        st = str(r.get("state") or "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1
        grp = _state_to_group(st)
        group_counts[grp] = group_counts.get(grp, 0) + 1

    st_filter = str(state or "").strip().upper()
    grp_filter = str(group or "").strip().lower()
    site_filter = str(site or "").strip()
    q_lower = str(search or query or "").strip().lower()

    filtered: list[dict[str, Any]] = []
    for r in rows:
        st = str(r.get("state") or "").upper()
        grp = _state_to_group(st)
        if grp_filter and grp_filter != "all" and grp != grp_filter:
            continue
        if st_filter and st != st_filter:
            continue
        if site_filter and str(r.get("site_name") or "") != site_filter:
            continue
        if q_lower:
            hay = f"{r.get('title','')} {r.get('info_hash','')} {r.get('tmdb_id','')} {r.get('site_name','')}".lower()
            if q_lower not in hay:
                continue
        files = files_by_pid.get(r["pipeline_id"], [])
        r["files"] = files
        r["seeding_hours"] = round(int(r.get("seeding_time_sec") or 0) / 3600.0, 1)
        r["friendly_group"] = grp
        r["progress_steps"] = build_progress_steps(st)
        local_paths = [str(f.get("local_src_path") or "") for f in files if f.get("local_src_path")]
        if st in ("FAILED", "BLOCKED") or r.get("last_error"):
            r["friendly_error"] = translate_error_message(
                str(r.get("last_error") or ""),
                str(r.get("qb_status") or ""),
                local_paths,
            )
        else:
            r["friendly_error"] = ""
        filtered.append(r)

    total = len(filtered)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "items": filtered[start:start + page_size],
        "state_counts": state_counts,
        "group_counts": group_counts,
        "real_115_writes": 0,
    }


def list_failed_tasks(store, *, limit: int = 50) -> dict[str, Any]:
    data = list_pipeline_tasks(store, state="FAILED", page=1, page_size=100)
    blocked = list_pipeline_tasks(store, state="BLOCKED", page=1, page_size=100)
    items = list(data["items"]) + list(blocked["items"])
    items.sort(key=lambda r: -int(r.get("updated_at") or 0))
    items = items[: max(1, int(limit or 50))]
    return {"total": len(items), "items": items, "real_115_writes": 0}


def retry_pipeline_task(store, pipeline_id: str, *, now: int | None = None) -> dict[str, Any]:
    """重置失败/阻塞任务的错误并增加重试计数，供下一轮校验或采集安全重跑。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError(f"未找到任务: {pid}")
        files = db.execute("SELECT id, upload_status, verify_status FROM pt_pipeline_files WHERE pipeline_id=?", (pid,)).fetchall()
        has_uploaded = any(f["upload_status"] == "SUCCESS" for f in files)
        next_state = "UPLOADED" if has_uploaded else "DOWNLOADED"
        db.execute(
            """
            UPDATE pt_pipeline_files
            SET verify_status=CASE WHEN verify_status='FAILED' THEN 'PENDING' ELSE verify_status END,
                state=CASE WHEN state='FAILED' AND upload_status='SUCCESS' THEN 'UPLOADED'
                           WHEN state='FAILED' THEN 'DOWNLOADED' ELSE state END,
                updated_at=?
            WHERE pipeline_id=?
            """,
            (stamp, pid),
        )
        db.execute(
            """
            UPDATE pt_pipeline_tasks
            SET state=?, retry_count=retry_count+1, last_error='', updated_at=?
            WHERE pipeline_id=?
            """,
            (next_state, stamp, pid),
        )
        updated = dict(db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone())
    return {"task": updated, "real_115_writes": 0}
