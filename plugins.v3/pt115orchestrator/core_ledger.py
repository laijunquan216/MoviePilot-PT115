"""115 资源库账本与大包扫描三态筛选引擎（新增入库 / 洗版替换 / 留在原大包）。"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from time import time

from .core_config import CoreLoopConfig
from .core_mp_adapter import MPNativeAdapter
from .package_groups import _VIDEOS

_VIDEO_EXTS = _VIDEOS | {"ts", "m2ts", "flv", "wmv", "rmvb", "iso"}

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS core_library_ledger (
    work_key TEXT PRIMARY KEY,
    media_type TEXT NOT NULL,
    tmdb_id TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    season INTEGER,
    episode INTEGER,
    object_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    pickcode TEXT NOT NULL DEFAULT '',
    sha1 TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    cloud_path TEXT NOT NULL,
    rule_group TEXT NOT NULL DEFAULT '',
    priority_rank INTEGER NOT NULL DEFAULT 999,
    priority_label TEXT NOT NULL DEFAULT '未命中',
    pri_order INTEGER NOT NULL DEFAULT 0,
    strm_path TEXT NOT NULL DEFAULT '',
    strm_status TEXT NOT NULL DEFAULT 'missing',
    updated_at INTEGER NOT NULL
)
"""


def build_work_key(recognition: dict) -> str | None:
    media_type = recognition.get("media_type")
    tmdb_id = str(recognition.get("tmdb_id") or "").strip()
    if media_type not in ("movie", "tv") or not tmdb_id:
        return None
    if media_type == "tv":
        season = recognition.get("season")
        episode = recognition.get("episode")
        if season is None or episode is None:
            return None
        return f"tv:{tmdb_id}:S{int(season):02d}E{int(episode):02d}"
    return f"movie:{tmdb_id}"


def is_video_file(name: str) -> bool:
    return PurePosixPath(name).suffix.lstrip(".").lower() in _VIDEO_EXTS


def compute_local_strm_path(cloud_path: str, library_roots: tuple[str, ...], local_strm_root: str) -> str:
    if not local_strm_root:
        return ""
    cp = PurePosixPath(cloud_path)
    rel = None
    for root in library_roots:
        rp = PurePosixPath(root)
        if cp.is_relative_to(rp):
            rel = cp.relative_to(rp)
            break
    if rel is None:
        rel = PurePosixPath(cp.name)
    out = PurePosixPath(local_strm_root) / rel
    return str(out.with_name(f"{out.name}.strm") if out.suffix.lower() == ".iso" else out.with_suffix(".strm"))


def _pick_library_root(media_type: str, library_roots: tuple[str, ...]) -> str:
    if not library_roots:
        return "/媒体库"
    if len(library_roots) == 1:
        return library_roots[0]
    hint = "剧" if media_type == "tv" else "电影"
    for root in library_roots:
        if hint in root:
            return root
    return library_roots[0]


