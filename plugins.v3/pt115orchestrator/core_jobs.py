"""V0.6 后台异步扫描任务管理器（SQLite 持久化 + 实时进度 + 安全退出）。"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
import json
import logging
import os
from threading import Event, Lock, Thread
from time import monotonic, time
from typing import Any
from uuid import uuid4

_logger = logging.getLogger(__name__)

VALID_JOB_KINDS = (
    "library_scan", "library_strm_repair", "library_dv_audit", "package_screen", "core_execute", "core_rollback", "batch_probe",
    "pt_verify", "pt_cleanup", "pt_import", "pt_schedule",
)

MUTEX_WRITE_KINDS = frozenset({
    "core_execute",
    "core_rollback",
    "library_scan",
    "library_strm_repair",
    "pt_cleanup",
})


class JobConflictError(RuntimeError):
    """跨类型写任务互斥冲突（HTTP 409）。"""

    def __init__(self, message: str, *, active_kind: str = "", active_job_id: str = "") -> None:
        super().__init__(message)
        self.active_kind = active_kind
        self.active_job_id = active_job_id

_JOBS_DDL = (
    """
    CREATE TABLE IF NOT EXISTS core_jobs (
        job_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT '',
        progress_json TEXT NOT NULL DEFAULT '{}',
        result_json TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        finished_at INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_core_jobs_kind_created ON core_jobs(kind, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS core_screen_items (
        job_id TEXT NOT NULL,
        item_order INTEGER NOT NULL,
        object_id TEXT NOT NULL,
        source_path TEXT NOT NULL DEFAULT '',
        work_key TEXT NOT NULL DEFAULT '',
        media_type TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        decision TEXT NOT NULL DEFAULT '',
        executed INTEGER NOT NULL DEFAULT 0,
        keep_code TEXT NOT NULL DEFAULT '',
        probed INTEGER NOT NULL DEFAULT 0,
        probe_verified INTEGER NOT NULL DEFAULT 1,
        manual_eligible INTEGER NOT NULL DEFAULT 0,
        search_text TEXT NOT NULL DEFAULT '',
        item_json TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (job_id, item_order)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_screen_items_job_decision ON core_screen_items(job_id, decision, executed)",
    "CREATE INDEX IF NOT EXISTS idx_screen_items_job_keep ON core_screen_items(job_id, keep_code, probed)",
    "CREATE INDEX IF NOT EXISTS idx_screen_items_job_oid ON core_screen_items(job_id, object_id)",
    "CREATE INDEX IF NOT EXISTS idx_screen_items_job_work ON core_screen_items(job_id, work_key)",
)

_JOBS_SCHEMA_ENSURED_PATHS: set[str] = set()


def _ensure_jobs_ddl(db, store=None) -> None:
    key = str(getattr(store, "path", "") or "")
    if key and key in _JOBS_SCHEMA_ENSURED_PATHS:
        return
    for ddl in _JOBS_DDL:
        db.execute(ddl)
    if key:
        if len(_JOBS_SCHEMA_ENSURED_PATHS) > 128:
            _JOBS_SCHEMA_ENSURED_PATHS.clear()
        _JOBS_SCHEMA_ENSURED_PATHS.add(key)


def _work_id_from_row(media_type: str, work_key: str) -> str:
    wk = str(work_key or "")
    if not wk:
        return ""
    if str(media_type or "") == "tv" and wk.startswith("tv:"):
        rest = wk[3:]
        colon_pos = rest.find(":")
        if colon_pos > 0:
            return wk[:3 + colon_pos]
    return wk


def _query_work_flags(db, jid: str, work_id: str, is_tv_prefix: bool) -> tuple[bool, bool, bool, bool, bool]:
    """基于 idx_screen_items_job_work 纯索引等值+范围查询单个作品的状态标志（零全表扫描）。"""
    if is_tv_prefix:
        prefix_lo = f"{work_id}:"
        prefix_hi = f"{work_id};"
        row = db.execute(
            """
            SELECT
                MAX(h_exec) AS h_exec,
                MAX(h_pend) AS h_pend,
                MAX(h_add) AS h_add,
                MAX(h_upg) AS h_upg,
                MAX(h_keep) AS h_keep
            FROM (
                SELECT
                    CASE WHEN executed=1 THEN 1 ELSE 0 END AS h_exec,
                    CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN 1 ELSE 0 END AS h_pend,
                    CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END AS h_add,
                    CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END AS h_upg,
                    CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END AS h_keep
                FROM core_screen_items
                WHERE job_id=? AND work_key=?
                UNION ALL
                SELECT
                    CASE WHEN executed=1 THEN 1 ELSE 0 END AS h_exec,
                    CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN 1 ELSE 0 END AS h_pend,
                    CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END AS h_add,
                    CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END AS h_upg,
                    CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END AS h_keep
                FROM core_screen_items
                WHERE job_id=? AND work_key >= ? AND work_key < ?
            )
            """,
            (jid, work_id, jid, prefix_lo, prefix_hi),
        ).fetchone()
    else:
        row = db.execute(
            """
            SELECT
                MAX(CASE WHEN executed=1 THEN 1 ELSE 0 END) AS h_exec,
                MAX(CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN 1 ELSE 0 END) AS h_pend,
                MAX(CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END) AS h_add,
                MAX(CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END) AS h_upg,
                MAX(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END) AS h_keep
            FROM core_screen_items
            WHERE job_id=? AND work_key=?
            """,
            (jid, work_id),
        ).fetchone()
    if row is None:
        return (False, False, False, False, False)
    return (
        bool(row["h_exec"]),
        bool(row["h_pend"]),
        bool(row["h_add"]),
        bool(row["h_upg"]),
        bool(row["h_keep"]),
    )


def _resolve_keep_code(row: dict[str, Any]) -> str:
    """与前端 resolveKeepReasonCode 口径完全一致的留在大包细分归类。"""
    if row.get("executed") or str(row.get("decision") or "") != "KEEP_IN_PACKAGE":
        return ""
    explicit = str(row.get("keep_reason_code") or "").strip()
    if explicit in {"missing_unmatched", "duplicate_in_package", "unrecognized_or_excluded", "not_better_than_library"}:
        return explicit
    reason = str(row.get("reason") or "")
    if "未识别" in reason or "识别失败" in reason or "规则组排除" in reason or "蓝光原盘" in reason or "纯杜比" in reason:
        return "unrecognized_or_excluded"
    if "包内重复" in reason or "包内已有更优" in reason:
        return "duplicate_in_package"
    if "库内缺失" in reason or "未命中优先级规则" in reason:
        return "missing_unmatched"
    return "not_better_than_library"


def _is_item_probed(row: dict[str, Any]) -> bool:
    p = row.get("probe_info")
    return isinstance(p, dict) and bool(p)


def _is_item_probe_failed(row: dict[str, Any]) -> bool:
    return (not _is_item_probed(row)) and bool(row.get("probe_failed"))


def _compute_screen_summary(items: list[dict[str, Any]], base_result: dict[str, Any]) -> dict[str, Any]:
    """构建精简汇总 JSON（不含 items 大数组，体积 ~2KB），并严谨区分真未探测、已探测仍未命中与探测失败。"""
    keep_counts = {
        "KEEP_MISSING_NO_RULE": 0,
        "KEEP_MISSING_UNPROBED": 0,
        "KEEP_MISSING_PROBED": 0,
        "KEEP_MISSING_PROBE_FAILED": 0,
        "KEEP_INTRA_DUP": 0,
        "KEEP_NOT_BETTER": 0,
        "KEEP_UNRECOGNIZED": 0,
    }
    pending_verify_actionable = 0
    failed_sample_map: dict[tuple[str, str], dict[str, Any]] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        executed = bool(row.get("executed"))
        decision = str(row.get("decision") or "")
        if not executed and decision in ("ADD", "UPGRADE") and row.get("probe_verified") is False:
            pending_verify_actionable += 1
        if not executed and decision == "KEEP_IN_PACKAGE":
            code = _resolve_keep_code(row)
            if code == "missing_unmatched":
                keep_counts["KEEP_MISSING_NO_RULE"] += 1
                if _is_item_probed(row):
                    keep_counts["KEEP_MISSING_PROBED"] += 1
                elif _is_item_probe_failed(row):
                    keep_counts["KEEP_MISSING_PROBE_FAILED"] += 1
                    sample_name = str(row.get("probe_sample_source") or row.get("name") or "")
                    reason = str(row.get("probe_error") or "探测失败")
                    fkey = (sample_name, reason)
                    entry = failed_sample_map.get(fkey)
                    if entry is None:
                        if len(failed_sample_map) < 20:
                            failed_sample_map[fkey] = {
                                "title": str(row.get("title") or sample_name),
                                "sample_name": sample_name,
                                "sample_path": str(row.get("source_path") or ""),
                                "reason": reason,
                                "count": 1,
                            }
                    else:
                        entry["count"] = int(entry["count"]) + 1
                else:
                    keep_counts["KEEP_MISSING_UNPROBED"] += 1
            elif code == "duplicate_in_package":
                keep_counts["KEEP_INTRA_DUP"] += 1
            elif code == "unrecognized_or_excluded":
                keep_counts["KEEP_UNRECOGNIZED"] += 1
            else:
                keep_counts["KEEP_NOT_BETTER"] += 1

    compact = {k: v for k, v in base_result.items() if k != "items"}
    compact["items_materialized"] = True
    compact["total_items"] = len(items)
    compact["keep_filter_counts"] = keep_counts
    compact["probe_counts"] = {
        "pending_verify_actionable": pending_verify_actionable,
        "unprobed_missing": keep_counts["KEEP_MISSING_UNPROBED"],
        "probed_missing": keep_counts["KEEP_MISSING_PROBED"],
        "probe_failed_missing": keep_counts["KEEP_MISSING_PROBE_FAILED"],
        "failed_samples": list(failed_sample_map.values()),
        "total_missing_no_rule": keep_counts["KEEP_MISSING_NO_RULE"],
    }
    return compact


def _persist_screen_items_in_tx(db, job_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """在当前写事务内将 package_screen items 落表到 core_screen_items，返回精简汇总 dict。"""
    items = result.get("items")
    if not isinstance(items, list):
        return result
    compact = _compute_screen_summary(items, result)
    db.execute("DELETE FROM core_screen_items WHERE job_id=?", (job_id,))
    rows_to_insert = []
    for idx, row in enumerate(items):
        if not isinstance(row, dict):
            continue
        oid = str(row.get("object_id") or "")
        src = str(row.get("source_path") or "")
        wk = str(row.get("work_key") or "")
        mtype = str(row.get("media_type") or "")
        title = str(row.get("title") or "")
        decision = str(row.get("decision") or "")
        executed = 1 if row.get("executed") else 0
        keep_code = _resolve_keep_code(row)
        probed = 1 if _is_item_probed(row) else (2 if _is_item_probe_failed(row) else 0)
        probe_verified = 0 if row.get("probe_verified") is False else 1
        manual_eligible = 1 if row.get("manual_eligible") else 0
        search_text = f"{title} {src} {row.get('reason') or ''} {wk} {row.get('tmdb_id') or ''} {oid}".lower()
        rows_to_insert.append((
            job_id, idx, oid, src, wk, mtype, title, decision, executed,
            keep_code, probed, probe_verified, manual_eligible, search_text,
            json.dumps(row, ensure_ascii=False, default=str),
        ))
    if rows_to_insert:
        db.executemany(
            """
            INSERT INTO core_screen_items(
                job_id, item_order, object_id, source_path, work_key, media_type,
                title, decision, executed, keep_code, probed, probe_verified,
                manual_eligible, search_text, item_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows_to_insert,
        )
    # 仅保留当前最新一轮的明细表，释放旧轮占用的磁盘空间
    db.execute("DELETE FROM core_screen_items WHERE job_id<>?", (job_id,))
    return compact


def _hydrate_job_result(db, job: dict[str, Any], *, include_items: bool = True) -> dict[str, Any]:
    if not job or job.get("kind") != "package_screen":
        return job
    res = job.get("result")
    if not isinstance(res, dict):
        return job
    if include_items:
        if "items" not in res and res.get("items_materialized"):
            has_tbl = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
            ).fetchone()
            if has_tbl:
                rows = db.execute(
                    "SELECT item_json FROM core_screen_items WHERE job_id=? ORDER BY item_order ASC",
                    (job["job_id"],),
                ).fetchall()
                items = []
                for r in rows:
                    try:
                        items.append(json.loads(r["item_json"]))
                    except Exception:
                        continue
                res = {**res, "items": items}
                job = {**job, "result": res}
    else:
        if "items" in res:
            res = _compute_screen_summary(res.get("items") or [], res)
            job = {**job, "result": res}
    return job


def default_progress(message: str = "") -> dict[str, Any]:
    return {
        "scanned_dirs": 0,
        "scanned_files": 0,
        "video_files": 0,
        "processed_files": 0,
        "total_files": 0,
        "recognized": 0,
        "unrecognized": 0,
        "current_path": "",
        "message": message,
    }


def _row_to_job(row) -> dict[str, Any]:
    progress = default_progress()
    try:
        parsed = json.loads(row["progress_json"] or "{}")
        if isinstance(parsed, dict):
            progress.update(parsed)
    except Exception:
        pass
    result = None
    if row["result_json"]:
        try:
            result = json.loads(row["result_json"])
        except Exception:
            result = None
    return {
        "job_id": row["job_id"],
        "kind": row["kind"],
        "status": row["status"],
        "phase": row["phase"],
        "progress": progress,
        "result": result,
        "error": row["error"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
        "real_115_writes": 0,
    }


def create_job(store, kind: str, *, message: str = "任务已创建，准备扫描 115 目录…", now: int | None = None) -> dict[str, Any]:
    if kind not in VALID_JOB_KINDS:
        raise ValueError(f"不支持的任务类型: {kind}")
    stamp = int(time() * 1000) if now is None else int(now)
    job_id = f"{kind}-{uuid4().hex[:12]}"
    progress = default_progress(message)
    with store.write() as db:
        _ensure_jobs_ddl(db, store)
        db.execute(
            """
            INSERT INTO core_jobs(
                job_id, kind, status, phase, progress_json, result_json, error, created_at, updated_at, finished_at
            ) VALUES (?, ?, 'running', 'starting', ?, '', '', ?, ?, NULL)
            """,
            (job_id, kind, json.dumps(progress, ensure_ascii=False), stamp, stamp),
        )
    return {
        "job_id": job_id,
        "kind": kind,
        "status": "running",
        "phase": "starting",
        "progress": progress,
        "result": None,
        "error": "",
        "created_at": stamp,
        "updated_at": stamp,
        "finished_at": None,
        "real_115_writes": 0,
    }


def update_job_progress(
    store,
    job_id: str,
    *,
    phase: str,
    progress: dict[str, Any],
    now: int | None = None,
) -> None:
    stamp = int(time() * 1000) if now is None else int(now)
    merged = default_progress()
    merged.update(progress or {})
    with store.write() as db:
        _ensure_jobs_ddl(db, store)
        db.execute(
            """
            UPDATE core_jobs
            SET status='running', phase=?, progress_json=?, updated_at=?
            WHERE job_id=?
            """,
            (phase, json.dumps(merged, ensure_ascii=False), stamp, job_id),
        )


def finish_job(
    store,
    job_id: str,
    *,
    status: str,
    phase: str,
    progress: dict[str, Any],
    result: dict[str, Any] | None = None,
    error: str = "",
    now: int | None = None,
) -> None:
    stamp = int(time() * 1000) if now is None else int(now)
    merged = default_progress()
    merged.update(progress or {})
    with store.write() as db:
        for ddl in _JOBS_DDL:
            db.execute(ddl)
        row_kind = db.execute("SELECT kind FROM core_jobs WHERE job_id=?", (job_id,)).fetchone()
        kind = str(row_kind["kind"]) if row_kind else ""
        stored_result = result
        if kind == "package_screen" and isinstance(result, dict) and isinstance(result.get("items"), list):
            stored_result = _persist_screen_items_in_tx(db, job_id, result)
        result_json = json.dumps(stored_result, ensure_ascii=False, default=str) if stored_result is not None else ""
        db.execute(
            """
            UPDATE core_jobs
            SET status=?, phase=?, progress_json=?, result_json=?, error=?, updated_at=?, finished_at=?
            WHERE job_id=?
            """,
            (status, phase, json.dumps(merged, ensure_ascii=False), result_json, str(error or ""), stamp, stamp, job_id),
        )


def get_job(store, job_id: str, *, include_items: bool = True) -> dict[str, Any] | None:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_jobs'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute("SELECT * FROM core_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        return _hydrate_job_result(db, _row_to_job(row), include_items=include_items)


def get_latest_job(store, kind: str = "", *, include_items: bool = True) -> dict[str, Any] | None:
    if kind and kind not in VALID_JOB_KINDS:
        raise ValueError(f"不支持的任务类型: {kind}")
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_jobs'"
        ).fetchone()
        if not exists:
            return None
        if kind:
            row = db.execute(
                """
                SELECT * FROM core_jobs
                WHERE kind=?
                ORDER BY CASE WHEN status='running' THEN 0 ELSE 1 END, created_at DESC, rowid DESC
                LIMIT 1
                """,
                (kind,),
            ).fetchone()
        else:
            row = db.execute(
                """
                SELECT * FROM core_jobs
                ORDER BY CASE WHEN status='running' THEN 0 ELSE 1 END, created_at DESC, rowid DESC
                LIMIT 1
                """,
            ).fetchone()
        if row is None:
            return None
        return _hydrate_job_result(db, _row_to_job(row), include_items=include_items)


def get_latest_done_job(store, kind: str = "", *, include_items: bool = True) -> dict[str, Any] | None:
    if kind and kind not in VALID_JOB_KINDS:
        raise ValueError(f"不支持的任务类型: {kind}")
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_jobs'"
        ).fetchone()
        if not exists:
            return None
        if kind:
            row = db.execute(
                """
                SELECT * FROM core_jobs
                WHERE kind=? AND status='done' AND result_json<>''
                ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, rowid DESC
                LIMIT 1
                """,
                (kind,),
            ).fetchone()
        else:
            row = db.execute(
                """
                SELECT * FROM core_jobs
                WHERE status='done' AND result_json<>''
                ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, rowid DESC
                LIMIT 1
                """,
            ).fetchone()
        if row is None:
            return None
        return _hydrate_job_result(db, _row_to_job(row), include_items=include_items)


def mark_stale_running_jobs_interrupted(
    store,
    *,
    exclude_kinds: tuple[str, ...] = (),
    exclude_job_ids: set[str] | tuple[str, ...] = (),
    now: int | None = None,
) -> int:
    """插件启动/重启时将遗留的 running 僵尸任务自动标记为 interrupted（跳过仍在活跃运行的 job_id）。"""
    stamp = int(time() * 1000) if now is None else int(now)
    excluded = {str(k).strip() for k in exclude_kinds if str(k).strip()}
    excluded_ids = {str(jid).strip() for jid in exclude_job_ids if str(jid).strip()}
    with store.write() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_jobs'"
        ).fetchone()
        if not exists:
            return 0
        rows = db.execute("SELECT job_id, kind, progress_json FROM core_jobs WHERE status='running'").fetchall()
        count = 0
        for r in rows:
            jid = str(r["job_id"])
            if str(r["kind"]) in excluded or jid in excluded_ids:
                continue
            prog = default_progress("插件重启，上次未完成的后台任务已标记为中断")
            try:
                parsed = json.loads(r["progress_json"] or "{}")
                if isinstance(parsed, dict):
                    prog.update(parsed)
                    prog["message"] = "插件重启，上次未完成的后台任务已标记为中断"
            except Exception:
                pass
            db.execute(
                """
                UPDATE core_jobs
                SET status='interrupted', phase='interrupted', progress_json=?,
                    error='插件重启导致后台任务中断', updated_at=?, finished_at=?
                WHERE job_id=?
                """,
                (json.dumps(prog, ensure_ascii=False), stamp, stamp, str(r["job_id"])),
            )
            count += 1
    return count


def _classify_deterministic_blocked_keep_code(st: dict[str, Any]) -> str:
    """识别确定性拦截类 blocked 步骤（重名冲突 + 执行前探测门确定性拦截）的降级 keep_code；
    暂缓类 blocked（prefetch 失败、探测请求异常）返回空字符串，保留在待处理。
    """
    if str(st.get("status") or "") != "blocked":
        return ""
    bkind = str(st.get("block_kind") or "").strip()
    if bkind == "transient_defer":
        return ""
    if bkind in ("name_conflict", "probe_gate"):
        kc = str(st.get("demote_keep_code") or "").strip()
        if kc in ("missing_unmatched", "duplicate_in_package", "unrecognized_or_excluded", "not_better_than_library"):
            return kc
    err = str(st.get("error") or "")
    if "同批次目标文件名重复碰撞" in err:
        return "duplicate_in_package"
    if ("目标目录已存在同名目标文件" in err) or ("重命名命中同名冲突" in err):
        return "not_better_than_library"
    if "执行前探测门拦截" in err or bkind == "probe_gate":
        if any(k in err for k in ("纯杜比视界", "杜比视界", "排除项", "疑似识别")):
            return "unrecognized_or_excluded"
        if any(k in err for k in ("不优于现库", "库内已有", "不优于")):
            return "not_better_than_library"
        if any(k in err for k in ("未命中规则", "未命中原因", "实测参数")):
            return "missing_unmatched"
        return "not_better_than_library"
    return ""


# 保持旧函数名向后兼容
_classify_conflict_blocked_keep_code = _classify_deterministic_blocked_keep_code


def mark_screen_items_executed_incremental(
    store,
    executed_steps: list[dict[str, Any]],
    *,
    run_id: str = "",
    job_id: str = "",
) -> bool:
    """增量更新 core_screen_items 的已执行标记、确定性拦截降级留包与汇总计数（<5ms），避免每 100 项全表扫描 66,522 行。
    - done / skipped_exists：标 executed=1；
    - 确定性拦截类 blocked（目标重名冲突 + 执行前探测门确定性拦截）：降级为 KEEP_IN_PACKAGE（清掉待处理、保留原始原因可见、manual_eligible=0、文件留在大包不动）；
    - 暂缓类 blocked（prefetch_dst 失败、探测请求异常）：保持原待处理供下次重试；
    若尚未物化落表（旧库），返回 False 由调用方回退全量同步。
    """
    done_by_oid: dict[str, dict[str, Any]] = {}
    conflict_by_oid: dict[str, tuple[str, dict[str, Any]]] = {}
    for st in executed_steps or []:
        if not isinstance(st, dict):
            continue
        oid = str(st.get("object_id") or "").strip()
        if not oid:
            continue
        st_val = str(st.get("status") or "")
        if st_val in ("done", "skipped_exists"):
            done_by_oid[oid] = st
            conflict_by_oid.pop(oid, None)
        elif st_val == "blocked":
            kc = _classify_deterministic_blocked_keep_code(st)
            if kc and oid not in done_by_oid:
                conflict_by_oid[oid] = (kc, st)
    if not done_by_oid and not conflict_by_oid:
        return True

    job = get_job(store, job_id, include_items=False) if job_id else get_latest_done_job(store, kind="package_screen", include_items=False)
    if not job or not isinstance(job.get("result"), dict):
        return True
    jid = str(job["job_id"])
    res = dict(job["result"])
    if not res.get("items_materialized"):
        return False

    stamp = int(time() * 1000)
    with store.write() as db:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
        ).fetchone()
        if not has_tbl:
            return False
        has_any = db.execute(
            "SELECT 1 FROM core_screen_items WHERE job_id=? LIMIT 1",
            (jid,),
        ).fetchone()
        if not has_any:
            return False
        db.execute("CREATE INDEX IF NOT EXISTS idx_screen_items_job_work ON core_screen_items(job_id, work_key)")

        all_oids = list(dict.fromkeys([*done_by_oid.keys(), *conflict_by_oid.keys()]))
        done_updates: list[tuple[str, str, str]] = []
        demote_updates: list[tuple[str, str, str, str]] = []
        transitioned_rows: list[dict[str, Any]] = []
        demoted_rows: list[dict[str, Any]] = []
        for i in range(0, len(all_oids), 400):
            chunk = all_oids[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"""
                SELECT object_id, work_key, media_type, decision, executed, keep_code, probed, probe_verified, item_json
                FROM core_screen_items
                WHERE job_id=? AND object_id IN ({ph})
                """,
                (jid, *chunk),
            ).fetchall()
            for r in rows:
                oid = str(r["object_id"] or "")
                try:
                    item_obj = json.loads(r["item_json"])
                except Exception:
                    continue
                if not isinstance(item_obj, dict):
                    continue
                was_executed = int(r["executed"] or 0) == 1
                prev_dec = str(r["decision"] or "")

                st = done_by_oid.get(oid)
                if st is not None:
                    item_obj["executed"] = True
                    if run_id:
                        item_obj["executed_run_id"] = run_id
                    if st.get("target_path"):
                        item_obj["executed_target_path"] = str(st["target_path"])
                    if st.get("strm_path"):
                        item_obj["executed_strm_path"] = str(st["strm_path"])
                    done_updates.append((json.dumps(item_obj, ensure_ascii=False, default=str), jid, oid))
                    if not was_executed:
                        transitioned_rows.append({
                            "work_key": str(r["work_key"] or ""),
                            "media_type": str(r["media_type"] or ""),
                            "decision": prev_dec,
                            "keep_code": str(r["keep_code"] or ""),
                            "probed": int(r["probed"] or 0),
                            "probe_verified": int(r["probe_verified"] or 0),
                        })
                    continue

                c_entry = conflict_by_oid.get(oid)
                if c_entry is not None and (not was_executed) and prev_dec in ("ADD", "UPGRADE"):
                    new_kc, c_st = c_entry
                    err_reason = str(c_st.get("error") or "执行门禁确定性拦截（已留在大包）")
                    new_probed = 1 if new_kc == "missing_unmatched" else int(r["probed"] or 0)
                    item_obj["decision"] = "KEEP_IN_PACKAGE"
                    item_obj["decision_label"] = "留在原大包"
                    item_obj["keep_reason_code"] = new_kc
                    item_obj["manual_eligible"] = False
                    item_obj["target"] = None
                    item_obj["staging_path"] = ""
                    item_obj["reason"] = err_reason
                    if new_kc == "missing_unmatched":
                        item_obj["probed"] = True
                        item_obj["probe_verified"] = True
                    if run_id:
                        item_obj["conflict_run_id"] = run_id
                    demote_updates.append((new_kc, new_probed, json.dumps(item_obj, ensure_ascii=False, default=str), jid, oid))
                    demoted_rows.append({
                        "work_key": str(r["work_key"] or ""),
                        "media_type": str(r["media_type"] or ""),
                        "prev_decision": prev_dec,
                        "new_keep_code": new_kc,
                        "new_probed": new_probed,
                        "probe_verified": int(r["probe_verified"] or 0),
                    })

        summary = dict(res.get("summary") or {})
        keep_counts = dict(res.get("keep_filter_counts") or {})
        prev_probe = dict(res.get("probe_counts") or {})
        has_baseline = (
            int(summary.get("total") or 0) > 0
            and "executed" in summary
            and "add" in summary
            and "upgrade" in summary
            and "keep_in_package" in summary
            and "pending_works" in summary
            and "executed_works" in summary
            and "add_works" in summary
            and "upgrade_works" in summary
            and "keep_works" in summary
            and "KEEP_MISSING_NO_RULE" in keep_counts
        )

        has_any_update = bool(done_updates or demote_updates)
        if has_baseline and has_any_update:
            # O(len(updates) + touched_works) 精确增量更新：仅对本批涉及的少数作品查索引，绝不扫描全表 66,522 行
            touched_works: dict[str, bool] = {}
            for tr in transitioned_rows:
                wid = _work_id_from_row(tr["media_type"], tr["work_key"])
                if wid:
                    is_tv_prefix = (tr["media_type"] == "tv" and wid.startswith("tv:"))
                    touched_works[wid] = touched_works.get(wid, False) or is_tv_prefix
            for dr in demoted_rows:
                wid = _work_id_from_row(dr["media_type"], dr["work_key"])
                if wid:
                    is_tv_prefix = (dr["media_type"] == "tv" and wid.startswith("tv:"))
                    touched_works[wid] = touched_works.get(wid, False) or is_tv_prefix

            before_flags = {
                wid: _query_work_flags(db, jid, wid, is_tv)
                for wid, is_tv in touched_works.items()
            }

            if done_updates:
                db.executemany(
                    "UPDATE core_screen_items SET executed=1, keep_code='', item_json=? WHERE job_id=? AND object_id=?",
                    done_updates,
                )
            if demote_updates:
                db.executemany(
                    "UPDATE core_screen_items SET decision='KEEP_IN_PACKAGE', keep_code=?, probed=?, manual_eligible=0, item_json=? WHERE job_id=? AND object_id=?",
                    demote_updates,
                )

            after_flags = {
                wid: _query_work_flags(db, jid, wid, is_tv)
                for wid, is_tv in touched_works.items()
            }

            # 1a) done/skipped_exists 文件级精确 delta
            for tr in transitioned_rows:
                summary["executed"] = int(summary.get("executed") or 0) + 1
                dec = tr["decision"]
                if dec == "ADD":
                    summary["add"] = max(0, int(summary.get("add") or 0) - 1)
                elif dec == "UPGRADE":
                    summary["upgrade"] = max(0, int(summary.get("upgrade") or 0) - 1)
                elif dec == "KEEP_IN_PACKAGE":
                    summary["keep_in_package"] = max(0, int(summary.get("keep_in_package") or 0) - 1)
                    kc = tr["keep_code"]
                    if kc == "missing_unmatched":
                        summary["keep_missing_no_rule"] = max(0, int(summary.get("keep_missing_no_rule") or 0) - 1)
                        keep_counts["KEEP_MISSING_NO_RULE"] = max(0, int(keep_counts.get("KEEP_MISSING_NO_RULE") or 0) - 1)
                        pr = tr["probed"]
                        if pr == 0:
                            keep_counts["KEEP_MISSING_UNPROBED"] = max(0, int(keep_counts.get("KEEP_MISSING_UNPROBED") or 0) - 1)
                        elif pr == 1:
                            keep_counts["KEEP_MISSING_PROBED"] = max(0, int(keep_counts.get("KEEP_MISSING_PROBED") or 0) - 1)
                        elif pr == 2:
                            keep_counts["KEEP_MISSING_PROBE_FAILED"] = max(0, int(keep_counts.get("KEEP_MISSING_PROBE_FAILED") or 0) - 1)
                    elif kc == "duplicate_in_package":
                        summary["keep_intra_dup"] = max(0, int(summary.get("keep_intra_dup") or 0) - 1)
                        keep_counts["KEEP_INTRA_DUP"] = max(0, int(keep_counts.get("KEEP_INTRA_DUP") or 0) - 1)
                    elif kc == "unrecognized_or_excluded":
                        summary["keep_unrecognized_or_iso"] = max(0, int(summary.get("keep_unrecognized_or_iso") or 0) - 1)
                        keep_counts["KEEP_UNRECOGNIZED"] = max(0, int(keep_counts.get("KEEP_UNRECOGNIZED") or 0) - 1)
                    elif kc == "not_better_than_library":
                        summary["keep_not_better"] = max(0, int(summary.get("keep_not_better") or 0) - 1)
                        keep_counts["KEEP_NOT_BETTER"] = max(0, int(keep_counts.get("KEEP_NOT_BETTER") or 0) - 1)
                if dec in ("ADD", "UPGRADE") and tr["probe_verified"] == 0:
                    summary["pending_verify"] = max(0, int(summary.get("pending_verify") or 0) - 1)

            # 1b) 确定性拦截（重名冲突 + 探测门）降级留包的文件级精确 delta
            for dr in demoted_rows:
                pdec = dr["prev_decision"]
                if pdec == "ADD":
                    summary["add"] = max(0, int(summary.get("add") or 0) - 1)
                elif pdec == "UPGRADE":
                    summary["upgrade"] = max(0, int(summary.get("upgrade") or 0) - 1)
                if dr["probe_verified"] == 0:
                    summary["pending_verify"] = max(0, int(summary.get("pending_verify") or 0) - 1)
                summary["keep_in_package"] = int(summary.get("keep_in_package") or 0) + 1
                nkc = dr["new_keep_code"]
                if nkc == "missing_unmatched":
                    summary["keep_missing_no_rule"] = int(summary.get("keep_missing_no_rule") or 0) + 1
                    keep_counts["KEEP_MISSING_NO_RULE"] = int(keep_counts.get("KEEP_MISSING_NO_RULE") or 0) + 1
                    npr = int(dr.get("new_probed") or 0)
                    if npr == 0:
                        keep_counts["KEEP_MISSING_UNPROBED"] = int(keep_counts.get("KEEP_MISSING_UNPROBED") or 0) + 1
                    elif npr == 1:
                        keep_counts["KEEP_MISSING_PROBED"] = int(keep_counts.get("KEEP_MISSING_PROBED") or 0) + 1
                    elif npr == 2:
                        keep_counts["KEEP_MISSING_PROBE_FAILED"] = int(keep_counts.get("KEEP_MISSING_PROBE_FAILED") or 0) + 1
                elif nkc == "duplicate_in_package":
                    summary["keep_intra_dup"] = int(summary.get("keep_intra_dup") or 0) + 1
                    keep_counts["KEEP_INTRA_DUP"] = int(keep_counts.get("KEEP_INTRA_DUP") or 0) + 1
                elif nkc == "unrecognized_or_excluded":
                    summary["keep_unrecognized_or_iso"] = int(summary.get("keep_unrecognized_or_iso") or 0) + 1
                    keep_counts["KEEP_UNRECOGNIZED"] = int(keep_counts.get("KEEP_UNRECOGNIZED") or 0) + 1
                elif nkc == "not_better_than_library":
                    summary["keep_not_better"] = int(summary.get("keep_not_better") or 0) + 1
                    keep_counts["KEEP_NOT_BETTER"] = int(keep_counts.get("KEEP_NOT_BETTER") or 0) + 1

            # 2) 作品级精确 delta（仅比较本批涉及的少数作品的前后标志）
            d_exec_w = d_pend_w = d_add_w = d_upg_w = d_keep_w = 0
            for wid in touched_works:
                bf = before_flags[wid]
                af = after_flags[wid]
                d_exec_w += int(af[0]) - int(bf[0])
                d_pend_w += int(af[1]) - int(bf[1])
                d_add_w += int(af[2]) - int(bf[2])
                d_upg_w += int(af[3]) - int(bf[3])
                d_keep_w += int(af[4]) - int(bf[4])
            summary["executed_works"] = max(0, int(summary.get("executed_works") or 0) + d_exec_w)
            summary["pending_works"] = max(0, int(summary.get("pending_works") or 0) + d_pend_w)
            summary["add_works"] = max(0, int(summary.get("add_works") or 0) + d_add_w)
            summary["upgrade_works"] = max(0, int(summary.get("upgrade_works") or 0) + d_upg_w)
            summary["keep_works"] = max(0, int(summary.get("keep_works") or 0) + d_keep_w)

            prev_probe.update({
                "pending_verify_actionable": int(summary.get("pending_verify") or 0),
                "unprobed_missing": int(keep_counts.get("KEEP_MISSING_UNPROBED") or 0),
                "probed_missing": int(keep_counts.get("KEEP_MISSING_PROBED") or 0),
                "probe_failed_missing": int(keep_counts.get("KEEP_MISSING_PROBE_FAILED") or 0),
                "total_missing_no_rule": int(keep_counts.get("KEEP_MISSING_NO_RULE") or 0),
            })
            res["summary"] = summary
            res["keep_filter_counts"] = keep_counts
            res["probe_counts"] = prev_probe
            db.execute(
                "UPDATE core_jobs SET result_json=?, updated_at=? WHERE job_id=?",
                (json.dumps(res, ensure_ascii=False, default=str), stamp, jid),
            )
            return True

        if has_baseline and not has_any_update:
            return True

        if done_updates:
            db.executemany(
                "UPDATE core_screen_items SET executed=1, keep_code='', item_json=? WHERE job_id=? AND object_id=?",
                done_updates,
            )
        if demote_updates:
            db.executemany(
                "UPDATE core_screen_items SET decision='KEEP_IN_PACKAGE', keep_code=?, probed=?, manual_eligible=0, item_json=? WHERE job_id=? AND object_id=?",
                demote_updates,
            )

        # 首次/旧汇总缺基线字段时回退一次全量 SQL 聚合建立基线，后续批次全走 O(1) 增量路径
        work_id_expr = """(
            CASE
              WHEN work_key = '' THEN NULL
              WHEN media_type = 'tv' AND work_key LIKE 'tv:%' AND instr(substr(work_key, 4), ':') > 0
                THEN substr(work_key, 1, instr(substr(work_key, 4), ':') + 2)
              ELSE work_key
            END
        )"""
        agg = db.execute(
            f"""
            SELECT
                COUNT(*) AS c_total,
                SUM(CASE WHEN executed=1 THEN 1 ELSE 0 END) AS c_exec,
                SUM(CASE WHEN executed=0 AND decision='ADD' THEN 1 ELSE 0 END) AS c_add,
                SUM(CASE WHEN executed=0 AND decision='UPGRADE' THEN 1 ELSE 0 END) AS c_upg,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN 1 ELSE 0 END) AS c_keep,
                SUM(CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') AND probe_verified=0 THEN 1 ELSE 0 END) AS c_pver,
                SUM(CASE WHEN work_key='' THEN 1 ELSE 0 END) AS c_unrec_files,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' THEN 1 ELSE 0 END) AS k_miss,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=0 THEN 1 ELSE 0 END) AS k_miss_unp,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=1 THEN 1 ELSE 0 END) AS k_miss_p,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=2 THEN 1 ELSE 0 END) AS k_miss_pf,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='duplicate_in_package' THEN 1 ELSE 0 END) AS k_dup,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='unrecognized_or_excluded' THEN 1 ELSE 0 END) AS k_unrec,
                SUM(CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='not_better_than_library' THEN 1 ELSE 0 END) AS k_nb,
                COUNT(DISTINCT {work_id_expr}) AS w_total,
                COUNT(DISTINCT CASE WHEN executed=1 THEN {work_id_expr} END) AS w_exec,
                COUNT(DISTINCT CASE WHEN executed=0 AND decision IN ('ADD','UPGRADE') THEN {work_id_expr} END) AS w_pend,
                COUNT(DISTINCT CASE WHEN executed=0 AND decision='ADD' THEN {work_id_expr} END) AS w_add,
                COUNT(DISTINCT CASE WHEN executed=0 AND decision='UPGRADE' THEN {work_id_expr} END) AS w_upg,
                COUNT(DISTINCT CASE WHEN executed=0 AND decision='KEEP_IN_PACKAGE' THEN {work_id_expr} END) AS w_keep
            FROM core_screen_items
            WHERE job_id=?
            """,
            (jid,),
        ).fetchone()
        summary["total"] = int(agg["c_total"] or 0)
        summary["executed"] = int(agg["c_exec"] or 0)
        summary["add"] = int(agg["c_add"] or 0)
        summary["upgrade"] = int(agg["c_upg"] or 0)
        summary["keep_in_package"] = int(agg["c_keep"] or 0)
        summary["keep_missing_no_rule"] = int(agg["k_miss"] or 0)
        summary["keep_intra_dup"] = int(agg["k_dup"] or 0)
        summary["keep_unrecognized_or_iso"] = int(agg["k_unrec"] or 0)
        summary["keep_not_better"] = int(agg["k_nb"] or 0)
        summary["pending_verify"] = int(agg["c_pver"] or 0)
        summary["total_works"] = int(agg["w_total"] or 0)
        summary["pending_works"] = int(agg["w_pend"] or 0)
        summary["add_works"] = int(agg["w_add"] or 0)
        summary["upgrade_works"] = int(agg["w_upg"] or 0)
        summary["executed_works"] = int(agg["w_exec"] or 0)
        summary["keep_works"] = int(agg["w_keep"] or 0)
        summary["unrecognized_files"] = int(agg["c_unrec_files"] or 0)
        res["summary"] = summary
        res["keep_filter_counts"] = {
            "KEEP_MISSING_NO_RULE": int(agg["k_miss"] or 0),
            "KEEP_MISSING_UNPROBED": int(agg["k_miss_unp"] or 0),
            "KEEP_MISSING_PROBED": int(agg["k_miss_p"] or 0),
            "KEEP_MISSING_PROBE_FAILED": int(agg["k_miss_pf"] or 0),
            "KEEP_INTRA_DUP": int(agg["k_dup"] or 0),
            "KEEP_NOT_BETTER": int(agg["k_nb"] or 0),
            "KEEP_UNRECOGNIZED": int(agg["k_unrec"] or 0),
        }
        prev_probe.update({
            "pending_verify_actionable": int(agg["c_pver"] or 0),
            "unprobed_missing": int(agg["k_miss_unp"] or 0),
            "probed_missing": int(agg["k_miss_p"] or 0),
            "probe_failed_missing": int(agg["k_miss_pf"] or 0),
            "total_missing_no_rule": int(agg["k_miss"] or 0),
        })
        res["probe_counts"] = prev_probe
        db.execute(
            "UPDATE core_jobs SET result_json=?, updated_at=? WHERE job_id=?",
            (json.dumps(res, ensure_ascii=False, default=str), stamp, jid),
        )
    return True


def update_job_result(store, job_id: str, result: dict[str, Any], *, now: int | None = None) -> None:
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        for ddl in _JOBS_DDL:
            db.execute(ddl)
        row_kind = db.execute("SELECT kind FROM core_jobs WHERE job_id=?", (job_id,)).fetchone()
        kind = str(row_kind["kind"]) if row_kind else ""
        stored_result = result
        if kind == "package_screen" and isinstance(result, dict) and isinstance(result.get("items"), list):
            stored_result = _persist_screen_items_in_tx(db, job_id, result)
        db.execute(
            "UPDATE core_jobs SET result_json=?, updated_at=? WHERE job_id=?",
            (json.dumps(stored_result, ensure_ascii=False, default=str), stamp, job_id),
        )


def _screen_filter_sql(view: str, search: str) -> tuple[str, list[Any]]:
    """构造与前端筛选视图完全等价的 SQLite WHERE 条件。"""
    v = str(view or "").strip()
    clauses: list[str] = []
    params: list[Any] = []
    if v == "PENDING":
        clauses.append("executed=0 AND decision IN ('ADD','UPGRADE')")
    elif v == "ADD":
        clauses.append("executed=0 AND decision='ADD'")
    elif v == "UPGRADE":
        clauses.append("executed=0 AND decision='UPGRADE'")
    elif v == "EXECUTED":
        clauses.append("executed=1")
    elif v == "KEEP_IN_PACKAGE":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE'")
    elif v == "KEEP_MISSING_NO_RULE":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched'")
    elif v == "KEEP_MISSING_UNPROBED":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=0")
    elif v == "KEEP_MISSING_PROBED":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=1")
    elif v == "KEEP_MISSING_PROBE_FAILED":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='missing_unmatched' AND probed=2")
    elif v == "KEEP_INTRA_DUP":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='duplicate_in_package'")
    elif v == "KEEP_NOT_BETTER":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='not_better_than_library'")
    elif v == "KEEP_UNRECOGNIZED":
        clauses.append("executed=0 AND decision='KEEP_IN_PACKAGE' AND keep_code='unrecognized_or_excluded'")
    q = str(search or "").strip().lower()
    if q:
        clauses.append("search_text LIKE ?")
        params.append(f"%{q}%")
    return (" AND ".join(clauses) if clauses else "1=1"), params


def _item_matches_filter_py(row: dict[str, Any], view: str, search: str) -> bool:
    v = str(view or "").strip()
    executed = bool(row.get("executed"))
    decision = str(row.get("decision") or "")
    keep_code = _resolve_keep_code(row)
    probed = _is_item_probed(row)
    if v == "PENDING" and not (not executed and decision in ("ADD", "UPGRADE")):
        return False
    elif v == "ADD" and not (not executed and decision == "ADD"):
        return False
    elif v == "UPGRADE" and not (not executed and decision == "UPGRADE"):
        return False
    elif v == "EXECUTED" and not executed:
        return False
    elif v == "KEEP_IN_PACKAGE" and not (not executed and decision == "KEEP_IN_PACKAGE"):
        return False
    elif v == "KEEP_MISSING_NO_RULE" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "missing_unmatched"):
        return False
    elif v == "KEEP_MISSING_UNPROBED" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "missing_unmatched" and not probed and not _is_item_probe_failed(row)):
        return False
    elif v == "KEEP_MISSING_PROBED" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "missing_unmatched" and probed):
        return False
    elif v == "KEEP_MISSING_PROBE_FAILED" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "missing_unmatched" and _is_item_probe_failed(row)):
        return False
    elif v == "KEEP_INTRA_DUP" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "duplicate_in_package"):
        return False
    elif v == "KEEP_NOT_BETTER" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "not_better_than_library"):
        return False
    elif v == "KEEP_UNRECOGNIZED" and not (not executed and decision == "KEEP_IN_PACKAGE" and keep_code == "unrecognized_or_excluded"):
        return False
    q = str(search or "").strip().lower()
    if q:
        hay = f"{row.get('title') or ''} {row.get('source_path') or ''} {row.get('reason') or ''} {row.get('work_key') or ''} {row.get('tmdb_id') or ''} {row.get('object_id') or ''}".lower()
        if q not in hay:
            return False
    return True


_SCREEN_WORK_GROUP_SQL = """(
CASE
  WHEN media_type = 'tv' AND work_key LIKE 'tv:%' THEN
    (CASE WHEN instr(substr(work_key, 4), ':') > 0
      THEN substr(work_key, 1, instr(substr(work_key, 4), ':') + 2)
      ELSE work_key
    END) || ':' || (
      CASE
        WHEN executed = 1 THEN 'EXECUTED'
        WHEN decision IN ('ADD', 'UPGRADE') THEN decision
        ELSE 'KEEP:' || keep_code
      END
    )
  ELSE 'single:' || object_id
END
)"""


def _screen_work_group_key_py(row: dict[str, Any]) -> str:
    """与 SQL _SCREEN_WORK_GROUP_SQL 及前端 groupScreenedItems 一致的作品分组键。"""
    mtype = str(row.get("media_type") or "")
    wk = str(row.get("work_key") or "").strip()
    tmdb_id = str(row.get("tmdb_id") or "").strip()
    if mtype == "tv" and (wk.startswith("tv:") or tmdb_id):
        if wk.startswith("tv:"):
            rest = wk[3:]
            series_part = f"tv:{rest.split(':', 1)[0]}"
        else:
            series_part = f"tv:{tmdb_id}"
        if row.get("executed"):
            bucket = "EXECUTED"
        elif row.get("decision") in ("ADD", "UPGRADE"):
            bucket = str(row.get("decision"))
        else:
            bucket = f"KEEP:{_resolve_keep_code(row)}"
        return f"{series_part}:{bucket}"
    return f"single:{row.get('object_id') or ''}"


_BLURAY_KEEP_REASON_LABEL = "蓝光原盘已排除（.iso / !BLU 规则排除），留在原大包"

_SCREEN_REASON_GROUP_SQL = f"""
CASE
    WHEN INSTR(COALESCE(json_extract(item_json, '$.reason'), ''), '蓝光原盘') > 0
      OR INSTR(COALESCE(json_extract(item_json, '$.reason'), ''), '!BLU') > 0
      OR INSTR(LOWER(COALESCE(json_extract(item_json, '$.reason'), '')), '.iso') > 0
      OR LOWER(COALESCE(json_extract(item_json, '$.name'), '')) LIKE '%.iso'
    THEN '{_BLURAY_KEEP_REASON_LABEL}'
    ELSE TRIM(COALESCE(json_extract(item_json, '$.reason'), ''))
END
""".strip()


def _normalize_keep_group_reason_py(item: dict[str, Any]) -> str:
    raw = str(item.get("reason") or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    name_lower = str(item.get("name") or "").lower()
    if (
        "蓝光原盘" in raw
        or "!BLU" in raw
        or ".iso" in lower
        or name_lower.endswith(".iso")
    ):
        return _BLURAY_KEEP_REASON_LABEL
    return raw


def query_screen_reason_groups(
    store,
    job_id: str = "",
    *,
    view: str = "",
    search: str = "",
) -> dict[str, Any]:
    """按原因折叠汇总筛选条目（留在原大包折叠视图一页展示全部原因组，展开时再按组加载）。"""
    job = get_job(store, job_id, include_items=False) if job_id else get_latest_done_job(store, kind="package_screen", include_items=False)
    if not job or not isinstance(job.get("result"), dict):
        return {
            "job_id": "",
            "groups": [],
            "total_groups": 0,
            "total_items": 0,
            "total_works": 0,
            "summary": {},
            "keep_filter_counts": {},
            "probe_counts": {},
            "scan": {},
            "real_115_writes": 0,
        }
    jid = str(job["job_id"])
    res = job["result"]
    where_sql, params = _screen_filter_sql(view, search)
    groups: list[dict[str, Any]] = []
    total_items = 0
    total_works = 0
    with store.read() as db:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
        ).fetchone()
        mat_count = 0
        if has_tbl:
            mat_count = int(db.execute("SELECT COUNT(*) FROM core_screen_items WHERE job_id=?", (jid,)).fetchone()[0])
        if has_tbl and mat_count > 0:
            rows = db.execute(
                f"""
                SELECT
                    {_SCREEN_REASON_GROUP_SQL} AS reason_group,
                    COUNT(*) AS item_count,
                    COUNT(DISTINCT {_SCREEN_WORK_GROUP_SQL}) AS work_count,
                    SUM(CASE WHEN executed=0 AND (decision IN ('ADD','UPGRADE') OR (decision='KEEP_IN_PACKAGE' AND manual_eligible=1)) THEN 1 ELSE 0 END) AS selectable_count,
                    MIN(keep_code) AS keep_code
                FROM core_screen_items
                WHERE job_id=? AND ({where_sql})
                GROUP BY reason_group
                ORDER BY item_count DESC, reason_group ASC
                """,
                (jid, *params),
            ).fetchall()
            total_works = int(
                db.execute(
                    f"SELECT COUNT(DISTINCT {_SCREEN_WORK_GROUP_SQL}) FROM core_screen_items WHERE job_id=? AND ({where_sql})",
                    (jid, *params),
                ).fetchone()[0]
            )
            for r in rows:
                reason_text = str(r["reason_group"] or "").strip() or "未标注原因"
                icnt = int(r["item_count"] or 0)
                wcnt = int(r["work_count"] or 0)
                total_items += icnt
                groups.append({
                    "reason": reason_text,
                    "raw_reason": str(r["reason_group"] or ""),
                    "item_count": icnt,
                    "work_count": wcnt,
                    "selectable_count": int(r["selectable_count"] or 0),
                    "keep_code": str(r["keep_code"] or ""),
                })
        else:
            full_job = get_job(store, jid, include_items=True)
            all_items = ((full_job or {}).get("result") or {}).get("items") or []
            filtered = [row for row in all_items if isinstance(row, dict) and _item_matches_filter_py(row, view, search)]
            buckets: dict[str, dict[str, Any]] = {}
            all_wkeys: set[str] = set()
            for row in filtered:
                raw_rg = _normalize_keep_group_reason_py(row)
                wk = _screen_work_group_key_py(row)
                all_wkeys.add(wk)
                b = buckets.setdefault(raw_rg, {
                    "reason": raw_rg or "未标注原因",
                    "raw_reason": raw_rg,
                    "item_count": 0,
                    "work_keys": set(),
                    "selectable_count": 0,
                    "keep_code": str(row.get("keep_reason_code") or ""),
                })
                b["item_count"] += 1
                b["work_keys"].add(wk)
                if not row.get("executed") and (
                    row.get("decision") in ("ADD", "UPGRADE")
                    or (row.get("decision") == "KEEP_IN_PACKAGE" and bool(row.get("manual_eligible")))
                ):
                    b["selectable_count"] += 1
            total_items = len(filtered)
            total_works = len(all_wkeys)
            for b in sorted(buckets.values(), key=lambda x: (-x["item_count"], x["reason"])):
                groups.append({
                    "reason": b["reason"],
                    "raw_reason": b["raw_reason"],
                    "item_count": b["item_count"],
                    "work_count": len(b["work_keys"]),
                    "selectable_count": b["selectable_count"],
                    "keep_code": b["keep_code"],
                })

    return {
        "job_id": jid,
        "groups": groups,
        "total_groups": len(groups),
        "total_items": total_items,
        "total_works": total_works,
        "summary": res.get("summary") or {},
        "keep_filter_counts": res.get("keep_filter_counts") or {},
        "probe_counts": res.get("probe_counts") or {},
        "scan": res.get("scan") or {},
        "rule_group": res.get("rule_group") or "",
        "real_115_writes": 0,
    }


def query_screen_items_page(
    store,
    job_id: str = "",
    *,
    view: str = "",
    search: str = "",
    reason_group: str = "",
    page: int = 1,
    page_size: int = 50,
    group_by_work: bool = False,
) -> dict[str, Any]:
    """服务端分页查询大包筛选明细（支持按文件分页、按作品/分组分页及按折叠原因组按需分页）。"""
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(200, int(page_size or 50)))
    job = get_job(store, job_id, include_items=False) if job_id else get_latest_done_job(store, kind="package_screen", include_items=False)
    if not job or not isinstance(job.get("result"), dict):
        return {
            "job_id": "",
            "items": [],
            "total": 0,
            "total_groups": 0,
            "page_groups": 0,
            "selectable_total": 0,
            "page": safe_page,
            "page_size": safe_size,
            "total_pages": 1,
            "group_by_work": bool(group_by_work),
            "summary": {},
            "keep_filter_counts": {},
            "probe_counts": {},
            "scan": {},
            "real_115_writes": 0,
        }
    jid = str(job["job_id"])
    res = job["result"]
    where_sql, params = _screen_filter_sql(view, search)
    rg_clean = str(reason_group or "").strip()
    if rg_clean:
        target_rg = "" if rg_clean == "未标注原因" else rg_clean
        where_sql = f"({where_sql}) AND ({_SCREEN_REASON_GROUP_SQL}) = ?"
        params = (*params, target_rg)
    total_groups = 0
    page_groups = 0
    with store.read() as db:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
        ).fetchone()
        mat_count = 0
        if has_tbl:
            mat_count = int(db.execute("SELECT COUNT(*) FROM core_screen_items WHERE job_id=?", (jid,)).fetchone()[0])
        if has_tbl and mat_count > 0:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM core_screen_items WHERE job_id=? AND ({where_sql})",
                    (jid, *params),
                ).fetchone()[0]
            )
            selectable_total = int(
                db.execute(
                    f"""
                    SELECT COUNT(*) FROM core_screen_items
                    WHERE job_id=? AND ({where_sql})
                      AND executed=0 AND (decision IN ('ADD','UPGRADE') OR (decision='KEEP_IN_PACKAGE' AND manual_eligible=1))
                    """,
                    (jid, *params),
                ).fetchone()[0]
            )
            if group_by_work:
                total_groups = int(
                    db.execute(
                        f"SELECT COUNT(DISTINCT {_SCREEN_WORK_GROUP_SQL}) FROM core_screen_items WHERE job_id=? AND ({where_sql})",
                        (jid, *params),
                    ).fetchone()[0]
                )
                total_pages = max(1, (total_groups + safe_size - 1) // safe_size)
                cur_page = min(safe_page, total_pages)
                offset = (cur_page - 1) * safe_size
                g_rows = db.execute(
                    f"""
                    SELECT {_SCREEN_WORK_GROUP_SQL} AS gkey
                    FROM core_screen_items
                    WHERE job_id=? AND ({where_sql})
                    GROUP BY gkey
                    ORDER BY MIN(item_order) ASC
                    LIMIT ? OFFSET ?
                    """,
                    (jid, *params, safe_size, offset),
                ).fetchall()
                gkeys = [str(r["gkey"]) for r in g_rows]
                page_groups = len(gkeys)
                page_items = []
                if gkeys:
                    placeholders = ",".join("?" for _ in gkeys)
                    rows = db.execute(
                        f"""
                        SELECT item_json FROM core_screen_items
                        WHERE job_id=? AND ({where_sql}) AND {_SCREEN_WORK_GROUP_SQL} IN ({placeholders})
                        ORDER BY item_order ASC
                        """,
                        (jid, *params, *gkeys),
                    ).fetchall()
                    for r in rows:
                        try:
                            page_items.append(json.loads(r["item_json"]))
                        except Exception:
                            continue
            else:
                total_groups = total
                total_pages = max(1, (total + safe_size - 1) // safe_size)
                cur_page = min(safe_page, total_pages)
                offset = (cur_page - 1) * safe_size
                rows = db.execute(
                    f"""
                    SELECT item_json FROM core_screen_items
                    WHERE job_id=? AND ({where_sql})
                    ORDER BY item_order ASC
                    LIMIT ? OFFSET ?
                    """,
                    (jid, *params, safe_size, offset),
                ).fetchall()
                page_items = []
                for r in rows:
                    try:
                        page_items.append(json.loads(r["item_json"]))
                    except Exception:
                        continue
                page_groups = len(page_items)
        else:
            # 兼容尚未迁移落表的旧库
            full_job = get_job(store, jid, include_items=True)
            all_items = ((full_job or {}).get("result") or {}).get("items") or []
            target_rg_py = "" if rg_clean == "未标注原因" else rg_clean
            filtered = [
                row for row in all_items
                if isinstance(row, dict)
                and _item_matches_filter_py(row, view, search)
                and (not rg_clean or _normalize_keep_group_reason_py(row) == target_rg_py)
            ]
            total = len(filtered)
            selectable_total = sum(
                1 for row in filtered
                if not row.get("executed") and (
                    row.get("decision") in ("ADD", "UPGRADE")
                    or (row.get("decision") == "KEEP_IN_PACKAGE" and bool(row.get("manual_eligible")))
                )
            )
            if group_by_work:
                group_order: list[str] = []
                group_buckets: dict[str, list[dict[str, Any]]] = {}
                for row in filtered:
                    gk = _screen_work_group_key_py(row)
                    if gk not in group_buckets:
                        group_buckets[gk] = []
                        group_order.append(gk)
                    group_buckets[gk].append(row)
                total_groups = len(group_order)
                total_pages = max(1, (total_groups + safe_size - 1) // safe_size)
                cur_page = min(safe_page, total_pages)
                start = (cur_page - 1) * safe_size
                slice_keys = group_order[start:start + safe_size]
                page_groups = len(slice_keys)
                page_items = [item for gk in slice_keys for item in group_buckets[gk]]
            else:
                total_groups = total
                total_pages = max(1, (total + safe_size - 1) // safe_size)
                cur_page = min(safe_page, total_pages)
                start = (cur_page - 1) * safe_size
                page_items = filtered[start:start + safe_size]
                page_groups = len(page_items)

    return {
        "job_id": jid,
        "items": page_items,
        "total": total,
        "total_groups": total_groups,
        "page_groups": page_groups,
        "selectable_total": selectable_total,
        "page": cur_page,
        "page_size": safe_size,
        "total_pages": total_pages,
        "group_by_work": bool(group_by_work),
        "summary": res.get("summary") or {},
        "keep_filter_counts": res.get("keep_filter_counts") or {},
        "probe_counts": res.get("probe_counts") or {},
        "scan": res.get("scan") or {},
        "rule_group": res.get("rule_group") or "",
        "total_items": int(res.get("total_items") or total),
        "real_115_writes": 0,
    }


def count_selectable_screen_items_by_filter(
    store,
    job_id: str = "",
    *,
    view: str = "",
    search: str = "",
    excluded_object_ids: set[str] | None = None,
) -> int:
    """快速统计当前筛选视图下可选条目数（SQLite 单次 COUNT，用于大包执行秒级启动预检）。"""
    excluded = excluded_object_ids or set()
    job = get_job(store, job_id, include_items=False) if job_id else get_latest_done_job(store, kind="package_screen", include_items=False)
    if not job:
        return 0
    jid = str(job["job_id"])
    where_sql, params = _screen_filter_sql(view, search)
    with store.read() as db:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
        ).fetchone()
        mat_count = int(db.execute("SELECT COUNT(*) FROM core_screen_items WHERE job_id=?", (jid,)).fetchone()[0]) if has_tbl else 0
        if has_tbl and mat_count > 0:
            total = int(
                db.execute(
                    f"""
                    SELECT COUNT(*) FROM core_screen_items
                    WHERE job_id=? AND ({where_sql})
                      AND executed=0
                      AND (decision IN ('ADD','UPGRADE') OR (decision='KEEP_IN_PACKAGE' AND manual_eligible=1))
                    """,
                    (jid, *params),
                ).fetchone()[0]
            )
            if not excluded:
                return total
            # 排除集通常极小，仅统计命中排除集的条数相减
            excl_list = [x for x in excluded if x]
            if not excl_list:
                return total
            excl_hit = 0
            for i in range(0, len(excl_list), 500):
                chunk = excl_list[i:i + 500]
                ph = ",".join("?" for _ in chunk)
                excl_hit += int(
                    db.execute(
                        f"""
                        SELECT COUNT(*) FROM core_screen_items
                        WHERE job_id=? AND ({where_sql})
                          AND executed=0
                          AND (decision IN ('ADD','UPGRADE') OR (decision='KEEP_IN_PACKAGE' AND manual_eligible=1))
                          AND object_id IN ({ph})
                        """,
                        (jid, *params, *chunk),
                    ).fetchone()[0]
                )
            return max(0, total - excl_hit)
    return len(
        select_screen_items_by_filter(
            store, jid, view=view, search=search, excluded_object_ids=excluded,
        )
    )


def select_screen_items_by_filter(
    store,
    job_id: str = "",
    *,
    view: str = "",
    search: str = "",
    excluded_object_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """按当前视图筛选条件在服务端选出全部可选条目（用于全选执行与前端全量 ID 100% 等价）。"""
    excluded = excluded_object_ids or set()
    job = get_job(store, job_id, include_items=False) if job_id else get_latest_done_job(store, kind="package_screen", include_items=False)
    if not job:
        return []
    jid = str(job["job_id"])
    where_sql, params = _screen_filter_sql(view, search)
    with store.read() as db:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
        ).fetchone()
        mat_count = int(db.execute("SELECT COUNT(*) FROM core_screen_items WHERE job_id=?", (jid,)).fetchone()[0]) if has_tbl else 0
        if has_tbl and mat_count > 0:
            rows = db.execute(
                f"""
                SELECT object_id, item_json FROM core_screen_items
                WHERE job_id=? AND ({where_sql})
                  AND executed=0
                  AND (decision IN ('ADD','UPGRADE') OR (decision='KEEP_IN_PACKAGE' AND manual_eligible=1))
                ORDER BY item_order ASC
                """,
                (jid, *params),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                oid = str(r["object_id"] or "")
                if oid and oid in excluded:
                    continue
                try:
                    item = json.loads(r["item_json"])
                except Exception:
                    continue
                if item.get("decision") == "KEEP_IN_PACKAGE":
                    item = {**item, "force_execute": True, "target": item.get("target") or item.get("manual_target")}
                out.append(item)
            return out
    full_job = get_job(store, jid, include_items=True)
    all_items = ((full_job or {}).get("result") or {}).get("items") or []
    out = []
    for row in all_items:
        if not isinstance(row, dict) or not _item_matches_filter_py(row, view, search):
            continue
        if row.get("executed"):
            continue
        if not (row.get("decision") in ("ADD", "UPGRADE") or (row.get("decision") == "KEEP_IN_PACKAGE" and bool(row.get("manual_eligible")))):
            continue
        oid = str(row.get("object_id") or "")
        if oid and oid in excluded:
            continue
        if row.get("decision") == "KEEP_IN_PACKAGE":
            row = {**row, "force_execute": True, "target": row.get("target") or row.get("manual_target")}
        out.append(row)
    return out


def _db_file_size(store) -> int:
    try:
        p = store.path
        total = os.path.getsize(p) if os.path.exists(p) else 0
        for suf in ("-wal", "-shm"):
            sp = str(p) + suf
            if os.path.exists(sp):
                total += os.path.getsize(sp)
        return total
    except OSError:
        return 0


def compact_core_jobs_history(
    store,
    *,
    keep_recent_non_screen: int = 20,
    run_vacuum: bool = True,
) -> dict[str, Any]:
    """启动/升级时自动瘦身 core_jobs 历史大 result_json 并按需 VACUUM 回收磁盘空间。

    安全边界：
    - 最近一轮 package_screen 的 items 先在事务内落表 core_screen_items，验证通过后再将 result_json 瘦身为汇总；
    - 旧轮 package_screen 只保留汇总（删除 items 数组），删除旧轮 core_screen_items；
    - 绝不删除 core_execution_runs / core_execution_steps / core_library_ledger / core_media_probe_cache。
    """
    before_bytes = _db_file_size(store)
    migrated_latest = False
    trimmed_screen_jobs = 0
    trimmed_other_jobs = 0
    latest_screen_id = ""
    latest_screen_items = 0

    with store.write() as db:
        for ddl in _JOBS_DDL:
            db.execute(ddl)
        screen_rows = db.execute(
            """
            SELECT job_id, status, length(result_json) AS rlen, result_json
            FROM core_jobs
            WHERE kind='package_screen' AND result_json<>''
            ORDER BY CASE WHEN status='done' THEN 0 ELSE 1 END,
                     COALESCE(finished_at, updated_at, created_at) DESC, rowid DESC
            """
        ).fetchall()
        for idx, r in enumerate(screen_rows):
            jid = str(r["job_id"])
            rlen = int(r["rlen"] or 0)
            if idx == 0 and str(r["status"]) == "done":
                latest_screen_id = jid
                if rlen > 65536:
                    parsed = json.loads(r["result_json"])
                    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                        latest_screen_items = len(parsed["items"])
                        compact = _persist_screen_items_in_tx(db, jid, parsed)
                        db.execute(
                            "UPDATE core_jobs SET result_json=? WHERE job_id=?",
                            (json.dumps(compact, ensure_ascii=False, default=str), jid),
                        )
                        migrated_latest = True
            else:
                if rlen > 8192:
                    try:
                        parsed = json.loads(r["result_json"])
                        if isinstance(parsed, dict) and "items" in parsed:
                            compact = _compute_screen_summary(parsed.get("items") or [], parsed)
                            compact["items_materialized"] = False
                            compact["items_pruned"] = True
                            db.execute(
                                "UPDATE core_jobs SET result_json=? WHERE job_id=?",
                                (json.dumps(compact, ensure_ascii=False, default=str), jid),
                            )
                            trimmed_screen_jobs += 1
                    except Exception:
                        pass
        if latest_screen_id:
            db.execute("DELETE FROM core_screen_items WHERE job_id<>?", (latest_screen_id,))

        # 其他 job 类型保留最近 keep_recent_non_screen 条全量，其余旧记录截断大 result_json 仅留汇总
        other_kinds = [k for k in VALID_JOB_KINDS if k != "package_screen"]
        for k in other_kinds:
            rows = db.execute(
                """
                SELECT job_id, length(result_json) AS rlen, result_json
                FROM core_jobs
                WHERE kind=? AND status IN ('done','failed','cancelled','interrupted') AND result_json<>''
                ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, rowid DESC
                """,
                (k,),
            ).fetchall()
            for r in rows[max(1, int(keep_recent_non_screen)):]:
                if int(r["rlen"] or 0) <= 16384:
                    continue
                try:
                    parsed = json.loads(r["result_json"])
                    if isinstance(parsed, dict):
                        compact_other = {
                            kk: vv for kk, vv in parsed.items()
                            if not isinstance(vv, list) or len(vv) <= 20
                        }
                        compact_other["truncated_for_storage"] = True
                        db.execute(
                            "UPDATE core_jobs SET result_json=? WHERE job_id=?",
                            (json.dumps(compact_other, ensure_ascii=False, default=str), str(r["job_id"])),
                        )
                        trimmed_other_jobs += 1
                except Exception:
                    pass

    vacuumed = False
    if run_vacuum and (migrated_latest or trimmed_screen_jobs > 0 or trimmed_other_jobs > 0):
        try:
            write_lock = getattr(store, "_write_lock", None)
            if write_lock is not None:
                write_lock.acquire()
            try:
                conn = store._connect(read_only=False)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("VACUUM")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    vacuumed = True
                finally:
                    conn.close()
            finally:
                if write_lock is not None:
                    write_lock.release()
        except Exception as exc:
            _logger.warning("PT115 compact_core_jobs_history VACUUM 跳过: %s", exc)

    after_bytes = _db_file_size(store)
    if migrated_latest or trimmed_screen_jobs > 0 or trimmed_other_jobs > 0:
        _logger.info(
            "PT115 数据库历史任务瘦身完成：migrated_latest=%s(%d items), trimmed_screen=%d, trimmed_other=%d, vacuumed=%s, size %d -> %d bytes",
            migrated_latest, latest_screen_items, trimmed_screen_jobs, trimmed_other_jobs, vacuumed, before_bytes, after_bytes,
        )
    return {
        "migrated_latest": migrated_latest,
        "latest_screen_id": latest_screen_id,
        "latest_screen_items": latest_screen_items,
        "trimmed_screen_jobs": trimmed_screen_jobs,
        "trimmed_other_jobs": trimmed_other_jobs,
        "vacuumed": vacuumed,
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "freed_bytes": max(0, before_bytes - after_bytes),
    }


class CoreJobManager:
    """管理后台扫描任务线程，防重复并发，确保插件停用时安全收尾。"""

    def __init__(
        self,
        *,
        write_store_factory: Callable[[], AbstractContextManager],
        read_store_factory: Callable[[], Any],
        progress_interval: float = 0.4,
    ) -> None:
        self._write_store_factory = write_store_factory
        self._read_store_factory = read_store_factory
        self._progress_interval = progress_interval
        self._lock = Lock()
        self._cancel = Event()
        self._active: dict[str, tuple[str, Thread, Event, str]] = {}

    def active_job_ids(self) -> set[str]:
        with self._lock:
            alive: set[str] = set()
            for k, entry in list(self._active.items()):
                if entry[1].is_alive():
                    alive.add(entry[0])
                else:
                    self._active.pop(k, None)
            return alive

    def is_running(self, kind: str) -> str | None:
        with self._lock:
            entry = self._active.get(kind)
            if entry and entry[1].is_alive():
                return entry[0]
            self._active.pop(kind, None)
            return None

    def cancel_kind(self, kind: str) -> dict[str, Any]:
        with self._lock:
            entry = self._active.get(kind)
            if entry and entry[1].is_alive():
                entry[2].set()
                return {"stopped": True, "job_id": entry[0], "kind": kind, "real_115_writes": 0}
        return {"stopped": False, "job_id": "", "kind": kind, "real_115_writes": 0}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        jid = str(job_id or "").strip()
        with self._lock:
            for kind, entry in list(self._active.items()):
                if entry[0] == jid and entry[1].is_alive():
                    entry[2].set()
                    return {"stopped": True, "job_id": jid, "kind": kind, "real_115_writes": 0}
        return {"stopped": False, "job_id": jid, "kind": "", "real_115_writes": 0}

    def submit(
        self,
        kind: str,
        runner: Callable[[Callable[[str, dict[str, Any]], None], Event], tuple[dict[str, Any], dict[str, Any]]],
        *,
        on_done: Callable[[str, dict[str, Any]], None] | None = None,
        dedupe_key: str = "",
    ) -> dict[str, Any]:
        req_key = str(dedupe_key or "").strip()
        with self._lock:
            for k in list(self._active):
                if not self._active[k][1].is_alive():
                    self._active.pop(k, None)
            existing = self._active.get(kind)
            if existing and existing[1].is_alive():
                existing_id = existing[0]
                existing_key = existing[3] if len(existing) > 3 else ""
                if req_key and existing_key != req_key:
                    raise JobConflictError(
                        f"后台已有另一项 {kind} 任务（{existing_id}）正在运行，请等待完成后再试",
                        active_kind=kind,
                        active_job_id=existing_id,
                    )
                store = self._read_store_factory()
                job = get_job(store, existing_id) if store else None
                if job:
                    return {**job, "already_running": True}
                return {"job_id": existing_id, "kind": kind, "status": "running", "already_running": True, "real_115_writes": 0}
            if kind in MUTEX_WRITE_KINDS:
                for other_kind, entry in self._active.items():
                    if other_kind in MUTEX_WRITE_KINDS and other_kind != kind and entry[1].is_alive():
                        raise JobConflictError(
                            f"后台已有互斥写任务 {other_kind} ({entry[0]}) 正在运行，请等待完成后再试",
                            active_kind=other_kind,
                            active_job_id=entry[0],
                        )

            self._cancel.clear()
            job_cancel = Event()
            with self._write_store_factory() as store:
                job = create_job(store, kind)
            job_id = job["job_id"]

            def _worker() -> None:
                last_flush = 0.0
                last_phase = "starting"
                latest_progress = dict(job["progress"])

                def report(phase: str, patch: dict[str, Any]) -> None:
                    nonlocal last_flush, last_phase
                    latest_progress.update(patch or {})
                    now_mono = monotonic()
                    if phase != last_phase or (now_mono - last_flush) >= self._progress_interval:
                        last_phase = phase
                        last_flush = now_mono
                        try:
                            with self._write_store_factory() as s:
                                update_job_progress(s, job_id, phase=phase, progress=latest_progress)
                        except Exception:
                            pass

                finished_done = False
                done_result: dict[str, Any] | None = None
                try:
                    result, final_progress = runner(report, job_cancel)
                    latest_progress.update(final_progress or {})
                    if job_cancel.is_set() or self._cancel.is_set():
                        with self._write_store_factory() as s:
                            finish_job(
                                s, job_id, status="cancelled", phase="cancelled",
                                progress=latest_progress, result=result,
                                error=str(latest_progress.get("message") or "后台任务已停止"),
                            )
                    else:
                        with self._write_store_factory() as s:
                            finish_job(
                                s, job_id, status="done", phase="done",
                                progress=latest_progress, result=result, error="",
                            )
                        finished_done = True
                        done_result = result
                except Exception as exc:
                    latest_progress["message"] = f"任务失败：{exc}"
                    try:
                        with self._write_store_factory() as s:
                            finish_job(
                                s, job_id, status="failed", phase="failed",
                                progress=latest_progress, result=None,
                                error=str(exc) or exc.__class__.__name__,
                            )
                    except Exception:
                        pass
                finally:
                    with self._lock:
                        cur = self._active.get(kind)
                        if cur and cur[0] == job_id:
                            self._active.pop(kind, None)
                if finished_done and callable(on_done):
                    try:
                        on_done(job_id, done_result if isinstance(done_result, dict) else {})
                    except Exception:
                        pass

            thread = Thread(target=_worker, name=f"pt115-{kind}-{job_id[-8:]}", daemon=True)
            self._active[kind] = (job_id, thread, job_cancel, req_key)
            thread.start()
            return {**job, "already_running": False}

    def stop(self, timeout: float = 2.0) -> None:
        self._cancel.set()
        with self._lock:
            entries = list(self._active.values())
        for entry in entries:
            entry[2].set()
        deadline = monotonic() + timeout
        for entry in entries:
            remaining = max(0.0, deadline - monotonic())
            entry[1].join(timeout=remaining)
        with self._lock:
            for k in list(self._active):
                if not self._active[k][1].is_alive():
                    self._active.pop(k, None)
