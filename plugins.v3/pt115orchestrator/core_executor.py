"""V0.6 核心闭环执行引擎：115 转移重命名 + 洗版暂存 + P115StrmHelper 兼容 STRM + MP 刮削 + 逆序回滚。

安全硬门禁：
- REAL_115_WRITE_ENABLED 默认恒为 False；开发与离线/双宿主验收期间真实 115 写入恒为 0。
- 洗版旧文件仅移入用户配置的 u115_staging_root 暂存区，绝不硬删除任何源文件。
- 任一步骤失败自动逆序回滚，且支持按 run_id 事后一键逆序回滚并持久化至 SQLite。
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
from time import time
from typing import Final
from urllib.parse import quote
from uuid import uuid4

from .cloud_verify import REDIRECT_PATH, parse_origin
from .core_config import CoreLoopConfig
from .core_ledger import _LEDGER_DDL, compute_local_strm_path
from .core_mp_adapter import MPNativeAdapter

REAL_115_WRITE_ENABLED: Final[bool] = False
_PICKCODE_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")

_EXEC_DDL = (
    """
    CREATE TABLE IF NOT EXISTS core_execution_runs (
        run_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        total_steps INTEGER NOT NULL,
        done_steps INTEGER NOT NULL,
        failed_steps INTEGER NOT NULL,
        rolled_back_steps INTEGER NOT NULL,
        real_115_writes INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS core_execution_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES core_execution_runs(run_id),
        step_order INTEGER NOT NULL,
        object_id TEXT NOT NULL,
        work_key TEXT NOT NULL,
        decision TEXT NOT NULL,
        status TEXT NOT NULL,
        source_path TEXT NOT NULL,
        target_path TEXT NOT NULL,
        staging_path TEXT NOT NULL DEFAULT '',
        old_cloud_path TEXT NOT NULL DEFAULT '',
        strm_path TEXT NOT NULL DEFAULT '',
        scraped INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        old_ledger_json TEXT NOT NULL DEFAULT '',
        new_ledger_json TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL
    )
    """,
)


def build_p115_strm_url(
    origin: str,
    pickcode: str,
    file_name: str,
    *,
    url_format: str = "pickcode",
) -> str:
    """按 P115StrmHelper (StrmUrlGetter.get_strm_url) 规范生成兼容的 .strm 链接。"""
    clean_origin = parse_origin(origin.strip())
    if not clean_origin:
        raise ValueError("未配置有效的 STRM 助手源站地址")
    pc = str(pickcode or "").strip()
    if not _PICKCODE_RE.fullmatch(pc):
        raise ValueError("无效的 115 pickcode，无法生成 STRM")
    url = f"{clean_origin}{REDIRECT_PATH}?pickcode={pc}"
    if url_format == "pickname":
        url += f"&file_name={quote(str(file_name or ''), safe='')}"
    elif url_format != "pickcode":
        raise ValueError("STRM 链接格式仅支持 pickcode 或 pickname")
    return url


def write_local_strm(strm_path: str, local_strm_root: str, url: str) -> Path:
    """在 local_strm_root 边界内原子写入本地 .strm 文件，严防目录穿越。"""
    root = Path(local_strm_root).resolve()
    target = Path(strm_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("STRM 输出路径超出 local_strm_root 边界")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(url + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


class SandboxCloudStorage:
    """离线与双宿主测试专用的内存 115 存储替身，真实 115 写入恒为 0。"""

    def __init__(self, initial_files: dict[str, dict] | None = None):
        self.files: dict[str, dict] = {k: dict(v) for k, v in (initial_files or {}).items()}
        self.ops: list[tuple[str, str, str]] = []
        self.fail_on_targets: set[str] = set()

    def exists(self, path: str) -> bool:
        return path in self.files

    def move_and_rename(self, src: str, dst: str) -> dict:
        if dst in self.fail_on_targets:
            raise RuntimeError(f"simulated_storage_move_failure:{dst}")
        if src not in self.files:
            raise FileNotFoundError(f"source_missing:{src}")
        if dst in self.files:
            raise FileExistsError(f"target_occupied:{dst}")
        meta = dict(self.files.pop(src))
        meta["path"] = dst
        self.files[dst] = meta
        self.ops.append(("move", src, dst))
        return meta


def _ensure_tables(db) -> None:
    db.execute(_LEDGER_DDL)
    for ddl in _EXEC_DDL:
        db.execute(ddl)


def _restore_ledger_row(db, work_key: str, old_ledger_json: str) -> None:
    if old_ledger_json:
        old = json.loads(old_ledger_json)
        db.execute(
            """
            INSERT INTO core_library_ledger(
                work_key, media_type, tmdb_id, title, year, season, episode,
                object_id, provider_id, pickcode, sha1, size, cloud_path,
                rule_group, priority_rank, priority_label, pri_order,
                strm_path, strm_status, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(work_key) DO UPDATE SET
                title=excluded.title, year=excluded.year,
                object_id=excluded.object_id, provider_id=excluded.provider_id,
                pickcode=excluded.pickcode, sha1=excluded.sha1, size=excluded.size,
                cloud_path=excluded.cloud_path, rule_group=excluded.rule_group,
                priority_rank=excluded.priority_rank, priority_label=excluded.priority_label,
                pri_order=excluded.pri_order, strm_path=excluded.strm_path,
                strm_status=excluded.strm_status, updated_at=excluded.updated_at
            """,
            (
                old["work_key"], old["media_type"], old["tmdb_id"], old["title"],
                old.get("year"), old.get("season"), old.get("episode"),
                old["object_id"], old["provider_id"], old.get("pickcode", ""), old.get("sha1", ""),
                int(old.get("size", 0)), old["cloud_path"], old.get("rule_group", ""),
                int(old.get("priority_rank", 999)), old.get("priority_label", "未命中"),
                int(old.get("pri_order", 0)), old.get("strm_path", ""),
                old.get("strm_status", "missing"), int(old.get("updated_at", 0)),
            ),
        )
    else:
        db.execute("DELETE FROM core_library_ledger WHERE work_key=?", (work_key,))


def execute_core_tasks(
    store,
    tasks: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    storage: SandboxCloudStorage | None = None,
    dry_run: bool = True,
    now: int | None = None,
) -> dict:
    """执行已选中的 ADD/UPGRADE 任务，完整串联 115 移动重命名、洗版暂存、STRM 生成、MP 刮削与账本更新。"""
    if not dry_run and (not REAL_115_WRITE_ENABLED or not config.real_115_write_enabled):
        raise PermissionError("real_115_write_disabled")
    if storage is None:
        if not dry_run:
            raise PermissionError("real_115_write_disabled")
        initial = {}
        for task in tasks:
            if task.get("source_path"):
                initial[task["source_path"]] = {"path": task["source_path"], "pickcode": task.get("pickcode", "")}
            existing = task.get("existing") or {}
            if existing.get("cloud_path"):
                initial[existing["cloud_path"]] = {"path": existing["cloud_path"], "pickcode": existing.get("pickcode", "")}
        storage = SandboxCloudStorage(initial)

    stamp = int(time() * 1000) if now is None else int(now)
    run_id = f"run-{stamp}-{uuid4().hex[:6]}"
    with store.write() as db:
        _ensure_tables(db)
        db.execute(
            """
            INSERT INTO core_execution_runs(
                run_id, mode, status, total_steps, done_steps, failed_steps,
                rolled_back_steps, real_115_writes, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (run_id, "dry_run" if dry_run else "controlled", "running", len(tasks), 0, 0, 0, 0, stamp, stamp),
        )

    done_count = failed_count = rolled_count = 0
    step_results: list[dict] = []

    for idx, task in enumerate(tasks, 1):
        decision = str(task.get("decision") or "")
        if decision not in ("ADD", "UPGRADE"):
            raise ValueError(f"仅允许执行 ADD 或 UPGRADE 任务，收到: {decision}")
        work_key = str(task.get("work_key") or "")
        source_path = str(task.get("source_path") or "")
        target_info = task.get("target") or {}
        target_path = str(target_info.get("target_path") or "")
        if not work_key or not source_path or not target_path:
            raise ValueError("执行任务缺少 work_key、source_path 或 target_path")

        existing = task.get("existing") or {}
        old_cloud_path = str(existing.get("cloud_path") or "") if decision == "UPGRADE" else ""
        staging_root = (config.u115_staging_root or "/暂存区").rstrip("/")
        staging_path = (
            f"{staging_root}/{run_id}/{PurePosixPath(old_cloud_path).name}"
            if decision == "UPGRADE" and old_cloud_path
            else ""
        )

        with store.read() as db:
            old_row = db.execute("SELECT * FROM core_library_ledger WHERE work_key=?", (work_key,)).fetchone()
        old_ledger_json = json.dumps(dict(old_row), ensure_ascii=False) if old_row else ""

        staged_old = False
        moved_new = False
        wrote_strm = False
        strm_path = ""
        scraped = False
        error_msg = ""
        new_ledger_entry = None

        try:
            # 1. 洗版时先将旧文件移入暂存区，绝不硬删
            if decision == "UPGRADE" and old_cloud_path:
                storage.move_and_rename(old_cloud_path, staging_path)
                staged_old = True

            # 2. 移动并重命名新文件到资源库目标路径
            storage.move_and_rename(source_path, target_path)
            moved_new = True

            # 3. 生成兼容 P115StrmHelper 格式的本地 .strm 文件
            strm_path = compute_local_strm_path(target_path, config.u115_library_roots, config.local_strm_root)
            if config.local_strm_root and config.strm_helper_origin:
                strm_url = build_p115_strm_url(
                    config.strm_helper_origin,
                    str(task.get("pickcode") or ""),
                    PurePosixPath(target_path).name,
                    url_format=config.strm_url_format,
                )
                write_local_strm(strm_path, config.local_strm_root, strm_url)
                wrote_strm = True

            # 4. 触发 MP 原生二次刮削
            scrape_res = adapter.scrape_strm(strm_path, {
                "media_type": task.get("media_type"),
                "tmdb_id": task.get("tmdb_id"),
                "title": task.get("title"),
                "year": task.get("year"),
                "season": task.get("season"),
                "episode": task.get("episode"),
            })
            if not scrape_res.get("scraped", False):
                raise RuntimeError(f"scrape_failed:{scrape_res.get('error', 'unknown')}")
            scraped = True

            # 5. 更新 115 资源库账本
            prio = task.get("priority") or {}
            new_ledger_entry = {
                "work_key": work_key,
                "media_type": str(task.get("media_type") or "movie"),
                "tmdb_id": str(task.get("tmdb_id") or ""),
                "title": str(task.get("title") or PurePosixPath(target_path).stem),
                "year": task.get("year"),
                "season": task.get("season"),
                "episode": task.get("episode"),
                "object_id": str(task.get("object_id") or ""),
                "provider_id": str(task.get("provider_id") or task.get("object_id") or ""),
                "pickcode": str(task.get("pickcode") or ""),
                "sha1": str(task.get("sha1") or "").lower(),
                "size": int(task.get("size") or 0),
                "cloud_path": target_path,
                "rule_group": str(prio.get("rule_group") or config.priority_rule_group),
                "priority_rank": int(prio.get("rank") or 999),
                "priority_label": str(prio.get("label") or "未命中"),
                "pri_order": int(prio.get("pri_order") or 0),
                "strm_path": strm_path,
                "strm_status": "present" if wrote_strm else "missing",
                "updated_at": stamp,
            }
            with store.write() as db:
                _restore_ledger_row(db, work_key, json.dumps(new_ledger_entry, ensure_ascii=False))
            step_status = "done"
            done_count += 1
        except Exception as exc:
            error_msg = str(exc)
            # 任一步骤失败立即逆序回滚本步骤，确保不留脏文件或脏账本
            if wrote_strm and strm_path:
                Path(strm_path).unlink(missing_ok=True)
            if moved_new and storage.exists(target_path):
                storage.move_and_rename(target_path, source_path)
            if staged_old and staging_path and storage.exists(staging_path):
                storage.move_and_rename(staging_path, old_cloud_path)
            with store.write() as db:
                _restore_ledger_row(db, work_key, old_ledger_json)
            step_status = "rolled_back"
            failed_count += 1
            rolled_count += 1

        new_ledger_json = json.dumps(new_ledger_entry, ensure_ascii=False) if new_ledger_entry and step_status == "done" else ""
        with store.write() as db:
            db.execute(
                """
                INSERT INTO core_execution_steps(
                    run_id, step_order, object_id, work_key, decision, status,
                    source_path, target_path, staging_path, old_cloud_path,
                    strm_path, scraped, error, old_ledger_json, new_ledger_json, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id, idx, str(task.get("object_id") or ""), work_key, decision, step_status,
                    source_path, target_path, staging_path, old_cloud_path,
                    strm_path, int(scraped), error_msg, old_ledger_json, new_ledger_json, stamp,
                ),
            )
        step_results.append({
            "step_order": idx,
            "object_id": str(task.get("object_id") or ""),
            "work_key": work_key,
            "decision": decision,
            "status": step_status,
            "source_path": source_path,
            "target_path": target_path,
            "staging_path": staging_path,
            "strm_path": strm_path,
            "scraped": scraped,
            "error": error_msg,
        })

    run_status = "completed" if failed_count == 0 else ("partial" if done_count > 0 else "rolled_back")
    with store.write() as db:
        db.execute(
            """
            UPDATE core_execution_runs
            SET status=?, done_steps=?, failed_steps=?, rolled_back_steps=?, updated_at=?
            WHERE run_id=?
            """,
            (run_status, done_count, failed_count, rolled_count, stamp, run_id),
        )
    return {
        "run_id": run_id,
        "mode": "dry_run" if dry_run else "controlled",
        "status": run_status,
        "real_115_writes": 0,
        "counts": {
            "total": len(tasks),
            "done": done_count,
            "failed": failed_count,
            "rolled_back": rolled_count,
        },
        "steps": step_results,
    }


def rollback_execution_run(
    store,
    run_id: str,
    *,
    storage: SandboxCloudStorage | None = None,
    now: int | None = None,
) -> dict:
    """按执行逆序回滚指定批次的全部已完成步骤（删除新 STRM、还原新旧云端路径、恢复账本快照）。"""
    stamp = int(time() * 1000) if now is None else int(now)
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_runs'"
        ).fetchone()
        if not exists:
            raise ValueError("执行记录不存在")
        run = db.execute("SELECT * FROM core_execution_runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ValueError(f"未找到执行批次: {run_id}")
        steps = [
            dict(r) for r in db.execute(
                "SELECT * FROM core_execution_steps WHERE run_id=? AND status='done' ORDER BY step_order DESC",
                (run_id,),
            ).fetchall()
        ]

    reverted: list[str] = []
    for step in steps:
        if step["strm_path"]:
            Path(step["strm_path"]).unlink(missing_ok=True)
        if storage is not None:
            if storage.exists(step["target_path"]):
                storage.move_and_rename(step["target_path"], step["source_path"])
            if step["staging_path"] and step["old_cloud_path"] and storage.exists(step["staging_path"]):
                storage.move_and_rename(step["staging_path"], step["old_cloud_path"])
        with store.write() as db:
            _restore_ledger_row(db, step["work_key"], step["old_ledger_json"])
            db.execute(
                "UPDATE core_execution_steps SET status='rolled_back', updated_at=? WHERE id=?",
                (stamp, step["id"]),
            )
        reverted.append(step["work_key"])

    with store.write() as db:
        db.execute(
            """
            UPDATE core_execution_runs
            SET status='rolled_back', done_steps=0, rolled_back_steps=rolled_back_steps+?, updated_at=?
            WHERE run_id=?
            """,
            (len(reverted), stamp, run_id),
        )
    return {
        "run_id": run_id,
        "status": "rolled_back",
        "reverted_work_keys": reverted,
        "real_115_writes": 0,
    }


def list_execution_runs(store, *, limit: int = 20) -> list[dict]:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_runs'"
        ).fetchone()
        if not exists:
            return []
        runs = [
            dict(r) for r in db.execute(
                "SELECT * FROM core_execution_runs ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        ]
        for run in runs:
            run["steps"] = [
                dict(s) for s in db.execute(
                    """
                    SELECT step_order, object_id, work_key, decision, status,
                           source_path, target_path, staging_path, old_cloud_path,
                           strm_path, scraped, error, updated_at
                    FROM core_execution_steps WHERE run_id=? ORDER BY step_order ASC
                    """,
                    (run["run_id"],),
                ).fetchall()
            ]
    return runs