def sync_library_ledger(
    store,
    library_files: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    now: int | None = None,
) -> dict:
    """将 115 资源库已索引文件同步至资源库账本，记录命中优先级档位与本地 STRM 状态。"""
    stamp = int(time() * 1000) if now is None else int(now)
    best_by_work: dict[str, dict] = {}
    unrecognized = 0

    for raw in library_files:
        if raw.get("kind", "file") != "file":
            continue
        cloud_path = str(raw.get("path") or raw.get("cloud_path") or "")
        name = str(raw.get("name") or PurePosixPath(cloud_path).name)
        if not cloud_path or not is_video_file(name):
            continue
        rec = adapter.recognize(cloud_path)
        work_key = build_work_key(rec) if rec else None
        if not rec or not work_key:
            unrecognized += 1
            continue
        size = int(raw.get("size") or 0)
        parent_name = PurePosixPath(cloud_path).parent.name
        prio = adapter.evaluate_priority(
            name,
            rule_group=config.priority_rule_group,
            size=size,
            mediainfo=rec.get("mediainfo"),
            description=parent_name,
        )
        pri_order = int(prio["pri_order"]) if prio else 0
        rank = int(prio["rank"]) if prio else 999
        label = str(prio["label"]) if prio else "未命中"
        strm_path = compute_local_strm_path(cloud_path, config.u115_library_roots, config.local_strm_root)
        strm_status = "present" if (strm_path and Path(strm_path).is_file()) else "missing"

        entry = {
            "work_key": work_key,
            "media_type": rec["media_type"],
            "tmdb_id": str(rec["tmdb_id"]),
            "title": str(rec.get("title") or name),
            "year": rec.get("year"),
            "season": rec.get("season"),
            "episode": rec.get("episode"),
            "object_id": str(raw.get("id", raw.get("object_id", raw.get("provider_id", "")))),
            "provider_id": str(raw.get("provider_id") or raw.get("id", "")),
            "pickcode": str(raw.get("pickcode") or ""),
            "sha1": str(raw.get("sha1") or "").lower(),
            "size": size,
            "cloud_path": cloud_path,
            "rule_group": config.priority_rule_group,
            "priority_rank": rank,
            "priority_label": label,
            "pri_order": pri_order,
            "strm_path": strm_path,
            "strm_status": strm_status,
            "updated_at": stamp,
        }
        prev = best_by_work.get(work_key)
        if prev is None or entry["pri_order"] > prev["pri_order"]:
            best_by_work[work_key] = entry

    with store.write() as db:
        db.execute(_LEDGER_DDL)
        for entry in best_by_work.values():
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
                    entry["work_key"], entry["media_type"], entry["tmdb_id"], entry["title"],
                    entry["year"], entry["season"], entry["episode"],
                    entry["object_id"], entry["provider_id"], entry["pickcode"], entry["sha1"],
                    entry["size"], entry["cloud_path"], entry["rule_group"],
                    entry["priority_rank"], entry["priority_label"], entry["pri_order"],
                    entry["strm_path"], entry["strm_status"], entry["updated_at"],
                ),
            )
    return {
        "indexed": len(best_by_work),
        "unrecognized": unrecognized,
        "rule_group": config.priority_rule_group,
        "real_115_writes": 0,
    }


