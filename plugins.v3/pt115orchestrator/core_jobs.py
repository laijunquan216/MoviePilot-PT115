"""V0.6 后台异步扫描任务管理器（SQLite 持久化 + 实时进度 + 安全退出）。"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
import json
from threading import Event, Lock, Thread
from time import monotonic, time
from typing import Any
from uuid import uuid4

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
)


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
        for ddl in _JOBS_DDL:
            db.execute(ddl)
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
        for ddl in _JOBS_DDL:
            db.execute(ddl)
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
    result_json = json.dumps(result, ensure_ascii=False, default=str) if result is not None else ""
    with store.write() as db:
        for ddl in _JOBS_DDL:
            db.execute(ddl)
        db.execute(
            """
            UPDATE core_jobs
            SET status=?, phase=?, progress_json=?, result_json=?, error=?, updated_at=?, finished_at=?
            WHERE job_id=?
            """,
            (status, phase, json.dumps(merged, ensure_ascii=False), result_json, str(error or ""), stamp, stamp, job_id),
        )


def get_job(store, job_id: str) -> dict[str, Any] | None:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_jobs'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute("SELECT * FROM core_jobs WHERE job_id=?", (job_id,)).fetchone()
    return _row_to_job(row) if row is not None else None


def get_latest_job(store, kind: str = "") -> dict[str, Any] | None:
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
    return _row_to_job(row) if row is not None else None


def get_latest_done_job(store, kind: str = "") -> dict[str, Any] | None:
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
    return _row_to_job(row) if row is not None else None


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


def update_job_result(store, job_id: str, result: dict[str, Any], *, now: int | None = None) -> None:
    stamp = int(time() * 1000) if now is None else int(now)
    with store.write() as db:
        for ddl in _JOBS_DDL:
            db.execute(ddl)
        db.execute(
            "UPDATE core_jobs SET result_json=?, updated_at=? WHERE job_id=?",
            (json.dumps(result, ensure_ascii=False, default=str), stamp, job_id),
        )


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