def list_library_ledger(
    store,
    *,
    media_type: str = "",
    query: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {"total": 0, "page": page, "page_size": page_size, "items": []}
        where = ["1=1"]
        params: list[object] = []
        if media_type in ("movie", "tv"):
            where.append("media_type=?")
            params.append(media_type)
        if query:
            where.append("(instr(lower(title), lower(?))>0 OR instr(lower(cloud_path), lower(?))>0 OR tmdb_id=?)")
            params.extend([query, query, query])
        clause = " AND ".join(where)
        total = db.execute(f"SELECT COUNT(*) FROM core_library_ledger WHERE {clause}", params).fetchone()[0]
        rows = db.execute(
            f"SELECT * FROM core_library_ledger WHERE {clause} ORDER BY updated_at DESC, work_key ASC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [dict(row) for row in rows],
    }


def _load_ledger_maps(store) -> tuple[dict[str, dict], set[tuple[str, int]]]:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not exists:
            return {}, set()
        rows = [dict(r) for r in db.execute("SELECT * FROM core_library_ledger").fetchall()]
    by_work = {row["work_key"]: row for row in rows}
    exact_pairs = {(row["sha1"].lower(), int(row["size"])) for row in rows if row["sha1"] and row["size"] > 0}
    return by_work, exact_pairs


def screen_package_files(
    store,
    package_files: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
) -> dict:
    """大包扫描三态筛选引擎：输出 ADD（新增入库）/ UPGRADE（洗版替换）/ KEEP_IN_PACKAGE（留在原大包）。"""
    ledger_by_work, ledger_exact = _load_ledger_maps(store)
    results: list[dict] = []
    counts = {"ADD": 0, "UPGRADE": 0, "KEEP_IN_PACKAGE": 0}

    for raw in package_files:
        if raw.get("kind", "file") != "file":
            continue
        cloud_path = str(raw.get("path") or raw.get("cloud_path") or "")
        name = str(raw.get("name") or PurePosixPath(cloud_path).name)
        if not cloud_path or not is_video_file(name):
            continue
        oid = str(raw.get("id", raw.get("object_id", raw.get("provider_id", ""))))
        provider_id = str(raw.get("provider_id") or oid)
        pickcode = str(raw.get("pickcode") or "")
        sha1 = str(raw.get("sha1") or "").lower()
        size = int(raw.get("size") or 0)

        # 1. 精确 SHA1+大小重复直接留在原大包
        if sha1 and size > 0 and (sha1, size) in ledger_exact:
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": None,
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "reason": "与资源库现有文件完全重复（SHA1 与大小一致），留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        # 2. MP 原生识别
        rec = adapter.recognize(cloud_path)
        work_key = build_work_key(rec) if rec else None
        if not rec or not work_key:
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": None,
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "reason": "影视身份未确认，留在原大包",
                "priority": None,
                "existing": None,
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        # 3. MP 原生优先级规则组求值（同时传入父目录名作为描述线索，兼容目录承载质量标签的 115 资源包）
        parent_name = PurePosixPath(cloud_path).parent.name
        prio = adapter.evaluate_priority(
            name,
            rule_group=config.priority_rule_group,
            size=size,
            mediainfo=rec.get("mediainfo"),
            description=parent_name,
        )
        if not prio:
            counts["KEEP_IN_PACKAGE"] += 1
            results.append({
                "object_id": oid,
                "provider_id": provider_id,
                "pickcode": pickcode,
                "sha1": sha1,
                "size": size,
                "name": name,
                "source_path": cloud_path,
                "work_key": work_key,
                "media_type": rec["media_type"],
                "tmdb_id": str(rec["tmdb_id"]),
                "title": rec["title"],
                "year": rec.get("year"),
                "season": rec.get("season"),
                "episode": rec.get("episode"),
                "decision": "KEEP_IN_PACKAGE",
                "decision_label": "留在原大包",
                "reason": f"未命中优先级规则组「{config.priority_rule_group}」或触发排除项，留在原大包",
                "priority": None,
                "existing": ledger_by_work.get(work_key),
                "target": None,
                "staging_path": "",
                "real_115_writes": 0,
            })
            continue

        lib_root = _pick_library_root(rec["media_type"], config.u115_library_roots)
        target_info = adapter.recommend_target(cloud_path, rec, library_root=lib_root)
        existing = ledger_by_work.get(work_key)

        if existing is None:
            decision = "ADD"
            decision_label = "新增入库"
            reason = f"资源库缺失且命中 {prio['label']}，建议新增入库"
            staging_path = ""
            upgrade_compare = None
        elif int(prio["pri_order"]) > int(existing["pri_order"]):
            decision = "UPGRADE"
            decision_label = "洗版替换"
            reason = f"新版本 {prio['label']} 优于库内 {existing['priority_label']}，建议洗版替换（旧文件移入暂存区）"
            staging_root = (config.u115_staging_root or "/暂存区").rstrip("/")
            staging_path = f"{staging_root}/{PurePosixPath(existing['cloud_path']).name}"
            upgrade_compare = {
                "old_label": existing["priority_label"],
                "old_rank": existing["priority_rank"],
                "old_pri_order": existing["pri_order"],
                "new_label": prio["label"],
                "new_rank": prio["rank"],
                "new_pri_order": prio["pri_order"],
                "old_cloud_path": existing["cloud_path"],
                "old_object_id": existing["object_id"],
            }
        else:
            decision = "KEEP_IN_PACKAGE"
            decision_label = "留在原大包"
            reason = f"新版本 {prio['label']} 不优于库内 {existing['priority_label']}，留在原大包"
            staging_path = ""
            upgrade_compare = None

        counts[decision] += 1
        results.append({
            "object_id": oid,
            "provider_id": provider_id,
            "pickcode": pickcode,
            "sha1": sha1,
            "size": size,
            "name": name,
            "source_path": cloud_path,
            "work_key": work_key,
            "media_type": rec["media_type"],
            "tmdb_id": str(rec["tmdb_id"]),
            "title": rec["title"],
            "year": rec.get("year"),
            "season": rec.get("season"),
            "episode": rec.get("episode"),
            "decision": decision,
            "decision_label": decision_label,
            "reason": reason,
            "priority": prio,
            "existing": existing,
            "upgrade_compare": upgrade_compare,
            "target": target_info if decision in ("ADD", "UPGRADE") else None,
            "staging_path": staging_path,
            "real_115_writes": 0,
        })

    return {
        "schema": "core-screening:v1",
        "rule_group": config.priority_rule_group,
        "real_115_writes": 0,
        "summary": {
            "total": len(results),
            "add": counts["ADD"],
            "upgrade": counts["UPGRADE"],
            "keep_in_package": counts["KEEP_IN_PACKAGE"],
        },
        "items": results,
    }
