"""PT 自动化清理安全门禁评估器、硬链 inode 校验与两阶段受控清理（默认 Dry-Run）。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
from threading import Lock
from time import monotonic, sleep, time
from typing import Any, Callable
import uuid

from urllib.parse import parse_qs, urlsplit

from . import core_config
from . import pt_pipeline
from .presentation import VIDEO

logger = logging.getLogger(__name__)


def _is_valid_strm_file(
    strm_path: str,
    *,
    expected_pickcode: str = "",
    expected_cloud_path: str = "",
) -> bool:
    """实时读取本地 .strm 文件并校验其非空、含有效播放链接/路径，且与预期 pickcode/云端路径一致。"""
    sp_str = str(strm_path or "").strip()
    if not sp_str:
        return False
    sp = Path(sp_str)
    try:
        if not sp.is_file() or sp.stat().st_size <= 0:
            return False
        content = sp.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return False
    if not content:
        return False
    first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")
    if not first_line or not first_line.startswith(("http://", "https://", "/")):
        return False
    exp_pc = str(expected_pickcode or "").strip().lower()
    if exp_pc:
        try:
            parsed = urlsplit(first_line)
            qs = parse_qs(parsed.query)
            pc_vals = [v.strip().lower() for v in (qs.get("pickcode") or qs.get("pick_code") or []) if v.strip()]
            if pc_vals:
                return any(v == exp_pc for v in pc_vals)
            segs = [seg.strip().lower() for seg in parsed.path.split("/") if seg.strip()]
            return exp_pc in segs
        except Exception:
            return False
    exp_cp = str(expected_cloud_path or "").strip()
    if exp_cp:
        fname = PurePosixPath(exp_cp).name
        if exp_cp in first_line or (fname and fname in first_line):
            return True
        # 既无预期 pickcode、链接内容又不含预期文件名/路径时，无法确认指向正确云端对象
        return False
    return True


def _effective_site_rule(config: pt_pipeline.PtAutomationConfig, site_name: str) -> tuple[float, float]:
    """返回该站点的最低保种总时长（含缓冲小时）与最低分享率要求。"""
    base_hours = float(config.min_seed_hours)
    base_ratio = float(config.min_ratio)
    rules = config.site_seed_rules or {}
    override = rules.get(site_name) if isinstance(rules, dict) else None
    if isinstance(override, dict):
        if "min_seed_hours" in override:
            base_hours = float(override["min_seed_hours"])
        if "min_ratio" in override:
            base_ratio = float(override["min_ratio"])
    return max(0.0, base_hours), max(0.0, base_ratio)


def _current_pipeline_files_with_completeness(
    db, task: dict[str, Any], pipeline_id: str,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """返回 (当前 qB task/revision 对应的流水线视频行, task_files 中选中的视频数, 缺失的 file_key 列表)。"""
    all_rows = [dict(r) for r in db.execute(
        "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? ORDER BY id ASC",
        (pipeline_id,),
    ).fetchall()]
    task_id = task.get("torrent_task_id")
    if task_id is None:
        return all_rows, 0, []
    revision_row = db.execute(
        "SELECT revision FROM task_files WHERE task_id=? ORDER BY revision DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if revision_row is None:
        return all_rows, 0, []
    current_revision = int(revision_row["revision"])
    current_keys = {
        str(r["file_key"])
        for r in db.execute(
            """
            SELECT file_key, name FROM task_files
            WHERE task_id=? AND revision=? AND selected=1
            """,
            (task_id, current_revision),
        ).fetchall()
        if PurePosixPath(str(r["name"] or "")).suffix.lower() in VIDEO
    }
    if not current_keys:
        return all_rows, 0, []
    matched = [
        row for row in all_rows
        if int(row.get("task_id") or -1) == int(task_id)
        and str(row.get("file_key") or "") in current_keys
    ]
    matched_keys = {str(r.get("file_key") or "") for r in matched}
    missing_keys = sorted(current_keys - matched_keys)
    return matched, len(current_keys), missing_keys


def _current_pipeline_files(db, task: dict[str, Any], pipeline_id: str) -> list[dict[str, Any]]:
    """只返回当前 qB task/revision 的视频文件，排除流水线历史残留行。"""
    matched, _sel_cnt, _missing = _current_pipeline_files_with_completeness(db, task, pipeline_id)
    return matched


def _inode_info(path_str: str) -> tuple[bool, int, int, int, int]:
    """返回 (exists, dev, ino, nlink, size)。"""
    p = str(path_str or "").strip()
    if not p:
        return False, 0, 0, 0, 0
    try:
        st = os.stat(p)
        return True, int(st.st_dev), int(st.st_ino), int(st.st_nlink), int(st.st_size)
    except OSError:
        return False, 0, 0, 0, 0


def _discover_hardlink_targets(src_path: str, known_dest: str = "") -> list[str]:
    """按源文件 inode 找出 MP 媒体库中的硬链目标，避免只依赖事件路径。"""
    source = str(src_path or "").strip()
    exists, dev, ino, nlink, _size = _inode_info(source)
    if not exists or nlink <= 1:
        return []
    targets: set[str] = set()
    if known_dest and known_dest != source:
        d_ok, d_dev, d_ino, _dn, _ds = _inode_info(known_dest)
        # 必须校验 dev + ino 硬链一致，绝不把独立副本或无关文件误作硬链删除
        if d_ok and d_dev == dev and d_ino == ino:
            targets.add(known_dest)
    roots: set[Path] = set()
    for candidate in ("/media/link", "/media"):
        path = Path(candidate)
        if path.is_dir():
            roots.add(path)
    try:
        from .core_mp_adapter import _detect_mp_library_dirs
        for entry in _detect_mp_library_dirs():
            path = Path(str(entry.get("library_path") or ""))
            if path.is_dir():
                roots.add(path)
    except Exception:
        pass
    for root in roots:
        try:
            for directory, _dirs, names in os.walk(root, followlinks=False):
                for name in names:
                    candidate = os.path.join(directory, name)
                    if candidate == source or candidate in targets:
                        continue
                    try:
                        st = os.stat(candidate)
                    except OSError:
                        continue
                    if int(st.st_dev) == dev and int(st.st_ino) == ino:
                        targets.add(candidate)
        except OSError:
            continue
    return sorted(targets)


_MEDIA_SUFFIXES = set(VIDEO) | {".mts"}
_SCRAPE_SIDE_SUFFIXES = {
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".tbn", ".bif", ".xml", ".json", ".txt",
    ".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".lrc", ".strm",
    ".gif", ".bmp", ".svg", ".avif", ".ico", ".mediainfo", ".cue", ".sfv", ".md5", ".log",
}
_SCRAPE_SIDE_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
_PROTECTED_CATEGORY_NAMES = frozenset({
    "media", "link", "电影", "电视剧", "动漫", "综艺", "纪录片", "儿童", "短剧", "演唱会",
    "动画电影", "华语电影", "外语电影", "国产剧", "欧美剧", "日韩剧", "港台剧", "其他",
})
_SEASON_DIR_RE = re.compile(r"^(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季)$", re.IGNORECASE)


def _is_scrape_sidecar_file(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in _SCRAPE_SIDE_NAMES:
        return True
    return path.suffix.lower() in _SCRAPE_SIDE_SUFFIXES


def _remove_scraped_folders(
    folder_paths: set[str], *, dry_run: bool, ignored_files: set[str] | None = None,
) -> tuple[list[str], int, int]:
    """删除已清空媒体文件后的刮削目录及其伴随文件（含 Season 子目录清空后顺带清理空的剧集父目录）。

    若目录中仍有媒体文件或非刮削伴随文件（如数据库/脚本），则保留整个目录绝不误删；
    绝不删除顶级/分类目录（如 电影/电视剧/华语电影 等）。
    """
    deleted: list[str] = []
    logical = 0
    freed = 0
    expanded: set[str] = set()
    for raw in folder_paths:
        p = Path(raw)
        expanded.add(str(p))
        # 若为 Season X 目录，同时把其父剧集目录加入候选（仅在父目录同样无任何视频时才清理）
        if _SEASON_DIR_RE.match(p.name) and p.parent and p.parent.name not in _PROTECTED_CATEGORY_NAMES:
            expanded.add(str(p.parent))

    ignored = {str(Path(p)) for p in (ignored_files or set())}
    for raw in sorted(expanded, key=lambda p: (len(Path(p).parts), p), reverse=True):
        folder = Path(raw)
        if not folder.is_dir() or folder.name in {"", ".", ".."} or folder.name in _PROTECTED_CATEGORY_NAMES:
            continue
        try:
            entries = [p for p in folder.rglob("*") if p.is_file() and str(p) not in ignored]
        except OSError:
            continue
        if any(
            p.suffix.lower() in _MEDIA_SUFFIXES or not _is_scrape_sidecar_file(p)
            for p in entries
        ):
            continue
        for path in entries:
            try:
                size = int(path.stat().st_size)
            except OSError:
                size = 0
            logical += size
            freed += size
            deleted.append(str(path))
            ignored.add(str(path))
            if not dry_run:
                try:
                    path.unlink()
                except OSError:
                    continue
        if not dry_run:
            try:
                for directory in sorted((p for p in folder.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
                folder.rmdir()
            except OSError:
                pass
        deleted.append(str(folder))
    return deleted, logical, freed


def _cross_torrent_shared_paths(db, task_id: int | None, paths: list[str]) -> list[str]:
    """检查目标路径及同 inode 硬链是否同时被其他未删除的种子任务引用（同时比对路径字符串与 dev+ino）。"""
    clean_paths = list(dict.fromkeys(str(p).strip() for p in paths if str(p or "").strip()))
    if not clean_paths:
        return []
    cand_set = set(clean_paths)
    cand_inodes: dict[tuple[int, int], str] = {}
    for p in clean_paths:
        ok, dev, ino, _nlink, _sz = _inode_info(p)
        if ok:
            cand_inodes[(dev, ino)] = p

    other_rows = db.execute(
        """
        SELECT DISTINCT tf.full_path FROM task_files tf
        JOIN torrent_tasks tt ON tt.id = tf.task_id
        LEFT JOIN pt_pipeline_tasks pt ON pt.torrent_task_id = tt.id
        WHERE tf.task_id <> COALESCE(?, -1)
          AND COALESCE(pt.state, '') NOT IN ('TORRENT_CLEANED')
          AND tf.full_path IS NOT NULL AND tf.full_path <> ''
        """,
        (task_id,),
    ).fetchall()

    shared: list[str] = []
    seen_shared: set[str] = set()
    for row in other_rows:
        other_p = str(row["full_path"] or "").strip()
        if not other_p:
            continue
        if other_p in cand_set and other_p not in seen_shared:
            seen_shared.add(other_p)
            shared.append(other_p)
            continue
        if cand_inodes:
            o_ok, o_dev, o_ino, _on, _osz = _inode_info(other_p)
            if o_ok and (o_dev, o_ino) in cand_inodes:
                hit_p = cand_inodes[(o_dev, o_ino)]
                if hit_p not in seen_shared:
                    seen_shared.add(hit_p)
                    shared.append(f"{hit_p} (与另一做种路径 {other_p} 共享 inode)")
    return shared


def _match_mp_transfers(db, task: dict[str, Any], file_rows: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    """按 Hash、完整路径或无歧义文件名关联 MP 整理记录。

    qB 和 MP 可能使用不同的容器路径映射。文件名兜底只有在候选唯一或记录带有同一
    info_hash 时才接受，避免同名文件误判为已整理。
    """
    rows = [dict(r) for r in db.execute(
        "SELECT src, dest, info_hash FROM mp_observations WHERE kind='transfer' AND success=1"
    ).fetchall()]
    task_hash = str(task.get("info_hash") or "").lower()
    matched = 0
    for f in file_rows:
        src = str(f.get("local_src_path") or "").strip()
        dest = str(f.get("transfer_dest_path") or "").strip()
        exact = [r for r in rows if (src and r.get("src") == src) or (dest and r.get("dest") == dest)]
        candidates = exact
        if not candidates and task_hash:
            # MP 事件有时只带 download_hash，路径由不同容器映射生成。先用任务 Hash
            # 缩小范围，再用文件名消歧，避免同一任务多文件时误配到另一条整理记录。
            candidates = [r for r in rows if str(r.get("info_hash") or "").lower() == task_hash]
            if src:
                name = PurePosixPath(src).name.lower()
                named = [
                    r for r in candidates
                    if name and (
                        PurePosixPath(str(r.get("src") or "")).name.lower() == name
                        or PurePosixPath(str(r.get("dest") or "")).name.lower() == name
                    )
                ]
                if named:
                    candidates = named
        if not candidates and src:
            name = PurePosixPath(src).name.lower()
            candidates = [
                r for r in rows
                if name and (
                    PurePosixPath(str(r.get("src") or "")).name.lower() == name
                    or PurePosixPath(str(r.get("dest") or "")).name.lower() == name
                )
            ]
        same_hash = [r for r in candidates if task_hash and str(r.get("info_hash") or "").lower() == task_hash]
        if same_hash:
            candidates = same_hash
        if not exact and len(candidates) != 1:
            candidates = []
        if candidates:
            matched += 1
            if not dest and len(candidates) == 1:
                f["transfer_dest_path"] = str(candidates[0].get("dest") or "")
    return bool(file_rows) and matched == len(file_rows), file_rows


def _replacement_evidence(
    db,
    task: dict[str, Any],
    file_rows: list[dict[str, Any]],
    *,
    now: int | None = None,
    require_metadata: bool = False,
) -> dict[str, Any]:
    """Return conservative evidence that the old PT source was replaced in the library.

    对剧集必须按每个文件自身的 (season, episode) 逐集校验，严禁单集洗版记录放行整部剧；
    旧账本记录只作线索，必须满足 7 天内新鲜度、有效非空且 pickcode 匹配的 STRM，开启元数据要求时同步校验新版目录 NFO+海报。
    """
    empty = {"matched": False, "reason": "未发现同作品的新版资源库记录", "work_key": "", "cloud_path": ""}
    if not file_rows:
        return empty
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
    ).fetchone()
    if exists is None:
        return empty

    stamp = int(time() * 1000) if now is None else int(now)
    max_ledger_age_ms = 7 * 86400 * 1000
    work_key = str(task.get("work_key") or "").strip()
    media_type = str(task.get("media_type") or "").strip().lower()
    tmdb_id = str(task.get("tmdb_id") or "").strip()
    title = str(task.get("title") or "").strip()
    year = str(task.get("year") or "").strip()

    def _has_companion_meta(strm_p: str) -> bool:
        sp = Path(strm_p)
        if not sp.parent.is_dir():
            return False
        has_nfo = False
        has_poster = False
        for child in sp.parent.iterdir():
            if not child.is_file():
                continue
            suf = child.suffix.lower()
            low = child.name.lower()
            if suf == ".nfo":
                has_nfo = True
            elif suf in {".jpg", ".jpeg", ".png", ".webp"} and any(k in low for k in ("poster", "fanart", "backdrop", "folder", "cover")):
                has_poster = True
        return has_nfo and has_poster

    def _row_replaces_file(row: dict[str, Any], f_row: dict[str, Any]) -> bool:
        cloud_path = str(row.get("cloud_path") or "").strip()
        strm_status = str(row.get("strm_status") or "").strip().lower()
        strm_path = str(row.get("strm_path") or "").strip()
        ledger_size = int(row.get("size") or 0)
        obj_id = str(row.get("object_id") or row.get("provider_id") or "").strip()
        rep_verified_at = int(row.get("replacement_verified_at") or 0)
        # P0-D：账本扫描 updated_at 不能替代新版对象独立云端核验时间，必须具备 7 天内的 replacement_verified_at
        if not cloud_path or not strm_path or not obj_id or ledger_size <= 0 or strm_status not in {"present", "valid"}:
            return False
        if rep_verified_at <= 0 or (stamp - rep_verified_at) > max_ledger_age_ms:
            return False
        if not _is_valid_strm_file(
            strm_path,
            expected_pickcode=str(row.get("pickcode") or ""),
            expected_cloud_path=cloud_path,
        ):
            return False
        if require_metadata and not _has_companion_meta(strm_path):
            return False
        old_cpath = str(f_row.get("cloud_path") or "").strip()
        if cloud_path == old_cpath:
            old_size = int(f_row.get("size") or 0)
            if ledger_size == old_size:
                return False
        return True

    file_ses = [(f, pt_pipeline._extract_file_se(f)) for f in file_rows]
    is_tv = media_type == "tv" or any(se is not None for _, se in file_ses)

    if is_tv:
        ep_files = [(f, se) for f, se in file_ses if se is not None]
        # 剧集多文件必须每个文件都有明确季集并各自在账本存在对应新版，禁止单集放行整部剧
        if len(ep_files) != len(file_rows):
            return empty
        first_hit: dict[str, Any] | None = None
        for f_row, se in ep_files:
            if tmdb_id:
                ep_rows = [dict(r) for r in db.execute(
                    "SELECT * FROM core_library_ledger WHERE media_type='tv' AND tmdb_id=? AND season=? AND episode=? ORDER BY updated_at DESC",
                    (tmdb_id, se[0], se[1]),
                ).fetchall()]
            elif title:
                ep_rows = [dict(r) for r in db.execute(
                    "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND season=? AND episode=? ORDER BY updated_at DESC",
                    (title, se[0], se[1]),
                ).fetchall()]
            else:
                ep_rows = []
            matched_row = next(
                (r for r in ep_rows if _row_replaces_file(r, f_row) and pt_pipeline._se_matches(str(r.get("cloud_path") or ""), se)),
                None,
            )
            if matched_row is None:
                return empty
            if first_hit is None:
                first_hit = matched_row
        assert first_hit is not None
        return {
            "matched": True,
            "reason": "同作品全部对应季集均已有新版资源库记录，STRM 已存在",
            "work_key": str(first_hit.get("work_key") or work_key),
            "cloud_path": str(first_hit.get("cloud_path") or ""),
            "strm_path": str(first_hit.get("strm_path") or ""),
            "object_id": str(first_hit.get("object_id") or first_hit.get("provider_id") or ""),
        }

    candidates: list[dict[str, Any]] = []
    if work_key:
        candidates = [dict(r) for r in db.execute(
            "SELECT * FROM core_library_ledger WHERE work_key=? ORDER BY updated_at DESC",
            (work_key,),
        ).fetchall()]
    if not candidates and media_type and tmdb_id:
        candidates = [dict(r) for r in db.execute(
            "SELECT * FROM core_library_ledger WHERE media_type=? AND tmdb_id=? ORDER BY updated_at DESC",
            (media_type, tmdb_id),
        ).fetchall()]
    if not candidates and title and year:
        # 仅当 title 与 year 同时存在时允许兜底匹配，防止同名不同年份影片误洗版
        candidates = [dict(r) for r in db.execute(
            "SELECT * FROM core_library_ledger WHERE LOWER(title)=LOWER(?) AND CAST(year AS TEXT)=? ORDER BY updated_at DESC",
            (title, year),
        ).fetchall()]

    if len(file_rows) == 1:
        for row in candidates:
            if _row_replaces_file(row, file_rows[0]):
                return {
                    "matched": True,
                    "reason": "同作品已有新版资源库记录，STRM 已存在",
                    "work_key": str(row.get("work_key") or work_key),
                    "cloud_path": str(row.get("cloud_path") or ""),
                    "strm_path": str(row.get("strm_path") or ""),
                    "object_id": str(row.get("object_id") or row.get("provider_id") or ""),
                }
        return empty

    # 多文件电影（如 CD1/CD2 或多正片）：必须每个旧文件都各自命中不同新版替换记录，禁止单条记录放行全部文件
    used_cloud_paths: set[str] = set()
    first_movie_hit: dict[str, Any] | None = None
    for f_row in file_rows:
        matched_row = next(
            (
                row for row in candidates
                if str(row.get("cloud_path") or "").strip() not in used_cloud_paths
                and _row_replaces_file(row, f_row)
            ),
            None,
        )
        if matched_row is None:
            return empty
        used_cloud_paths.add(str(matched_row.get("cloud_path") or "").strip())
        if first_movie_hit is None:
            first_movie_hit = matched_row
    assert first_movie_hit is not None
    return {
        "matched": True,
        "reason": "同作品全部文件均已有新版资源库记录，STRM 已存在",
        "work_key": str(first_movie_hit.get("work_key") or work_key),
        "cloud_path": str(first_movie_hit.get("cloud_path") or ""),
        "strm_path": str(first_movie_hit.get("strm_path") or ""),
        "object_id": str(first_movie_hit.get("object_id") or first_movie_hit.get("provider_id") or ""),
    }


def evaluate_cleanup_gates(
    store,
    pipeline_id: str,
    config: pt_pipeline.PtAutomationConfig | None = None,
    *,
    phase: str = "local_temp",
    intent: str = "preview",
    now: int | None = None,
) -> dict[str, Any]:
    """严格评估 AGENTS.md §8 的清理安全门禁；任意一项未知或失败即阻断清理。
    intent 显式区分三种调用意图：'preview'（预览）/ 'manual'（人工确认手动清理）/ 'auto'（自动清理）。
    """
    cfg = config or pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"
    intent_norm = intent if intent in ("preview", "manual", "auto") else "preview"

    with store.read() as db:
        t_row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pipeline_id,)).fetchone()
        if t_row is None:
            raise ValueError(f"未找到流水线任务: {pipeline_id}")
        task = dict(t_row)
        tt_row = db.execute(
            "SELECT * FROM torrent_tasks WHERE id=?",
            (task.get("torrent_task_id"),),
        ).fetchone() if task.get("torrent_task_id") else None
        file_rows, selected_video_count, missing_pipeline_keys = _current_pipeline_files_with_completeness(
            db, task, pipeline_id,
        )
        # MP 整理历史有时没有携带 info_hash，且宿主路径映射可能不同，使用受限回退匹配。
        transfer_ok, file_rows = _match_mp_transfers(db, task, file_rows)
        replacement = _replacement_evidence(
            db,
            task,
            file_rows,
            now=stamp,
            require_metadata=bool(getattr(cfg, "require_metadata_for_cleanup", False)),
        )
        candidate_shared_paths: list[str] = []
        for f in file_rows:
            s_p = str(f.get("local_src_path") or "").strip()
            d_p = str(f.get("transfer_dest_path") or "").strip()
            if s_p:
                candidate_shared_paths.append(s_p)
            if d_p:
                candidate_shared_paths.append(d_p)
            if s_p:
                candidate_shared_paths.extend(_discover_hardlink_targets(s_p, d_p))
        shared_paths = _cross_torrent_shared_paths(
            db,
            task.get("torrent_task_id"),
            candidate_shared_paths,
        )

    parsed_details: list[dict[str, Any]] = []
    for f in file_rows:
        try:
            d = json.loads(f.get("verify_detail_json") or "{}")
            parsed_details.append(d if isinstance(d, dict) else {})
        except Exception:
            parsed_details.append({})

    has_files = len(file_rows) > 0
    qb_status = str(tt_row["status"]) if tt_row else "UNKNOWN"
    is_reconciled_residual = (
        qb_status == "MISSING"
        and "此前误标已清理" in str(task.get("last_error") or "")
        and any(
            str(f.get("transfer_dest_path") or "").strip()
            and _inode_info(str(f.get("transfer_dest_path") or "").strip())[0]
            for f in file_rows
        )
    )

    # 1. 下载任务已完成（或对账确认 qB 种子已移除、仅剩 MP 整理目录残留文件待清理）
    g1_ok = qb_status in ("COMPLETE", "SELECTION_COMPLETE") or is_reconciled_residual
    # 2. 属于插件明确管理的范围
    g2_ok = bool(task.get("torrent_task_id") and task.get("downloader") and task.get("info_hash"))
    # 清理只要求上传和 STRM 证据。MP 整理记录、硬链数量、NFO、ffprobe 和 SHA1
    # 仅作为辅助信息，不再阻断用户已经确认上传到 115 的资源。
    ready_count = sum(
        1 for f, d in zip(file_rows, parsed_details)
        if str(f.get("verify_status") or "") == "VERIFIED"
    )
    failed_count = sum(1 for f in file_rows if str(f.get("verify_status") or "") == "FAILED")
    pending_count = max(0, len(file_rows) - ready_count - failed_count)

    def _strm_cloud_evidence(f_row: dict[str, Any], det: dict[str, Any]) -> bool:
        return bool(
            str(f_row.get("verify_status") or "") == "VERIFIED"
            and det.get("cloud_exists")
            and det.get("size_ok")
            and (det.get("strm") or {}).get("exists")
            and (det.get("strm") or {}).get("readable")
            and (det.get("strm") or {}).get("matches_cloud")
        )

    replacement_ok = bool(replacement.get("matched"))

    # 3. 上传成功或已经由 STRM 直接确认云端对象，且种子内全部已选视频均在流水线追踪中（禁止仅核验部分视频放行整种）
    files_complete_ok = len(missing_pipeline_keys) == 0
    g4_ok = has_files and files_complete_ok and all(
        str(f.get("upload_status") or "") == "SUCCESS"
        or _strm_cloud_evidence(f, d)
        or replacement_ok
        for f, d in zip(file_rows, parsed_details)
    )
    g4_detail = (
        f"种子选中 {selected_video_count} 个视频，流水线缺失 {len(missing_pipeline_keys)} 个未核验文件"
        if not files_complete_ok
        else f"共 {len(file_rows)} 个视频文件"
    )
    # 4. 云端文件存在且大小一致。上传记录不能替代云端证据。
    g5_ok = has_files and all(
        bool(d.get("cloud_exists"))
        and bool(d.get("size_ok"))
        and (
            int(f.get("cloud_size") or 0) <= 0
            or int(f.get("cloud_size") or 0) == int(f.get("size") or 0)
        )
        or replacement_ok
        for f, d in zip(file_rows, parsed_details)
    )
    if g5_ok:
        g5_detail = "已确认存在"
    else:
        # 区分「还没核验」与「核验/同步到的云端大小对不上」，后者要给出
        # 本地与云端大小，避免只写「未确认」误导排查（洗版时云端是新版大小）。
        g5_detail = "未核验云端文件"
        for f, d in zip(file_rows, parsed_details):
            local_size = int(f.get("size") or 0)
            cloud_size = int(f.get("cloud_size") or 0)
            if cloud_size > 0 and local_size > 0 and cloud_size != local_size:
                g5_detail = f"云端大小不一致（本地 {local_size} vs 云端 {cloud_size}）"
                break
            if d.get("cloud_exists") and not d.get("size_ok"):
                g5_detail = "云端大小不一致（核验详情 size_ok=false）"
    # 6. 云端强证据校验（R13 + R02/R03/R16 + P0-A/P0-B/S13 + 升级旧记录迁移）：
    # 允许 strict_sha1（云端与本地 SHA1 一致）或 pickcode_size（云端存在 + 精确大小一致 + STRM pickcode 精确匹配且对象身份未变化）；
    # 严禁 local_fast / size_only_unconfirmed / identity_changed_unconfirmed / 本地文件已变更 / 旧版无基准记录 放行自动删除。
    def _local_stat_matches(f_row: dict[str, Any], det: dict[str, Any]) -> bool:
        stored_sz = int(f_row.get("size") or 0)
        rec_local = det.get("local_stat") if isinstance(det.get("local_stat"), dict) else None
        rec_src = det.get("src_stat") if isinstance(det.get("src_stat"), dict) else rec_local
        rec_dest = det.get("dest_stat") if isinstance(det.get("dest_stat"), dict) else rec_local
        src_p = str(f_row.get("local_src_path") or "").strip()
        dest_p = str(f_row.get("transfer_dest_path") or "").strip()
        if src_p:
            try:
                st = Path(src_p).stat()
                if stored_sz > 0 and int(st.st_size) != stored_sz:
                    return False
                if rec_src is not None and (
                    int(st.st_dev) != int(rec_src.get("dev", -1))
                    or int(st.st_ino) != int(rec_src.get("ino", -1))
                    or int(st.st_size) != int(rec_src.get("size", -1))
                    or int(st.st_mtime_ns) != int(rec_src.get("mtime_ns", -1))
                ):
                    return False
            except OSError:
                pass
        if dest_p and dest_p != src_p:
            try:
                st = Path(dest_p).stat()
                if stored_sz > 0 and int(st.st_size) != stored_sz:
                    return False
                if rec_dest is not None and (
                    int(st.st_dev) != int(rec_dest.get("dev", -1))
                    or int(st.st_ino) != int(rec_dest.get("ino", -1))
                    or int(st.st_size) != int(rec_dest.get("size", -1))
                    or int(st.st_mtime_ns) != int(rec_dest.get("mtime_ns", -1))
                ):
                    return False
            except OSError:
                pass
        return True

    def _file_content_ok(f_row: dict[str, Any], det: dict[str, Any]) -> bool:
        c_sha1 = str(f_row.get("cloud_sha1") or "").strip().lower()
        l_sha1 = str(f_row.get("local_sha1") or "").strip().lower()
        mode = str(det.get("sha1_mode") or "")
        if det.get("mode") == "local_fast" or mode in (
            "local_fast_skipped",
            "local_fast_unverified",
            "size_fallback",
            "size_only_unconfirmed",
            "identity_changed_unconfirmed",
            "content_conflict_unconfirmed",
            "local_identity_changed_unconfirmed",
        ):
            return False
        if (
            bool(det.get("identity_changed"))
            or bool(det.get("identity_unconfirmed"))
            or bool(det.get("content_conflict"))
            or bool(det.get("local_identity_unconfirmed"))
        ):
            return False
        if bool(det.get("local_size_conflict")) or not _local_stat_matches(f_row, det):
            return False
        # E (F13/F14) + U02/U03：所有旧版本证据（evidence_version < 2）一律取消自动删除资格，不可用 local_stat 替代证据版本
        if intent_norm == "auto" and int(det.get("evidence_version") or 0) < 2:
            return False
        if mode == "pickcode_size":
            return bool(
                det.get("cloud_exists")
                and det.get("size_ok")
                and bool(str(f_row.get("cloud_pickcode") or "").strip())
                and bool((det.get("strm") or {}).get("matches_cloud"))
                and int(f_row.get("cloud_size") or 0) > 0
                and int(f_row.get("cloud_size") or 0) == int(f_row.get("size") or 0)
                and bool(det.get("evidence_ok", det.get("sha1_ok")))
            )
        return bool(
            c_sha1 and l_sha1 and l_sha1 == c_sha1 and bool(det.get("sha1_ok"))
        )

    g6_ok = has_files and all(
        _file_content_ok(f, d) or replacement_ok
        for f, d in zip(file_rows, parsed_details)
    )
    all_pickcode_size = has_files and all(
        str(d.get("sha1_mode") or "") == "pickcode_size" for d in parsed_details
    )
    identity_changed_any = has_files and any(
        bool(d.get("identity_changed")) or str(d.get("sha1_mode") or "") == "identity_changed_unconfirmed"
        for d in parsed_details
    )
    size_only_pending = has_files and any(
        str(d.get("sha1_mode") or "") in ("size_fallback", "size_only_unconfirmed")
        for d in parsed_details
    )
    if replacement_ok:
        evidence_type = "replacement"
        evidence_label = "新版洗版确认"
    elif g6_ok and all_pickcode_size:
        evidence_type = "pickcode_size"
        evidence_label = "pickcode+大小"
    elif g6_ok:
        evidence_type = "strict_sha1"
        evidence_label = "SHA1一致"
    elif has_files and any(d.get("mode") == "local_fast" for d in parsed_details):
        evidence_type = "local_fast"
        evidence_label = "仅本地快检"
    else:
        evidence_type = "unconfirmed"
        evidence_label = "未确认"

    g6_label = "云端 pickcode 与大小一致" if all_pickcode_size else "云端与本地 SHA1 一致"
    g6_detail = (
        "云端存在 + pickcode 与大小精确一致"
        if (g6_ok and all_pickcode_size)
        else (
            "云端与本地 SHA1 一致"
            if g6_ok
            else (
                "云端对象身份已变化且无新 SHA1，已作废旧证据待复核"
                if identity_changed_any
                else ("云端未返回 SHA1 且缺 pickcode 绑定，仅大小一致（待确认）" if size_only_pending else "缺少一致的云端强验证据")
            )
        )
    )
    # 7. STRM 对应正确云端文件（R10：始终传入 expected_cloud_path 与 expected_pickcode，缺 pickcode 时绝不放行改指无关对象的链接）
    def _strm_live_ok(f_row: dict[str, Any]) -> bool:
        sp = str(f_row.get("strm_path") or "").strip()
        if not sp:
            return False
        pc = str(f_row.get("cloud_pickcode") or "").strip()
        return _is_valid_strm_file(
            sp,
            expected_pickcode=pc,
            expected_cloud_path=str(f_row.get("cloud_path") or ""),
        )

    g7_ok = has_files and all(
        (int(f.get("strm_ok") or 0) == 1 and _strm_live_ok(f)) or replacement_ok
        for f in file_rows
    )
    # 8. STRM 可读取媒体数据
    g8_ok = has_files and all(
        (bool((d.get("strm") or {}).get("readable")) and _strm_live_ok(f)) or replacement_ok
        for f, d in zip(file_rows, parsed_details)
    )
    # 9. 视频媒体探测或解码抽检通过（必须实际执行过 checked=True 且 ok=True；R05/R17：开启探测要求时洗版记录不得绕过探测）
    g9_ok = has_files and all(
        (
            int(f.get("ffprobe_ok") or 0) == 1
            and bool((d.get("ffprobe") or {}).get("checked"))
            and bool((d.get("ffprobe") or {}).get("ok"))
        )
        for f, d in zip(file_rows, parsed_details)
    )
    # 10. 必要 NFO、海报及字幕已保存
    g10_ok = has_files and all(int(f.get("meta_ok") or 0) == 1 or replacement_ok for f in file_rows)

    # 11. 满足 PT 站点保种及分享率要求（T22：严格按秒比较，避免不足 168h 因四舍五入进位被提前放行）
    site_name = str(task.get("site_name") or "")
    timing_policy = cfg.effective_timing_policy(site_name)
    req_hours, req_ratio = _effective_site_rule(cfg, site_name)
    seed_sec = max(0, int(task.get("seeding_time_sec") or 0))
    req_sec = max(0, int(round(req_hours * 3600.0)))
    raw_seed_hours = round(seed_sec / 3600.0, 2)
    seed_hours = (
        int(seed_sec // 36) / 100.0
        if (seed_sec < req_sec and raw_seed_hours >= req_hours)
        else raw_seed_hours
    )
    cur_ratio = float(task.get("ratio") or 0.0)
    if phase_norm == "local_temp":
        g11_ok = True
        g11_msg = "仅清理非做种临时副本，不影响做种"
    elif timing_policy == "after_verified":
        g11_ok = True
        g11_msg = "核验完成即删（无需等待保种时长和分享率）"
    elif timing_policy == "manual_only":
        if intent_norm == "manual":
            g11_ok = True
            g11_msg = "手动确认清理（策略为仅手动删，已完成完整性与共享文件检查）"
        else:
            g11_ok = False
            g11_msg = "策略：该站点设为「仅手动删」，已跳过自动清理"
    else:
        g11_ok = (seed_sec >= req_sec) and (cur_ratio >= req_ratio)
        short_sec = max(0, req_sec - seed_sec)
        extra_short = f"（尚差 {short_sec} 秒）" if short_sec > 0 else ""
        g11_msg = (
            f"保种 {seed_hours:.2f}h / 要求 {req_hours:.1f}h{extra_short}，分享率 {cur_ratio:.2f} / 要求 {req_ratio:.2f}"
        )

    # 12. 不影响其他种子共享的文件（跨种子共享保护）
    g12_ok = len(shared_paths) == 0
    g12_detail = "无跨种子共享冲突" if g12_ok else f"与其他种子共享文件：{shared_paths[0]}"

    # 13. 核验新鲜度（7天上限）与延迟清理时间（verified_at=0 不豁免冷静期与复核）
    max_verify_age_sec = 86400 * 7
    delay_min = max(0, int(getattr(cfg, "delay_cleanup_minutes", 0) or 0))
    verified_at = int(task.get("verified_at") or 0)
    if replacement_ok:
        verify_fresh_ok = True
        verify_fresh_detail = "已由新版资源库洗版证据确认"
    elif verified_at <= 0:
        verify_fresh_ok = False
        verify_fresh_detail = "缺少有效核验时间 (verified_at=0)，请重新核验"
    else:
        age_sec = max(0.0, (stamp - verified_at) / 1000.0)
        verify_fresh_ok = age_sec <= max_verify_age_sec
        verify_fresh_detail = (
            f"核验于 {age_sec / 3600.0:.1f} 小时前（7天内有效）"
            if verify_fresh_ok
            else f"核验已过期（{age_sec / 86400.0:.1f} 天 > 7 天），需重新核验"
        )

    delay_remaining_seconds = 0
    delay_ready_at = 0
    if delay_min <= 0 or timing_policy == "after_verified" or replacement_ok:
        g13_ok = True
        g13_detail = "已满足延迟要求"
    elif verified_at <= 0:
        g13_ok = False
        g13_detail = f"缺少核验时间，未满足延迟清理 {delay_min} 分钟要求"
    else:
        elapsed_sec = max(0.0, (stamp - verified_at) / 1000.0)
        elapsed_min = elapsed_sec / 60.0
        req_sec = delay_min * 60.0
        g13_ok = elapsed_sec >= req_sec
        if not g13_ok:
            delay_remaining_seconds = max(1, int(req_sec - elapsed_sec + 0.999))
            delay_ready_at = int(verified_at + delay_min * 60 * 1000)
        g13_detail = (
            f"核验后已过 {elapsed_min:.1f} 分钟 / 要求 {delay_min} 分钟"
        )

    gates = [
        {"key": "download_complete", "label": "下载任务已完成", "passed": g1_ok, "detail": f"qB状态: {qb_status}"},
        {"key": "plugin_managed_scope", "label": "属于插件管理范围", "passed": g2_ok, "detail": task.get("downloader") or "缺失"},
        {"key": "all_media_uploaded", "label": "全部保留媒体已上传", "passed": g4_ok, "detail": g4_detail},
        {"key": "cloud_exists_and_size_match", "label": "115云端文件已存在", "passed": g5_ok, "detail": g5_detail},
        {"key": "sha1_match", "label": g6_label, "passed": g6_ok, "detail": g6_detail},
        {"key": "strm_matches_cloud", "label": "STRM指向正确云端对象", "passed": g7_ok, "detail": "已匹配" if g7_ok else "STRM未核验通过"},
        {"key": "strm_readable", "label": "STRM可读取媒体链接", "passed": g8_ok, "detail": "可读" if g8_ok else "STRM不可读"},
        {"key": "verify_freshness", "label": "核验证据未过期(7天内)", "passed": verify_fresh_ok, "detail": verify_fresh_detail},
        {"key": "pt_seeding_rule_met", "label": "满足PT站点保种与分享率", "passed": g11_ok, "detail": g11_msg},
        {"key": "no_cross_torrent_shared_files", "label": "无其他做种任务共享文件", "passed": g12_ok, "detail": g12_detail},
    ]
    if delay_min > 0 and timing_policy != "after_verified" and not replacement_ok:
        gates.append({
            "key": "cleanup_delay_elapsed",
            "label": "达到延迟清理缓冲时间",
            "passed": g13_ok,
            "detail": g13_detail,
        })
    if bool(getattr(cfg, "require_ffprobe_for_cleanup", False)):
        gates.append({
            "key": "ffprobe_passed",
            "label": "视频媒体探测通过",
            "passed": g9_ok,
            "detail": "已通过" if g9_ok else "尚未通过媒体探测",
        })
    if bool(getattr(cfg, "require_metadata_for_cleanup", False)):
        gates.append({
            "key": "metadata_saved",
            "label": "必要NFO与海报元数据已保存",
            "passed": g10_ok,
            "detail": "已保存" if g10_ok else "缺少NFO或海报元数据",
        })

    blocked = [g for g in gates if not g["passed"]]
    blocked_keys = {g["key"] for g in blocked}
    if not blocked:
        summary_reason = "已通过全部安全检查，可放心清理"
        quick_action = "clean"
    elif "download_complete" in blocked_keys:
        summary_reason = "下载尚未完成或任务状态异常，暂不能清理"
        quick_action = "none"
    elif has_files and 0 < ready_count < len(file_rows):
        unit = "集" if str(task.get("media_type") or "").lower() == "tv" else "个视频"
        summary_reason = f"已就绪 {ready_count}/{len(file_rows)} {unit}，未全部就绪严禁清理"
        quick_action = "verify"
    elif "all_media_uploaded" in blocked_keys:
        summary_reason = "上传结果尚未确认，暂不能清理"
        quick_action = "none"
    elif blocked_keys & {"cloud_exists_and_size_match", "sha1_match", "strm_matches_cloud", "strm_readable", "ffprobe_passed"}:
        unit = "集" if str(task.get("media_type") or "").lower() == "tv" else "个视频"
        if "cloud_exists_and_size_match" in blocked_keys:
            summary_reason = (
                f"{g5_detail}，暂不能清理"
                if g5_detail.startswith("云端大小不一致")
                else "云端存在性尚未确认，暂不能清理"
            )
        elif "sha1_match" in blocked_keys:
            summary_reason = f"{g6_label}尚未确认，暂不能清理"
        else:
            summary_reason = f"尚未核验就绪（{ready_count}/{len(file_rows)} {unit}），点击去核验即可继续"
        quick_action = "verify"
    elif "pt_seeding_rule_met" in blocked_keys:
        if timing_policy == "manual_only":
            summary_reason = "该站点策略为「仅手动删」，已跳过自动清理"
        elif seed_hours < req_hours:
            rem_h = max(0.1, round(req_hours - seed_hours, 1))
            summary_reason = f"保种还差 {rem_h:.1f} 小时（当前 {seed_hours:.1f}h / 要求 {req_hours:.1f}h）"
        else:
            rem_r = max(0.01, round(req_ratio - cur_ratio, 2))
            summary_reason = f"分享率还差 {rem_r:.2f}（当前 {cur_ratio:.2f} / 要求 {req_ratio:.2f}）"
        quick_action = "wait_seed"
    elif "no_cross_torrent_shared_files" in blocked_keys:
        summary_reason = "文件与其他做种任务共享，为防误删已保护"
        quick_action = "none"
    elif "metadata_saved" in blocked_keys:
        summary_reason = "本地缺少 NFO 或海报元数据，暂不清理"
        quick_action = "none"
    else:
        summary_reason = f"{blocked[0]['label']}（{blocked[0]['detail']}）"
        quick_action = "none"

    est_freed = 0
    for f in file_rows:
        s_ok, _d, _i, _n, s_sz = _inode_info(str(f.get("local_src_path") or ""))
        if s_ok:
            est_freed += s_sz
        else:
            est_freed += int(f.get("size") or 0)
    if est_freed == 0:
        est_freed = int(task.get("total_bytes") or 0)

    file_statuses = []
    for f, d in zip(file_rows, parsed_details):
        reasons = []
        if not replacement_ok and str(f.get("upload_status") or "") != "SUCCESS" and not _strm_cloud_evidence(f, d):
            reasons.append("上传结果尚未确认")
        if not replacement_ok and not bool(d.get("cloud_exists")):
            reasons.append("云端存在性尚未确认")
        if not replacement_ok and not bool(d.get("size_ok")):
            reasons.append("云端大小尚未确认")
        if not replacement_ok and not bool((d.get("strm") or {}).get("matches_cloud")):
            reasons.append("STRM尚未匹配云端对象")
        if not replacement_ok and not bool((d.get("strm") or {}).get("readable")):
            reasons.append("STRM不可读")
        if str(f.get("verify_status") or "") == "FAILED":
            reasons.append("核验失败")
        file_statuses.append({
            "file_id": f.get("id"),
            "file_key": f.get("file_key"),
            "status": f.get("verify_status") or "UNKNOWN",
            "upload_status": f.get("upload_status") or "UNKNOWN",
            "reasons": list(dict.fromkeys(reasons)),
        })

    return {
        "pipeline_id": pipeline_id,
        "title": task.get("title") or task.get("info_hash"),
        "site_name": task.get("site_name") or "",
        "state": task.get("state") or "",
        "last_error": task.get("last_error") or "",
        "phase": phase_norm,
        "intent": intent_norm,
        "evidence_type": evidence_type,
        "evidence_label": evidence_label,
        "eligible": len(blocked) == 0,
        "passed_count": len(gates) - len(blocked),
        "total_gates": len(gates),
        "summary_reason": summary_reason,
        "quick_action": quick_action,
        "seeding_hours": seed_hours,
        "seeding_time_sec": seed_sec,
        "required_seed_hours": req_hours,
        "required_seed_sec": req_sec,
        "ffprobe_required": bool(cfg.require_ffprobe_for_cleanup),
        "ffprobe_checked": bool(g9_ok),
        "timing_policy": timing_policy,
        "delay_remaining_seconds": delay_remaining_seconds,
        "delay_ready_at": delay_ready_at,
        "waiting_delay_only": bool(blocked_keys == {"cleanup_delay_elapsed"}),
        "estimated_freed_bytes": est_freed,
        "verified_count": ready_count,
        "pending_count": pending_count,
        "failed_count": failed_count,
        "file_statuses": file_statuses,
        "replacement_evidence": replacement,
        "blocked_reasons": [f"{g['label']}({g['detail']})" for g in blocked],
        "gates": gates,
        "files": file_rows,
        "task": task,
    }


def _collect_local_library_roots(store) -> list[Path]:
    """收集容器内可读的 MP 本地整理媒体库目录（排除本地 STRM 根目录）。"""
    strm_root = ""
    try:
        strm_root = str(core_config.load_core_config(store).local_strm_root or "").strip().rstrip("/")
    except Exception:
        strm_root = ""
    candidates: list[str] = ["/media/link", "/media"]
    try:
        from .core_mp_adapter import _detect_mp_library_dirs
        for entry in _detect_mp_library_dirs():
            lp = str(entry.get("library_path") or "").strip()
            if lp:
                candidates.append(lp)
    except Exception:
        pass
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        norm = raw.rstrip("/")
        if not norm or norm in seen:
            continue
        if strm_root and (norm == strm_root or norm.startswith(strm_root + "/")):
            continue
        p = Path(norm)
        if p.is_dir():
            seen.add(norm)
            roots.append(p)
    return roots


_CLEAN_TITLE_SPLIT_RE = re.compile(r"[\.\s_\-\(\)\[\]【】]+")
_YEAR_TOKEN_RE = re.compile(r"^(?:19|20)\d{2}$")


def _extract_clean_title_tokens(raw_title: str) -> list[str]:
    """从原始 PT 种子名（如 '哪吒之魔童闹海.Ne.Zha.2.2025.2160p...'）提取干净片名关键词用于整理目录匹配。"""
    raw = str(raw_title or "").strip()
    if not raw:
        return []
    tokens: list[str] = []
    # 先剥离前导方括号，取第一段连续中文或英文片名
    stripped = re.sub(r"^[\[\【]([^\]\】]+)[\]\】]", r"\1 ", raw).strip()
    parts = [p.strip() for p in _CLEAN_TITLE_SPLIT_RE.split(stripped) if p.strip()]
    if parts:
        first = parts[0]
        if len(first) >= 2 and not _YEAR_TOKEN_RE.match(first):
            tokens.append(first.lower())
            # 去掉中文间隔号「·」（如「哈利·波特与魔法石」->「哈利波特与魔法石」）
            no_dot = first.replace("·", "").replace("・", "")
            if no_dot and no_dot.lower() not in tokens:
                tokens.append(no_dot.lower())
    # 提取首个连续中文片名片段（>=2字）
    zh_match = re.search(r"[\u4e00-\u9fff·・]{2,24}", raw)
    if zh_match:
        zh = zh_match.group(0).strip("·・")
        if len(zh) >= 2:
            for cand in (zh.lower(), zh.replace("·", "").replace("・", "").lower()):
                if cand and cand not in tokens:
                    tokens.append(cand)
    return tokens


def _find_mp_organized_files(
    db,
    store,
    task: dict[str, Any],
    file_rows: list[dict[str, Any]],
    *,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
    library_roots: list[Path] | None = None,
) -> list[str]:
    """定位 MP 整理目录中仍占用磁盘空间的硬链/副本路径（三层保守定位）：
    1. pt_pipeline_files.transfer_dest_path 与 mp_observations(kind='transfer') 精确记录；
    2. O(1) 镜像定位：由 strm_path（去除 local_strm_root）或 cloud_path（去除 u115_library_roots）
       直接映射到 /media/link 等本地整理目录，按同茎或精确字节大小命中；
    3. 保守兜底：在本地整理目录按「清洗后的片名关键词 + 精确文件字节大小」匹配重命名视频文件。
    """
    hits: list[str] = []
    # Layer 1: 尝试用 _match_mp_transfers 从 mp_observations 补齐 transfer_dest_path
    enriched = [dict(f) for f in file_rows]
    try:
        _match_mp_transfers(db, task, enriched)
    except Exception:
        pass

    candidate_dests: list[str] = []
    for f in enriched:
        d = str(f.get("transfer_dest_path") or "").strip()
        if d and d not in candidate_dests:
            candidate_dests.append(d)

    task_hash = str(task.get("info_hash") or "").strip()
    if task_hash:
        try:
            for r in db.execute(
                "SELECT dest FROM mp_observations WHERE kind='transfer' AND success=1 AND LOWER(info_hash)=LOWER(?)",
                (task_hash,),
            ).fetchall():
                d = str(r["dest"] or "").strip()
                if d and d not in candidate_dests:
                    candidate_dests.append(d)
        except Exception:
            pass

    for raw_d in candidate_dests:
        for cand in _expand_mapped_paths(raw_d, path_maps):
            if _inode_info(cand)[0] and PurePosixPath(cand).suffix.lower() in VIDEO:
                if cand not in hits:
                    hits.append(cand)
    if hits:
        return hits

    roots = library_roots if library_roots is not None else _collect_local_library_roots(store)
    if not roots:
        return hits

    # Layer 2: O(1) 镜像定位（直接由 strm_path / cloud_path 推导 MP 整理目录相对路径）
    strm_root = ""
    cloud_roots: list[str] = []
    try:
        cc = core_config.load_core_config(store)
        strm_root = str(cc.local_strm_root or "").strip().rstrip("/")
        cloud_roots = [str(r or "").strip().rstrip("/") for r in (cc.u115_library_roots or ()) if str(r or "").strip()]
    except Exception:
        pass

    for f in file_rows:
        f_size = int(f.get("size") or 0)
        rel_candidates: list[PurePosixPath] = []
        sp = str(f.get("strm_path") or "").strip()
        if sp and strm_root and sp.startswith(strm_root + "/"):
            rel_candidates.append(PurePosixPath(sp[len(strm_root) + 1:]))
        cp = str(f.get("cloud_path") or "").strip()
        for cr in cloud_roots:
            if cp and cp.startswith(cr + "/"):
                rel_candidates.append(PurePosixPath(cp[len(cr) + 1:]))
        orig_ext = PurePosixPath(str(f.get("local_src_path") or f.get("file_key") or "")).suffix.lower()
        for rel in rel_candidates:
            rel_parent = rel.parent
            rel_stem = rel.stem
            for lib_root in roots:
                target_dir = lib_root / str(rel_parent) if str(rel_parent) not in ("", ".") else lib_root
                if not target_dir.is_dir():
                    continue
                # 先试精确后缀拼接
                if orig_ext in VIDEO:
                    exact = target_dir / f"{rel_stem}{orig_ext}"
                    if _inode_info(str(exact))[0] and str(exact) not in hits:
                        hits.append(str(exact))
                        continue
                # 再查该作品整理目录下同茎或精确同大小的视频文件
                try:
                    for child in target_dir.iterdir():
                        if not child.is_file() or child.suffix.lower() not in VIDEO:
                            continue
                        c_str = str(child)
                        if child.stem == rel_stem:
                            if c_str not in hits:
                                hits.append(c_str)
                        elif f_size > 0:
                            ok, _d, _i, _n, sz = _inode_info(c_str)
                            if ok and sz == f_size and c_str not in hits:
                                hits.append(c_str)
                except OSError:
                    continue
    if hits:
        return hits

    # Layer 3: 保守兜底：按「清洗后的片名关键词 + 精确文件字节大小」扫描 MP 本地整理目录
    title_tokens = _extract_clean_title_tokens(str(task.get("title") or ""))
    year = str(task.get("year") or "").strip()
    expected_sizes = {int(f.get("size") or 0) for f in file_rows if int(f.get("size") or 0) > 0}
    if not expected_sizes or (not title_tokens and not year):
        return hits
    visited = 0
    for root in roots:
        root_depth = len(root.parts)
        try:
            for directory, dirs, names in os.walk(root, followlinks=False):
                cur_depth = len(Path(directory).parts) - root_depth
                if cur_depth >= 6:
                    dirs[:] = []
                dir_norm = Path(directory).name.lower().replace("·", "").replace("・", "")
                for fname in names:
                    visited += 1
                    if visited > 15000:
                        return hits
                    if PurePosixPath(fname).suffix.lower() not in VIDEO:
                        continue
                    fname_norm = fname.lower().replace("·", "").replace("・", "")
                    token_hit = any(tok in fname_norm or tok in dir_norm for tok in title_tokens) if title_tokens else True
                    if not token_hit:
                        continue
                    if year and year not in fname_norm and year not in dir_norm:
                        continue
                    full_p = os.path.join(directory, fname)
                    ok, _d, _i, _n, sz = _inode_info(full_p)
                    if ok and sz in expected_sizes and full_p not in hits:
                        hits.append(full_p)
        except OSError:
            continue
    return hits


def preview_cleanup(
    store,
    *,
    phase: str = "full",
    now: int | None = None,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
    qb_inspector: Callable[[str, list[str]], tuple[dict[str, dict[str, Any]] | None, str]] | None = None,
    download_roots: list[str] | tuple[str, ...] | None = None,
    library_roots: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """扫描可进入清理评估的任务并输出清理预检结果。

    含 FAILED：严格核验可能把已被洗版替换的旧对象判 FAILED，若列表不查
    FAILED，该项会从清理页两区同时消失。纳入后 eligible 仍完全由门禁
    决定（洗版证据放行时可 eligible，否则留在暂不能清理区并带失败原因）。
    注意 execute_cleanup 无 pipeline_ids 的自动批量路径仍不含 FAILED，
    自动删除不碰失败任务；FAILED 项只能人工勾选后显式执行。
    """
    cfg = pt_pipeline.load_pt_config(store)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"
    # 自动对账：若存在历史误标 TORRENT_CLEANED 但本地文件、整理目录硬链或 qB 种子仍在的任务，恢复为可清理候选并输出诊断（绝不自动删除）
    reconcile_info: dict[str, Any] = {
        "reconciled_count": 0,
        "items": [],
        "diagnostics": {
            "checked_tasks": 0,
            "empty_path_count": 0,
            "container_invisible_count": 0,
            "exists_on_disk_count": 0,
            "qb_exists_count": 0,
            "qb_path_exists_count": 0,
            "mp_library_hit_count": 0,
            "download_dir_hit_count": 0,
            "reconciled_count": 0,
            "sample_invisible_paths": [],
            "configured_path_maps": [f"{p[0]} => {p[1]}" for p in (path_maps or ())],
            "detected_local_dirs": [],
            "qb_errors": [],
            "write_error": "",
        },
    }
    try:
        reconcile_info = reconcile_false_cleaned_tasks(
            store,
            now=now,
            path_maps=path_maps,
            qb_inspector=qb_inspector,
            download_roots=download_roots,
            library_roots=library_roots,
        )
    except Exception as exc:
        err_msg = f"自动对账异常: {type(exc).__name__}: {exc}"
        logger.warning("PT115 preview_cleanup %s", err_msg)
        reconcile_info["diagnostics"]["write_error"] = err_msg
    reconciled_pids = {x["pipeline_id"] for x in reconcile_info.get("items") or []}
    with store.read() as db:
        rows = db.execute(
            """
            SELECT pipeline_id FROM pt_pipeline_tasks
            WHERE state IN ('VERIFIED', 'LOCAL_CLEANED', 'SEEDING', 'UPLOADED', 'FAILED')
            ORDER BY updated_at ASC
            """
        ).fetchall()
        completed_rows = db.execute(
            """
            SELECT pt.pipeline_id, pt.title, pt.site_name, pt.state, pt.total_bytes, pt.updated_at, pt.last_error,
                   tt.status AS qb_status,
                   (SELECT COUNT(*) FROM pt_pipeline_files pf WHERE pf.pipeline_id = pt.pipeline_id) AS total_files,
                   (SELECT COUNT(*) FROM pt_pipeline_files pf WHERE pf.pipeline_id = pt.pipeline_id AND pf.verify_status='VERIFIED') AS ready_files
            FROM pt_pipeline_tasks pt
            LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
            WHERE pt.state IN ('TORRENT_CLEANED', 'DISMISSED', 'ARCHIVED')
            ORDER BY pt.updated_at DESC
            LIMIT 200
            """
        ).fetchall()
        dismissed_ids = pt_pipeline._load_dismissed_ids(db)
        # 从真实清理历史读取每项的实际清理时间与实际腾出字节数，避免使用被同步触碰过的 updated_at 或伪造 total_bytes
        real_cleaned_at: dict[str, int] = {}
        real_freed_bytes: dict[str, int] = {}
        for run_row in db.execute(
            "SELECT detail_json, created_at FROM pt_cleanup_runs WHERE mode='live' ORDER BY created_at DESC LIMIT 100"
        ).fetchall():
            try:
                details = json.loads(run_row["detail_json"] or "[]")
            except Exception:
                details = []
            for d in details if isinstance(details, list) else []:
                if isinstance(d, dict) and d.get("action") == "cleaned":
                    dpid = str(d.get("pipeline_id") or "")
                    if dpid and dpid not in real_cleaned_at:
                        real_cleaned_at[dpid] = int(run_row["created_at"] or 0)
                        real_freed_bytes[dpid] = int(d.get("freed_bytes") or 0)
    items = []
    for r in rows:
        pid_s = str(r["pipeline_id"])
        # R08：清理页预览按 manual 意图评估人工勾选资格，同时附带 auto_eligible 反映自动清理资格
        manual_ev = evaluate_cleanup_gates(store, pid_s, cfg, phase=phase_norm, intent="manual", now=now)
        auto_ev = evaluate_cleanup_gates(store, pid_s, cfg, phase=phase_norm, intent="auto", now=now)
        manual_ev["auto_eligible"] = bool(auto_ev["eligible"])
        manual_ev["auto_summary_reason"] = str(auto_ev.get("summary_reason") or "")
        items.append(manual_ev)
    for item in items:
        last_err = str((item.get("task") or {}).get("last_error") or "")
        item["reconciled_false_clean"] = bool(
            item["pipeline_id"] in reconciled_pids or "此前误标已清理" in last_err
        )
        if item["reconciled_false_clean"] and not item.get("false_clean_note"):
            item["false_clean_note"] = last_err or "此前误标已清理，文件仍在"
    eligible = [x for x in items if x["eligible"]]
    completed_items = []
    for r in completed_rows:
        cpid = str(r["pipeline_id"])
        cst = str(r["state"] or "")
        qb_st = str(r["qb_status"] or "").upper()
        total_f = int(r["total_files"] or 0)
        ready_f = int(r["ready_files"] or 0)
        # 状态机自洽：若任务在 qB 已消失且无任何已核验入库文件、且既非人工忽略/归档也无插件真实清理记录，
        # 它在任务进度页属于「有异常」，严禁同时出现在「已清理/已完成」制造双状态矛盾。
        if (
            cst == "TORRENT_CLEANED"
            and cpid not in dismissed_ids
            and cpid not in real_cleaned_at
            and total_f > 0
            and ready_f == 0
            and qb_st in {"MISSING", "UNKNOWN", "ERROR"}
        ):
            continue
        cleaned_ts = real_cleaned_at.get(cpid) or int(r["updated_at"] or 0)
        completed_items.append({
            "pipeline_id": cpid,
            "title": str(r["title"] or cpid),
            "site_name": str(r["site_name"] or ""),
            "state": cst,
            "freed_bytes": real_freed_bytes.get(cpid, 0),
            "size_bytes": int(r["total_bytes"] or 0),
            "cleaned_at": cleaned_ts,
            "cleaned_source": "plugin_cleanup" if cpid in real_cleaned_at else ("archived" if cst in {"DISMISSED", "ARCHIVED"} or cpid in dismissed_ids else "qb_removed"),
            "note": str(r["last_error"] or ""),
        })
    return {
        "phase": phase_norm,
        "cleanup_enabled": cfg.cleanup_enabled,
        "cleanup_dry_run": cfg.cleanup_dry_run,
        "cleanup_timing_policy": cfg.cleanup_timing_policy,
        "auto_cleanup_enabled": cfg.auto_cleanup_enabled,
        "config": cfg.to_dict(),
        "total_candidates": len(items),
        "eligible_count": len(eligible),
        "blocked_count": len(items) - len(eligible),
        "completed_count": len(completed_items),
        "reconciled_count": int(reconcile_info.get("reconciled_count") or 0),
        "reconciled_items": reconcile_info.get("items") or [],
        "reconcile_diagnostics": reconcile_info.get("diagnostics") or {},
        "items": [
            {k: v for k, v in item.items() if k not in ("files", "task")}
            for item in items
        ],
        "completed_items": completed_items,
        "real_115_writes": 0,
    }


def _default_qb_deleter(downloader: str, info_hash: str, delete_files: bool = True) -> bool:
    from app.sdk.services import DownloaderHelper  # type: ignore
    import qbittorrentapi  # type: ignore

    cfg = DownloaderHelper().get_config(downloader)
    if not cfg or not getattr(cfg, "config", None):
        raise RuntimeError(f"未找到可用下载器配置: {downloader}")
    settings = cfg.config or {}
    host = str(settings.get("host") or "").strip()
    if not host:
        raise RuntimeError(f"下载器 {downloader} 缺少连接地址")
    try:
        client = qbittorrentapi.Client(
            host=host,
            port=settings.get("port"),
            username=settings.get("username") or "",
            password=settings.get("password") or "",
            REQUESTS_ARGS={"timeout": (3, 10), "allow_redirects": False},
        )
        # 删除前先确认该种子在 qB 中真实存在，避免种子已不存在时 qB 静默返回 200 造成假清理
        existing = client.torrents_info(torrent_hashes=info_hash)
        if not existing:
            return False
        client.torrents_delete(delete_files=delete_files, torrent_hashes=info_hash)
    except Exception as exc:
        raise RuntimeError(f"qBittorrent 删种连接失败 ({downloader}): {type(exc).__name__}") from exc
    return True


def _default_qb_torrent_exists(downloader: str, info_hash: str) -> bool | None:
    """查询 qB 中该 info_hash 是否仍然存在；连接异常时返回 None（未知）。"""
    try:
        from app.sdk.services import DownloaderHelper  # type: ignore
        import qbittorrentapi  # type: ignore

        cfg = DownloaderHelper().get_config(downloader)
        if not cfg or not getattr(cfg, "config", None):
            return None
        settings = cfg.config or {}
        host = str(settings.get("host") or "").strip()
        if not host:
            return None
        client = qbittorrentapi.Client(
            host=host,
            port=settings.get("port"),
            username=settings.get("username") or "",
            password=settings.get("password") or "",
            REQUESTS_ARGS={"timeout": (3, 10), "allow_redirects": False},
        )
        items = client.torrents_info(torrent_hashes=info_hash)
        return bool(items)
    except Exception:
        return None


def _expand_mapped_paths(
    raw_path: str,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
) -> list[str]:
    """生成原路径及其宿主机↔容器双向映射候选路径。"""
    p = str(raw_path or "").strip()
    if not p:
        return []
    candidates: list[str] = [p]
    try:
        posix = PurePosixPath(p)
    except Exception:
        return candidates
    for pair in path_maps or ():
        try:
            src_prefix = PurePosixPath(str(pair[0]))
            dst_prefix = PurePosixPath(str(pair[1]))
        except Exception:
            continue
        if posix.is_relative_to(src_prefix):
            mapped = str(dst_prefix / posix.relative_to(src_prefix))
            if mapped not in candidates:
                candidates.append(mapped)
        if posix.is_relative_to(dst_prefix):
            mapped_rev = str(src_prefix / posix.relative_to(dst_prefix))
            if mapped_rev not in candidates:
                candidates.append(mapped_rev)
    return candidates


def _default_qb_torrents_map(
    downloader: str,
    info_hashes: list[str],
) -> tuple[dict[str, dict[str, Any]] | None, str]:
    """批量查询 qBittorrent 中指定 hashes 的实时状态与路径；异常时不静默，返回错误信息。"""
    clean_hashes = [str(h or "").strip().lower() for h in info_hashes if str(h or "").strip()]
    if not clean_hashes:
        return {}, ""
    try:
        from app.sdk.services import DownloaderHelper  # type: ignore
        import qbittorrentapi  # type: ignore

        cfg = DownloaderHelper().get_config(downloader)
        if not cfg or not getattr(cfg, "config", None):
            return None, f"未找到下载器 {downloader} 的配置"
        settings = cfg.config or {}
        host = str(settings.get("host") or "").strip()
        if not host:
            return None, f"下载器 {downloader} 缺少连接地址"
        client = qbittorrentapi.Client(
            host=host,
            port=settings.get("port"),
            username=settings.get("username") or "",
            password=settings.get("password") or "",
            REQUESTS_ARGS={"timeout": (3, 10), "allow_redirects": False},
        )
        rows = client.torrents_info(torrent_hashes=clean_hashes) or []
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            h = str(getattr(row, "hash", "") or (row.get("hash") if isinstance(row, dict) else "") or "").strip().lower()
            if not h:
                continue
            save_p = str(getattr(row, "save_path", "") or (row.get("save_path") if isinstance(row, dict) else "") or "").strip()
            content_p = str(getattr(row, "content_path", "") or (row.get("content_path") if isinstance(row, dict) else "") or "").strip()
            name = str(getattr(row, "name", "") or (row.get("name") if isinstance(row, dict) else "") or "").strip()
            state = str(getattr(row, "state", "") or (row.get("state") if isinstance(row, dict) else "") or "").strip()
            result[h] = {
                "hash": h,
                "save_path": save_p,
                "content_path": content_p,
                "name": name,
                "state": state,
            }
        return result, ""
    except Exception as exc:
        return None, f"qBittorrent({downloader}) 查询失败: {type(exc).__name__}: {exc}"


def _collect_download_scan_roots(
    cfg: pt_pipeline.PtAutomationConfig,
    extra_roots: list[str] | tuple[str, ...] | None = None,
) -> list[Path]:
    raw_roots: list[str] = []
    if extra_roots is not None:
        raw_roots.extend(str(r or "").strip() for r in extra_roots if str(r or "").strip())
    else:
        if cfg.download_root_path:
            raw_roots.append(cfg.download_root_path)
        try:
            raw_roots.extend(core_config.detect_mp_local_media_dirs())
        except Exception:
            pass
    roots: list[Path] = []
    seen: set[str] = set()
    for r in raw_roots:
        if not r or r in seen:
            continue
        p = Path(r)
        if p.is_dir():
            seen.add(r)
            roots.append(p)
    return roots


def _scan_download_roots_for_names(
    roots: list[Path],
    target_names: set[str],
    *,
    max_depth: int = 3,
    max_entries: int = 5000,
) -> list[str]:
    if not roots or not target_names:
        return []
    hits: list[str] = []
    lowered = {n.lower() for n in target_names if n}
    visited = 0
    for root in roots:
        root_depth = len(root.parts)
        try:
            for directory, dirs, files in os.walk(root, followlinks=False):
                cur_depth = len(Path(directory).parts) - root_depth
                if cur_depth >= max_depth:
                    dirs[:] = []
                for fname in files:
                    visited += 1
                    if fname.lower() in lowered:
                        hits.append(os.path.join(directory, fname))
                    if visited >= max_entries:
                        return hits
        except OSError:
            continue
    return hits


def reconcile_false_cleaned_tasks(
    store,
    *,
    now: int | None = None,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
    qb_inspector: Callable[[str, list[str]], tuple[dict[str, dict[str, Any]] | None, str]] | None = None,
    download_roots: list[str] | tuple[str, ...] | None = None,
    library_roots: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """对账修复：扫描已标 TORRENT_CLEANED 的任务，任一判据成立即恢复为 VERIFIED（绝不自动删除）：
    1. local_src_path / transfer_dest_path 直接或经宿主机↔容器路径映射后存在；
    2. qBittorrent 中该 info_hash 种子仍然存在，或 qB 报告的 content_path/save_path 经映射存在；
    3. MP 整理目录（mp_observations.dest / /media/link / DirectoryHelper.library_path）中仍有硬链或副本残留；
    4. 已配置下载目录扫描命中对应视频文件名。
    同时输出三类路径诊断计数、样本不可见路径、已配置路径映射与容器已挂载目录，禁止静默吞掉异常。
    """
    stamp = int(time() * 1000) if now is None else int(now)
    cfg = pt_pipeline.load_pt_config(store)
    scan_roots = _collect_download_scan_roots(cfg, extra_roots=download_roots)
    lib_roots = (
        [Path(str(r)) for r in library_roots if str(r or "").strip() and Path(str(r)).is_dir()]
        if library_roots is not None
        else _collect_local_library_roots(store)
    )
    detected_dirs = list(dict.fromkeys([*(str(p) for p in scan_roots), *(str(p) for p in lib_roots)]))
    with store.read() as db:
        cleaned_tasks = [
            dict(r)
            for r in db.execute(
                """
                SELECT pipeline_id, title, year, downloader, info_hash, save_path, verified_at
                FROM pt_pipeline_tasks
                WHERE state='TORRENT_CLEANED'
                ORDER BY updated_at DESC
                """
            ).fetchall()
        ]
        files_by_pid: dict[str, list[dict[str, Any]]] = {}
        mp_org_hits_by_pid: dict[str, list[str]] = {}
        for t in cleaned_tasks:
            pid = str(t["pipeline_id"])
            frows = [
                dict(r)
                for r in db.execute(
                    "SELECT id, file_key, local_src_path, transfer_dest_path, cloud_path, strm_path, size, verify_status FROM pt_pipeline_files WHERE pipeline_id=?",
                    (pid,),
                ).fetchall()
            ]
            files_by_pid[pid] = frows
            mp_org_hits_by_pid[pid] = _find_mp_organized_files(
                db, store, t, frows, path_maps=path_maps, library_roots=lib_roots,
            )

    diagnostics: dict[str, Any] = {
        "checked_tasks": len(cleaned_tasks),
        "empty_path_count": 0,
        "container_invisible_count": 0,
        "exists_on_disk_count": 0,
        "qb_exists_count": 0,
        "qb_path_exists_count": 0,
        "mp_library_hit_count": 0,
        "download_dir_hit_count": 0,
        "reconciled_count": 0,
        "sample_invisible_paths": [],
        "configured_path_maps": [f"{p[0]} => {p[1]}" for p in (path_maps or ())],
        "detected_local_dirs": detected_dirs[:8],
        "qb_errors": [],
        "write_error": "",
    }
    if not cleaned_tasks:
        return {"reconciled_count": 0, "items": [], "diagnostics": diagnostics}

    # 按下载器批量查询 qBittorrent 现存种子，避免逐条发请求
    hashes_by_dl: dict[str, list[str]] = {}
    for t in cleaned_tasks:
        dl = str(t.get("downloader") or "").strip()
        ih = str(t.get("info_hash") or "").strip().lower()
        if dl and ih:
            hashes_by_dl.setdefault(dl, []).append(ih)

    inspector = qb_inspector or _default_qb_torrents_map
    qb_maps: dict[str, dict[str, dict[str, Any]]] = {}
    for dl, hashes in hashes_by_dl.items():
        qmap, qerr = inspector(dl, list(dict.fromkeys(hashes)))
        if qerr:
            diagnostics["qb_errors"].append(qerr)
            logger.warning("PT115 reconcile_false_cleaned_tasks: %s", qerr)
        if isinstance(qmap, dict):
            qb_maps[dl] = {str(k).lower(): v for k, v in qmap.items()}

    reconciled: list[dict[str, Any]] = []
    for t in cleaned_tasks:
        pid = str(t["pipeline_id"])
        dl = str(t.get("downloader") or "").strip()
        ih = str(t.get("info_hash") or "").strip().lower()
        files = files_by_pid.get(pid, [])

        existing_paths: list[str] = []
        existing_file_ids: list[int] = []
        raw_paths_checked: list[str] = []
        target_names: set[str] = set()

        for f in files:
            src = str(f.get("local_src_path") or "").strip()
            dest = str(f.get("transfer_dest_path") or "").strip()
            fkey = str(f.get("file_key") or "").strip()
            for candidate_name_src in (src, dest, fkey):
                if candidate_name_src:
                    nm = PurePosixPath(candidate_name_src).name
                    if nm and PurePosixPath(nm).suffix.lower() in VIDEO:
                        target_names.add(nm)
            file_hit = False
            for raw_p in dict.fromkeys(x for x in (src, dest) if x):
                raw_paths_checked.append(raw_p)
                for cand in _expand_mapped_paths(raw_p, path_maps):
                    if _inode_info(cand)[0]:
                        if cand not in existing_paths:
                            existing_paths.append(cand)
                        file_hit = True
            if file_hit:
                existing_file_ids.append(int(f["id"]))

        if not raw_paths_checked:
            diagnostics["empty_path_count"] += 1
        elif existing_paths:
            diagnostics["exists_on_disk_count"] += 1
        else:
            diagnostics["container_invisible_count"] += 1
            if len(diagnostics["sample_invisible_paths"]) < 3:
                sample = raw_paths_checked[0]
                if sample not in diagnostics["sample_invisible_paths"]:
                    diagnostics["sample_invisible_paths"].append(sample)

        # 判据 2：qB 种子仍在，或 qB 报告的 content_path / save_path 经映射存在
        qb_entry = (qb_maps.get(dl) or {}).get(ih) if (dl and ih) else None
        qb_exists = qb_entry is not None
        qb_path_hit = False
        if qb_exists:
            diagnostics["qb_exists_count"] += 1
            for qraw in dict.fromkeys(
                x for x in (
                    str(qb_entry.get("content_path") or "").strip(),
                    str(qb_entry.get("save_path") or "").strip(),
                ) if x
            ):
                for cand in _expand_mapped_paths(qraw, path_maps):
                    if qraw == str(qb_entry.get("content_path") or "").strip() and os.path.exists(cand):
                        if cand not in existing_paths:
                            existing_paths.append(cand)
                        qb_path_hit = True
                    elif os.path.isdir(cand) and target_names:
                        for tn in target_names:
                            joined = os.path.join(cand, tn)
                            if _inode_info(joined)[0]:
                                if joined not in existing_paths:
                                    existing_paths.append(joined)
                                qb_path_hit = True
            if qb_path_hit:
                diagnostics["qb_path_exists_count"] += 1

        # 判据 3：MP 整理目录（mp_observations.dest / /media/link / DirectoryHelper.library_path）硬链/副本残留
        mp_org_hits = mp_org_hits_by_pid.get(pid) or []
        mp_lib_hit = False
        if mp_org_hits:
            for mp_p in mp_org_hits:
                if mp_p not in existing_paths:
                    existing_paths.append(mp_p)
            mp_lib_hit = True
            diagnostics["mp_library_hit_count"] += 1

        # 判据 4：若前三项未命中，尝试在配置的下载目录中按视频文件名扫描
        dir_hit = False
        if not existing_paths and not qb_exists and scan_roots and target_names:
            found_in_dir = _scan_download_roots_for_names(scan_roots, target_names)
            if found_in_dir:
                for fp in found_in_dir:
                    if fp not in existing_paths:
                        existing_paths.append(fp)
                dir_hit = True
                diagnostics["download_dir_hit_count"] += 1

        if not existing_paths and not qb_exists:
            continue

        reasons: list[str] = []
        if qb_exists:
            reasons.append("qB 种子仍在")
        if mp_lib_hit:
            reasons.append(f"MP 整理目录残留文件仍在（{mp_org_hits[0]}）")
        elif existing_paths:
            reasons.append(f"本地文件仍在（共 {len(existing_paths)} 个路径：{existing_paths[0]}）")
        if dir_hit and not qb_exists:
            reasons.append("下载目录扫描命中")
        reconciled.append({
            "pipeline_id": pid,
            "title": str(t.get("title") or pid),
            "existing_paths": existing_paths,
            "mp_library_paths": mp_org_hits,
            "qb_exists": qb_exists,
            "reason": "、".join(reasons),
            "file_ids": existing_file_ids or [int(f["id"]) for f in files],
        })

    if reconciled:
        try:
            with store.write() as db:
                for rec in reconciled:
                    pid = rec["pipeline_id"]
                    note = f"此前误标已清理，{rec['reason']}，请核对后重新勾选清理"[:480]
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state='VERIFIED', last_error=?, updated_at=? WHERE pipeline_id=?",
                        (note, stamp, pid),
                    )
                    for fid in rec["file_ids"]:
                        db.execute(
                            "UPDATE pt_pipeline_files SET local_cleaned=0, state='VERIFIED', updated_at=? WHERE id=?",
                            (stamp, fid),
                        )
                    # 若整理目录命中且原 transfer_dest_path 为空，顺手回填 transfer_dest_path 便于后续一键清理
                    if rec["mp_library_paths"] and len(rec["file_ids"]) == 1:
                        db.execute(
                            "UPDATE pt_pipeline_files SET transfer_dest_path=CASE WHEN transfer_dest_path='' THEN ? ELSE transfer_dest_path END WHERE id=?",
                            (rec["mp_library_paths"][0], rec["file_ids"][0]),
                        )
            diagnostics["reconciled_count"] = len(reconciled)
        except Exception as exc:
            err_msg = f"对账写回数据库失败: {type(exc).__name__}: {exc}"
            diagnostics["write_error"] = err_msg
            logger.warning("PT115 reconcile_false_cleaned_tasks %s", err_msg)
            return {
                "reconciled_count": 0,
                "items": [],
                "diagnostics": diagnostics,
            }

    logger.info(
        "PT115 对账完成: checked=%d reconciled=%d disk=%d qb=%d mp_lib=%d empty=%d invisible=%d dir_hit=%d qb_errors=%d samples=%s",
        diagnostics["checked_tasks"],
        diagnostics["reconciled_count"],
        diagnostics["exists_on_disk_count"],
        diagnostics["qb_exists_count"],
        diagnostics["mp_library_hit_count"],
        diagnostics["empty_path_count"],
        diagnostics["container_invisible_count"],
        diagnostics["download_dir_hit_count"],
        len(diagnostics["qb_errors"]),
        diagnostics["sample_invisible_paths"],
    )
    return {
        "reconciled_count": len(reconciled),
        "items": [
            {
                "pipeline_id": r["pipeline_id"],
                "title": r["title"],
                "existing_paths": r["existing_paths"],
                "qb_exists": r["qb_exists"],
                "reason": r["reason"],
            }
            for r in reconciled
        ],
        "diagnostics": diagnostics,
    }


_CLEANUP_EXEC_LOCK = Lock()


def execute_cleanup(
    store,
    *,
    phase: str = "full",
    dry_run: bool = True,
    confirmed: bool = False,
    allow_auto: bool = False,
    intent: str | None = None,
    pipeline_ids: list[str] | None = None,
    qb_deleter: Callable[[str, str, bool], bool] | None = None,
    qb_checker: Callable[[str, str], bool | None] | None = None,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
    library_roots: list[str] | tuple[str, ...] | None = None,
    delete_wait_timeout: float | None = None,
    delete_poll_interval: float = 0.25,
    cancel_event=None,
    now: int | None = None,
) -> dict[str, Any]:
    if not _CLEANUP_EXEC_LOCK.acquire(blocking=False):
        raise RuntimeError("已有空间清理任务正在执行，请勿并发重入")
    try:
        return _execute_cleanup_locked(
            store,
            phase=phase,
            dry_run=dry_run,
            confirmed=confirmed,
            allow_auto=allow_auto,
            intent=intent,
            pipeline_ids=pipeline_ids,
            qb_deleter=qb_deleter,
            qb_checker=qb_checker,
            path_maps=path_maps,
            library_roots=library_roots,
            delete_wait_timeout=delete_wait_timeout,
            delete_poll_interval=delete_poll_interval,
            cancel_event=cancel_event,
            now=now,
        )
    finally:
        _CLEANUP_EXEC_LOCK.release()


def _execute_cleanup_locked(
    store,
    *,
    phase: str = "full",
    dry_run: bool = True,
    confirmed: bool = False,
    allow_auto: bool = False,
    intent: str | None = None,
    pipeline_ids: list[str] | None = None,
    qb_deleter: Callable[[str, str, bool], bool] | None = None,
    qb_checker: Callable[[str, str], bool | None] | None = None,
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] | list[tuple[str, str]] = (),
    library_roots: list[str] | tuple[str, ...] | None = None,
    delete_wait_timeout: float | None = None,
    delete_poll_interval: float = 0.25,
    cancel_event=None,
    now: int | None = None,
) -> dict[str, Any]:
    """
    执行单阶段彻底清理（phase='full'，一次性删除 qB 种子 + 下载源文件 + MP 整理硬链/副本真正腾出硬盘空间），
    显式区分三种调用意图 intent：'preview'（模拟预览）/ 'manual'（人工确认手动清理）/ 'auto'（自动清理）。
    """
    cfg = pt_pipeline.load_pt_config(store)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"
    stamp = int(time() * 1000) if now is None else int(now)

    is_live = (dry_run is False)
    if intent in ("preview", "manual", "auto"):
        resolved_intent = intent
    elif not is_live:
        resolved_intent = "preview"
    elif allow_auto:
        resolved_intent = "auto"
    elif confirmed and pipeline_ids:
        resolved_intent = "manual"
    else:
        resolved_intent = "auto"

    explicit_manual = bool(resolved_intent == "manual" and confirmed and pipeline_ids)
    explicit_auto = bool(
        resolved_intent == "auto"
        and allow_auto
        and cfg.auto_cleanup_enabled
        and not cfg.cleanup_dry_run
        and cfg.cleanup_timing_policy in ("after_verified", "after_seed")
    )
    # R12：彻底移除 legacy_unlocked（旧 cleanup_enabled 仅作迁移提示，绝不单独放行 execute_cleanup）
    if is_live and not (explicit_manual or explicit_auto):
        raise PermissionError("自动/真实清理策略未开启，已阻断真实删除")

    # P0-E（S03）：显式传入 pipeline_ids（含空列表 [] 或全空白）时，空值一律不执行，绝不扩大为全库扫描
    if pipeline_ids is not None:
        target_pids = [str(p).strip() for p in pipeline_ids if str(p or "").strip()]
        if not target_pids:
            return {
                "run_id": "",
                "mode": "live" if is_live else "dry_run",
                "phase": phase_norm,
                "intent": resolved_intent,
                "eligible_count": 0,
                "cleaned_count": 0,
                "blocked_count": 0,
                "logical_bytes": 0,
                "freed_bytes": 0,
                "items": [],
                "real_115_writes": 0,
            }
    else:
        with store.read() as db:
            rows = db.execute(
                """
                SELECT pipeline_id FROM pt_pipeline_tasks
                WHERE state IN ('VERIFIED', 'LOCAL_CLEANED', 'SEEDING')
                ORDER BY updated_at ASC
                """
            ).fetchall()
        target_pids = [str(r["pipeline_id"]) for r in rows]

    run_id = f"clean-{uuid.uuid4().hex[:10]}"
    eligible_count = 0
    cleaned_count = 0
    blocked_count = 0
    logical_bytes = 0
    freed_bytes = 0
    details: list[dict[str, Any]] = []

    for pid in target_pids:
        if cancel_event is not None and cancel_event.is_set():
            break
        ev = evaluate_cleanup_gates(store, pid, cfg, phase=phase_norm, intent=resolved_intent, now=stamp)
        if not ev["eligible"]:
            blocked_count += 1
            details.append({
                "pipeline_id": pid,
                "title": ev["title"],
                "action": "blocked",
                "reasons": ev["blocked_reasons"],
                "logical_bytes": 0,
                "freed_bytes": 0,
            })
            continue

        eligible_count += 1
        task = ev["task"]
        files = ev["files"]
        item_logical = 0
        item_freed = 0
        deleted_paths: list[str] = []

        if phase_norm == "local_temp":
            for f in files:
                src = str(f.get("local_src_path") or "").strip()
                dest = str(f.get("transfer_dest_path") or "").strip()
                # 阶段 A 严禁删除做种源文件，校验 dest 的 inode 防止通过符号链接/路径别名误删做种源文件
                if not dest or dest == src:
                    continue
                exists, d_dev, d_ino, nlink, fsz = _inode_info(dest)
                if not exists:
                    continue
                s_ok, s_dev, s_ino, _s_nlink, _s_sz = _inode_info(src)
                if s_ok and d_dev == s_dev and d_ino == s_ino and nlink <= 1:
                    continue
                if s_ok and Path(dest).resolve() == Path(src).resolve():
                    continue
                item_logical += fsz
                will_free = fsz if nlink <= 1 else 0
                item_freed += will_free
                if is_live:
                    os.unlink(dest)
                deleted_paths.append(dest)
            if is_live:
                with store.write() as db:
                    db.execute(
                        "UPDATE pt_pipeline_files SET local_cleaned=1, state='LOCAL_CLEANED', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
                    next_state = "SEEDING" if int(task.get("seeding_time_sec") or 0) > 0 else "LOCAL_CLEANED"
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state=?, updated_at=? WHERE pipeline_id=?",
                        (next_state, stamp, pid),
                    )
            cleaned_count += 1
        elif phase_norm == "full":
            # 单阶段彻底清理：一次性删除 qB 种子 + 下载源文件 + MP 整理硬链/副本，
            # 删除后逐项复核所有源文件/硬链路径与 qB 种子状态，严禁假清理！
            inode_meta: dict[tuple[int, int], dict[str, Any]] = {}
            planned_identities: dict[str, tuple[int, int, int, int]] = {}
            src_paths: list[str] = []
            dest_to_unlink: list[str] = []
            scraped_folders: set[str] = set()
            dest_conflict_reasons: list[str] = []
            for f in files:
                raw_src = str(f.get("local_src_path") or "").strip()
                raw_dest = str(f.get("transfer_dest_path") or "").strip()
                src = next((c for c in _expand_mapped_paths(raw_src, path_maps) if _inode_info(c)[0]), raw_src)
                dest = next((c for c in _expand_mapped_paths(raw_dest, path_maps) if _inode_info(c)[0]), raw_dest)
                s_ok, s_dev, s_ino, s_nlink, s_sz = _inode_info(src)
                if s_ok:
                    try:
                        s_st = os.lstat(src)
                        planned_identities[src] = (
                            int(s_st.st_dev),
                            int(s_st.st_ino),
                            int(s_st.st_size),
                            int(s_st.st_mtime_ns),
                        )
                    except OSError:
                        pass
                    hardlink_targets = _discover_hardlink_targets(src, dest)
                    src_paths.append(src)
                    deleted_paths.append(src)
                    entry = inode_meta.setdefault((s_dev, s_ino), {"nlink": s_nlink, "size": s_sz, "paths": set()})
                    entry["paths"].add(src)
                else:
                    # 源文件已被 qB 删除或路径在容器内不可见时，对原整理路径必须校验归属，
                    # 绝不误删路径重用/大小变化或无哈希无身份基准的等长新文件（T07 + S04 止血）
                    expected_fsize = int(f.get("size") or 0)
                    d_exists, d_dev0, d_ino0, _dn, d_sz = _inode_info(dest) if (dest and dest != src) else (False, 0, 0, 0, 0)
                    if d_exists:
                        recorded_sha1 = str(f.get("local_sha1") or f.get("cloud_sha1") or "").strip().lower()
                        try:
                            f_det = json.loads(f.get("verify_detail_json") or "{}")
                        except Exception:
                            f_det = {}
                        rec_dest_stat = f_det.get("dest_stat") if isinstance(f_det.get("dest_stat"), dict) else None
                        dest_stat_ok = False
                        if rec_dest_stat is not None:
                            try:
                                dst_st = os.lstat(dest)
                                dest_stat_ok = (
                                    int(dst_st.st_dev) == int(rec_dest_stat.get("dev", -1))
                                    and int(dst_st.st_ino) == int(rec_dest_stat.get("ino", -1))
                                    and int(dst_st.st_size) == int(rec_dest_stat.get("size", -1))
                                    and int(dst_st.st_mtime_ns) == int(rec_dest_stat.get("mtime_ns", -1))
                                )
                            except OSError:
                                dest_stat_ok = False
                        if expected_fsize > 0 and d_sz != expected_fsize:
                            dest_conflict_reasons.append(
                                f"整理路径文件大小与原任务不一致，疑似已被新文件替换，已保护保留：{dest}（当前 {d_sz}B vs 原记录 {expected_fsize}B）"
                            )
                            hardlink_targets = []
                        elif recorded_sha1:
                            # R06：源文件已丢失且整理路径出现等长文件时，必须校验 SHA1 证明归属，防止等长不同内容新文件被误删
                            try:
                                h = hashlib.sha1()
                                with open(dest, "rb") as fp:
                                    for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                                        h.update(chunk)
                                actual_sha1 = h.hexdigest().lower()
                            except OSError:
                                actual_sha1 = ""
                            if actual_sha1 != recorded_sha1:
                                dest_conflict_reasons.append(
                                    f"整理路径文件内容哈希与原任务不一致（等长不同内容），疑似已被新文件替换，已保护保留：{dest}"
                                )
                                hardlink_targets = []
                            else:
                                hardlink_targets = [dest]
                        elif dest_stat_ok:
                            hardlink_targets = [dest]
                        else:
                            # S04：无源文件、无 SHA1 且无匹配的核验期 dest_stat 身份基准时，禁止仅凭等长删除
                            dest_conflict_reasons.append(
                                f"整理路径缺少源文件与 SHA1/inode 归属证明，禁止仅凭大小相同删除，已保护保留：{dest}"
                            )
                            hardlink_targets = []
                    else:
                        exec_lib_roots = (
                            [Path(str(r)) for r in library_roots if str(r or "").strip() and Path(str(r)).is_dir()]
                            if library_roots is not None
                            else _collect_local_library_roots(store)
                        )
                        with store.read() as db:
                            hardlink_targets = _find_mp_organized_files(
                                db, store, task, [f], path_maps=path_maps, library_roots=exec_lib_roots,
                            )
                for target in hardlink_targets:
                    d_ok, d_dev, d_ino, d_nlink, d_sz = _inode_info(target)
                    if not d_ok or target == src:
                        continue
                    try:
                        t_st = os.lstat(target)
                        planned_identities[target] = (
                            int(t_st.st_dev),
                            int(t_st.st_ino),
                            int(t_st.st_size),
                            int(t_st.st_mtime_ns),
                        )
                    except OSError:
                        continue
                    deleted_paths.append(target)
                    dest_to_unlink.append(target)
                    scraped_folders.add(str(Path(target).parent))
                    entry = inode_meta.setdefault((d_dev, d_ino), {"nlink": d_nlink, "size": d_sz, "paths": set()})
                    entry["paths"].add(target)

            # 执行前再次核对最终删除清单（含扩展硬链）是否与其他活动种子共享路径或 inode（T27 止血）
            with store.read() as db:
                exec_shared = _cross_torrent_shared_paths(
                    db,
                    task.get("torrent_task_id"),
                    [*src_paths, *dest_to_unlink],
                )
            if exec_shared:
                dest_conflict_reasons.append(f"最终删除清单与其他做种任务共享文件或 inode，已中止清理：{exec_shared[0]}")

            if is_live:
                verify_notes: list[str] = []
                residual_paths: list[str] = []
                qb_failed_reason = "；".join(dest_conflict_reasons) if dest_conflict_reasons else ""
                manual_unlink_src = False
                deleter = qb_deleter or _default_qb_deleter
                checker = qb_checker if qb_checker is not None else (_default_qb_torrent_exists if qb_deleter is None else None)
                wait_timeout = (
                    max(0.0, float(delete_wait_timeout))
                    if delete_wait_timeout is not None
                    else (10.0 if qb_deleter is None else 0.0)
                )
                poll_step = max(0.02, float(delete_poll_interval or 0.25))
                dl_name = str(task["downloader"])
                ih_val = str(task["info_hash"])

                del_ret = True if qb_failed_reason else deleter(dl_name, ih_val, True)
                if not qb_failed_reason and del_ret is False:
                    still_in_qb = checker(dl_name, ih_val) if checker is not None else None
                    if still_in_qb is False and (src_paths or dest_to_unlink):
                        # qB 明确确认种子已不存在，且本次已全部通过安全门禁：允许直接 unlink 本地残留源文件与硬链自愈，打破重试死锁
                        manual_unlink_src = True
                        verify_notes.append("qB 种子已不存在，门禁复核通过后已直接删除本地残留文件")
                    elif still_in_qb is False and not src_paths and not dest_to_unlink:
                        # qB 明确确认种子已不存在，且本地源文件与 MP 整理目录均无残留文件：安全归档收敛为 TORRENT_CLEANED（freed_bytes=0）
                        manual_unlink_src = True
                        verify_notes.append("qB 种子与本地文件均已不存在，已自动归档收敛")
                    else:
                        # still_in_qb 为 True 或 None（未知）时绝不当成已移除，中止删除并保留文件
                        qb_failed_reason = (
                            "qBittorrent 删种返回 False 且复查状态未知，已中止删除保护文件"
                            if still_in_qb is None
                            else "qBittorrent 删种未成功（种子仍然存在或返回 False）"
                        )

                # qB 删种为异步操作：对大文件轮询等待种子消失且源文件从磁盘移除（受 wait_timeout 上限约束），避免立即复核误判残留
                if not qb_failed_reason and not manual_unlink_src:
                    deadline = monotonic() + wait_timeout
                    while True:
                        still_in_qb = checker(dl_name, ih_val) if checker is not None else None
                        src_remaining = [p for p in src_paths if _inode_info(p)[0]]
                        if still_in_qb is not True and not src_remaining:
                            break
                        if monotonic() >= deadline or (cancel_event is not None and cancel_event.is_set()):
                            break
                        sleep(min(poll_step, max(0.0, deadline - monotonic())))
                    if checker is not None:
                        still_in_qb = checker(dl_name, ih_val)
                        if still_in_qb is True:
                            qb_failed_reason = "复核发现 qBittorrent 种子仍然存在，未完成删种"
                        elif still_in_qb is None:
                            # R07：区分「确认不存在」与「无法确认」，未知状态只记录待复核，绝不继续删除硬链或标 TORRENT_CLEANED
                            qb_failed_reason = "复核 qBittorrent 种子状态未知（无法确认已移除），已中止删除硬链并保留待复核"

                # 仅当删种成功或确认种子已不存在（自愈路径）时，继续清理本地残留文件、整理目录硬链与刮削目录
                if not qb_failed_reason:
                    if manual_unlink_src:
                        for p in src_paths:
                            try:
                                if os.path.exists(p):
                                    # C (F04)：补删源路径前同样复核 (dev, ino, size, mtime_ns)，防止 qB 调用期间被无关新文件替换
                                    expected_id = planned_identities.get(p)
                                    if expected_id is not None:
                                        cur_st = os.lstat(p)
                                        cur_id = (
                                            int(cur_st.st_dev),
                                            int(cur_st.st_ino),
                                            int(cur_st.st_size),
                                            int(cur_st.st_mtime_ns),
                                        )
                                        if cur_id != expected_id:
                                            verify_notes.append(f"删除前发现源路径已被新文件替换（inode/mtime 变化），已保护保留：{p}")
                                            continue
                                    os.unlink(p)
                            except OSError as exc:
                                verify_notes.append(f"删除残留源文件失败 {p}: {exc}")
                    for p in dest_to_unlink:
                        try:
                            if os.path.exists(p):
                                # S05（P0-C TOCTOU 保护）：unlink 前再次核对 (dev, ino, size, mtime_ns)，
                                # 若 qB 删种等待期间路径被新文件替换，严禁 unlink 并记入冲突残留
                                expected_id = planned_identities.get(p)
                                if expected_id is not None:
                                    cur_st = os.lstat(p)
                                    cur_id = (
                                        int(cur_st.st_dev),
                                        int(cur_st.st_ino),
                                        int(cur_st.st_size),
                                        int(cur_st.st_mtime_ns),
                                    )
                                    if cur_id != expected_id:
                                        verify_notes.append(f"删除前发现整理路径已被新文件替换（inode/mtime 变化），已保护保留：{p}")
                                        continue
                                os.unlink(p)
                        except OSError as exc:
                            verify_notes.append(f"删除硬链失败 {p}: {exc}")

                    # 逐项复核：源文件与所有已发现硬链必须确认从磁盘消失
                    all_expected = list(dict.fromkeys([*src_paths, *dest_to_unlink]))
                    for p in all_expected:
                        if _inode_info(p)[0]:
                            residual_paths.append(p)

                    # 仅按实际消失的 inode 核算 logical_bytes 与 freed_bytes；硬链未删净时 freed 记 0 并明确说明
                    for _ino_key, meta in inode_meta.items():
                        unlinked_count = sum(1 for p in meta["paths"] if not _inode_info(p)[0])
                        if unlinked_count > 0:
                            item_logical += int(meta["size"]) * unlinked_count
                        remaining_links = int(meta["nlink"]) - unlinked_count
                        if unlinked_count >= int(meta["nlink"]) and remaining_links <= 0:
                            item_freed += int(meta["size"])
                        elif unlinked_count > 0 and remaining_links > 0:
                            verify_notes.append(
                                f"硬链未删净，实际腾出记 0（该文件仍有 {remaining_links} 个其他硬链接）"
                            )

                    if not residual_paths:
                        folder_paths, folder_logical, folder_freed = _remove_scraped_folders(
                            scraped_folders, dry_run=False,
                        )
                        deleted_paths.extend(folder_paths)
                        item_logical += folder_logical
                        item_freed += folder_freed

                if qb_failed_reason or residual_paths:
                    fail_reasons: list[str] = []
                    if qb_failed_reason:
                        fail_reasons.append(qb_failed_reason)
                    if residual_paths:
                        fail_reasons.append(
                            f"删除后仍有 {len(residual_paths)} 个本地文件残留：{', '.join(residual_paths[:5])}"
                        )
                    fail_reasons.extend(verify_notes)
                    fail_text = "；".join(dict.fromkeys(fail_reasons))
                    with store.write() as db:
                        db.execute(
                            "UPDATE pt_pipeline_tasks SET state='VERIFIED', last_error=?, updated_at=? WHERE pipeline_id=?",
                            (f"清理未完成（已拦截假清理）：{fail_text}"[:500], stamp, pid),
                        )
                    blocked_count += 1
                    logical_bytes += item_logical
                    freed_bytes += item_freed
                    details.append({
                        "pipeline_id": pid,
                        "title": ev["title"],
                        "action": "failed",
                        "paths": deleted_paths,
                        "residual_paths": residual_paths,
                        "reasons": fail_reasons,
                        "verify_result": fail_text,
                        "logical_bytes": item_logical,
                        "freed_bytes": item_freed,
                    })
                    continue

                with store.write() as db:
                    db.execute(
                        "UPDATE pt_pipeline_files SET local_cleaned=1, state='LOCAL_CLEANED', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state='TORRENT_CLEANED', last_error='', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
                verify_summary_text = (
                    "删除后复核通过：" + "；".join(verify_notes)
                    if verify_notes
                    else "删除后复核通过：qB 种子、源文件及已发现硬链均已消失"
                )
            else:
                for _ino_key, meta in inode_meta.items():
                    cnt = len(meta["paths"])
                    item_logical += int(meta["size"]) * cnt
                    if cnt >= int(meta["nlink"]):
                        item_freed += int(meta["size"])
                folder_paths, folder_logical, folder_freed = _remove_scraped_folders(
                    scraped_folders, dry_run=True, ignored_files=set(dest_to_unlink),
                )
                deleted_paths.extend(folder_paths)
                item_logical += folder_logical
                item_freed += folder_freed
                verify_summary_text = "Dry-Run 模拟预览（未删除任何文件）"
            cleaned_count += 1
        else:
            # 兼容历史 seeding_torrent 阶段调用
            for f in files:
                src = str(f.get("local_src_path") or "").strip()
                exists, _dev, _ino, nlink, fsz = _inode_info(src)
                if exists:
                    item_logical += fsz
                    item_freed += fsz if nlink <= 1 else 0
                    deleted_paths.append(src)
            if is_live:
                deleter = qb_deleter or _default_qb_deleter
                deleter(str(task["downloader"]), str(task["info_hash"]), True)
                with store.write() as db:
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state='TORRENT_CLEANED', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
            cleaned_count += 1

        logical_bytes += item_logical
        freed_bytes += item_freed
        detail_entry: dict[str, Any] = {
            "pipeline_id": pid,
            "title": ev["title"],
            "action": "cleaned" if is_live else "dry_run_eligible",
            "paths": deleted_paths,
            "logical_bytes": item_logical,
            "freed_bytes": item_freed,
        }
        if phase_norm == "full":
            detail_entry["verify_result"] = verify_summary_text
        details.append(detail_entry)

    mode = "live" if is_live else "dry_run"
    has_activity = bool(eligible_count > 0 or cleaned_count > 0 or blocked_count > 0 or details)
    if has_activity:
        with store.write() as db:
            db.execute(
                """
                INSERT INTO pt_cleanup_runs(
                    run_id, phase, mode, status, eligible_count, cleaned_count,
                    blocked_count, logical_bytes, freed_bytes, detail_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id, phase_norm, mode, "completed", eligible_count, cleaned_count,
                    blocked_count, logical_bytes, freed_bytes,
                    json.dumps(details, ensure_ascii=False), stamp,
                ),
            )

    return {
        "run_id": run_id,
        "phase": phase_norm,
        "mode": mode,
        "status": "completed",
        "eligible_count": eligible_count,
        "cleaned_count": cleaned_count,
        "blocked_count": blocked_count,
        "logical_bytes": logical_bytes,
        "freed_bytes": freed_bytes,
        "items": details,
        "skipped_empty_record": not has_activity,
        "real_115_writes": 0,
    }


def list_cleanup_runs(store, *, limit: int = 30) -> dict[str, Any]:
    with store.read() as db:
        rows = db.execute(
            """
            SELECT * FROM pt_cleanup_runs
            WHERE eligible_count > 0 OR cleaned_count > 0 OR blocked_count > 0
               OR logical_bytes > 0 OR freed_bytes > 0
            ORDER BY created_at DESC LIMIT ?
            """,
            (max(1, int(limit or 30)),),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        try:
            d["details"] = json.loads(d.get("detail_json") or "[]")
        except Exception:
            d["details"] = []
        items.append(d)
    return {"total": len(items), "items": items, "real_115_writes": 0}


def _collect_orphan_scan_roots(store, extra_roots: list[str] | tuple[str, ...] | None = None) -> list[Path]:
    """仅扫描 MP 整理目录（如 /media/link 及 MP 配置的本地 library_path），绝不扫描 STRM 根目录或原始下载目录。"""
    if extra_roots is not None:
        return [Path(str(r)) for r in extra_roots if str(r or "").strip() and Path(str(r)).is_dir()]
    strm_root = ""
    try:
        strm_root = str(core_config.load_core_config(store).local_strm_root or "").strip().rstrip("/")
    except Exception:
        strm_root = ""
    candidates: list[str] = ["/media/link"]
    try:
        from .core_mp_adapter import _detect_mp_library_dirs
        for entry in _detect_mp_library_dirs():
            lp = str(entry.get("library_path") or "").strip()
            if lp:
                candidates.append(lp)
    except Exception:
        pass
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        norm = raw.rstrip("/")
        if not norm or norm in seen:
            continue
        if strm_root and (norm == strm_root or norm.startswith(strm_root + "/")):
            continue
        p = Path(norm)
        if p.is_dir():
            seen.add(norm)
            roots.append(p)
    return roots


def scan_orphan_library_residuals(
    store,
    *,
    library_roots: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """扫描整理目录（/media/link）中的存量/非订阅孤立残留：
    1. 未被任何活跃 PT 任务引用的孤立视频文件（如插件启用前下载的《罗小黑战记》），
       对照 115 账本与本地可读 .strm 核验是否已安全入库 115（仅核验通过才标 safe_to_clean=True）；
    2. 仅剩 NFO/海报等刮削附件、不含任何视频文件的空刮削目录。
    本函数纯只读，绝不删除任何文件。
    """
    roots = _collect_orphan_scan_roots(store, extra_roots=library_roots)
    strm_root = ""
    cloud_roots: list[str] = []
    try:
        cc = core_config.load_core_config(store)
        strm_root = str(cc.local_strm_root or "").strip().rstrip("/")
        cloud_roots = [str(r or "").strip().rstrip("/") for r in (cc.u115_library_roots or ()) if str(r or "").strip()]
    except Exception:
        pass

    active_paths: set[str] = set()
    active_inodes: set[tuple[int, int]] = set()
    ledger_by_strm: dict[str, dict[str, Any]] = {}
    ledger_by_size: dict[int, list[dict[str, Any]]] = {}
    with store.read() as db:
        for r in db.execute(
            """
            SELECT pf.local_src_path, pf.transfer_dest_path
            FROM pt_pipeline_files pf
            JOIN pt_pipeline_tasks pt ON pt.pipeline_id = pf.pipeline_id
            WHERE pt.state NOT IN ('TORRENT_CLEANED', 'DISMISSED', 'ARCHIVED')
            """
        ).fetchall():
            for p in (str(r["local_src_path"] or "").strip(), str(r["transfer_dest_path"] or "").strip()):
                if p:
                    active_paths.add(p)
                    ok, dev, ino, _nl, _sz = _inode_info(p)
                    if ok:
                        active_inodes.add((dev, ino))
        for r in db.execute(
            """
            SELECT tf.full_path FROM task_files tf
            JOIN torrent_tasks tt ON tt.id = tf.task_id
            WHERE tt.status NOT IN ('MISSING')
            """
        ).fetchall():
            p = str(r["full_path"] or "").strip()
            if p:
                active_paths.add(p)
                ok, dev, ino, _nl, _sz = _inode_info(p)
                if ok:
                    active_inodes.add((dev, ino))
        has_ledger = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if has_ledger:
            for r in db.execute(
                "SELECT title, year, cloud_path, strm_path, size, strm_status, pickcode FROM core_library_ledger"
            ).fetchall():
                rd = dict(r)
                sp = str(rd.get("strm_path") or "").strip()
                if sp:
                    ledger_by_strm[sp] = rd
                sz = int(rd.get("size") or 0)
                if sz > 0:
                    ledger_by_size.setdefault(sz, []).append(rd)

    orphan_videos: list[dict[str, Any]] = []
    sidecar_dirs: list[dict[str, Any]] = []
    visited = 0

    for root in roots:
        root_depth = len(root.parts)
        try:
            for directory, dirs, names in os.walk(root, followlinks=False):
                cur_dir = Path(directory)
                cur_depth = len(cur_dir.parts) - root_depth
                if cur_depth >= 6:
                    dirs[:] = []
                for fname in names:
                    visited += 1
                    if visited > 20000:
                        break
                    if PurePosixPath(fname).suffix.lower() not in VIDEO:
                        continue
                    full_p = os.path.join(directory, fname)
                    ok, dev, ino, nlink, fsz = _inode_info(full_p)
                    if not ok:
                        continue
                    if full_p in active_paths or (dev, ino) in active_inodes:
                        continue
                    # 核验是否已在 115 账本且本地 .strm 存在可读
                    matched_cloud = ""
                    matched_strm = ""
                    safe = False
                    reason = "未在 115 账本与本地 STRM 中确认，已保护禁止删除"
                    rel = cur_dir.relative_to(root) / fname if cur_dir != root else Path(fname)
                    if strm_root:
                        cand_strm = str(Path(strm_root) / rel.with_suffix(".strm"))
                        lrow = ledger_by_strm.get(cand_strm)
                        if (
                            lrow is not None
                            and str(lrow.get("cloud_path") or "").strip()
                            and int(lrow.get("size") or 0) > 0
                            and int(lrow.get("size") or 0) == fsz
                            and _is_valid_strm_file(
                                cand_strm,
                                expected_pickcode=str(lrow.get("pickcode") or ""),
                                expected_cloud_path=str(lrow.get("cloud_path") or ""),
                            )
                        ):
                            matched_cloud = str(lrow["cloud_path"])
                            matched_strm = cand_strm
                            safe = True
                            reason = "115 账本（精确大小一致）与本地有效 STRM 均已确认存在，可安全清理"
                    if not safe and fsz in ledger_by_size:
                        tokens = _extract_clean_title_tokens(Path(fname).stem) or _extract_clean_title_tokens(cur_dir.name)
                        for lrow in ledger_by_size[fsz]:
                            l_strm = str(lrow.get("strm_path") or "").strip()
                            l_cloud = str(lrow.get("cloud_path") or "").strip()
                            l_title = str(lrow.get("title") or "").lower().replace("·", "")
                            if (
                                l_strm
                                and l_cloud
                                and _is_valid_strm_file(
                                    l_strm,
                                    expected_pickcode=str(lrow.get("pickcode") or ""),
                                    expected_cloud_path=l_cloud,
                                )
                                and (not tokens or any(t in l_title for t in tokens))
                            ):
                                matched_cloud = l_cloud
                                matched_strm = l_strm
                                safe = True
                                reason = "115 账本精确大小匹配且本地有效 STRM 存在，可安全清理"
                                break
                    orphan_videos.append({
                        "path": full_p,
                        "name": fname,
                        "folder": str(cur_dir),
                        "size": fsz,
                        "nlink": nlink,
                        "safe_to_clean": safe,
                        "cloud_path": matched_cloud,
                        "strm_path": matched_strm,
                        "reason": reason,
                    })
                # 检查是否为无视频文件的纯刮削附件目录（仅检查非根、非分类目录）
                if cur_dir != root and cur_dir.name not in _PROTECTED_CATEGORY_NAMES:
                    try:
                        all_files = [p for p in cur_dir.rglob("*") if p.is_file()]
                    except OSError:
                        continue
                    if all_files and all(
                        p.suffix.lower() not in _MEDIA_SUFFIXES and _is_scrape_sidecar_file(p)
                        for p in all_files
                    ):
                        # 避免重复列出已被父级纯刮削目录包含的子目录
                        if not any(cur_dir.is_relative_to(Path(sd["path"])) for sd in sidecar_dirs):
                            total_sz = sum(int(p.stat().st_size) for p in all_files if p.exists())
                            sidecar_dirs.append({
                                "path": str(cur_dir),
                                "name": cur_dir.name,
                                "file_count": len(all_files),
                                "size": total_sz,
                                "sample_files": [p.name for p in all_files[:4]],
                            })
                            dirs[:] = []
        except OSError:
            continue

    orphan_videos.sort(key=lambda x: (not x["safe_to_clean"], -int(x["size"]), x["name"]))
    sidecar_dirs.sort(key=lambda x: (-int(x["size"]), x["name"]))
    safe_videos = [v for v in orphan_videos if v["safe_to_clean"]]
    return {
        "scanned_roots": [str(r) for r in roots],
        "orphan_videos": orphan_videos,
        "sidecar_dirs": sidecar_dirs,
        "safe_video_count": len(safe_videos),
        "safe_video_bytes": sum(int(v["size"]) for v in safe_videos),
        "sidecar_dir_count": len(sidecar_dirs),
        "sidecar_bytes": sum(int(d["size"]) for d in sidecar_dirs),
        "real_115_writes": 0,
    }


def clean_orphan_library_residuals(
    store,
    *,
    video_paths: list[str] | None = None,
    dir_paths: list[str] | None = None,
    dry_run: bool = True,
    confirmed: bool = False,
    library_roots: list[str] | tuple[str, ...] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """受控清理已核验 115+STRM 的存量孤立视频与无视频空刮削目录（必须人工确认，记录审计日志）。"""
    is_live = (dry_run is False)
    if is_live and not confirmed:
        raise PermissionError("真实清理整理目录存量残留必须经过人工二次确认")
    stamp = int(time() * 1000) if now is None else int(now)
    scan = scan_orphan_library_residuals(store, library_roots=library_roots)
    safe_video_map = {v["path"]: v for v in scan["orphan_videos"] if v["safe_to_clean"]}
    sidecar_dir_map = {d["path"]: d for d in scan["sidecar_dirs"]}

    deleted_paths: list[str] = []
    skipped: list[str] = []
    scraped_folders: set[str] = set()
    logical_bytes = 0
    freed_bytes = 0
    cleaned_count = 0

    for raw_v in (video_paths or []):
        vp = str(raw_v or "").strip()
        meta = safe_video_map.get(vp)
        if meta is None:
            skipped.append(f"已保护跳过（未通过 115+STRM 核验或为活跃任务）：{vp}")
            continue
        ok, _d, _i, nlink, fsz = _inode_info(vp)
        if not ok:
            continue
        logical_bytes += fsz
        if nlink <= 1:
            freed_bytes += fsz
        deleted_paths.append(vp)
        scraped_folders.add(str(Path(vp).parent))
        if is_live:
            os.unlink(vp)
        cleaned_count += 1

    for raw_d in (dir_paths or []):
        dp = str(raw_d or "").strip()
        if dp not in sidecar_dir_map:
            skipped.append(f"已保护跳过（非纯刮削空目录）：{dp}")
            continue
        scraped_folders.add(dp)
        cleaned_count += 1

    if scraped_folders:
        f_paths, f_log, f_freed = _remove_scraped_folders(
            scraped_folders,
            dry_run=not is_live,
            ignored_files=set(deleted_paths) if not is_live else None,
        )
        deleted_paths.extend(f_paths)
        logical_bytes += f_log
        freed_bytes += f_freed

    run_id = f"orphan-{uuid.uuid4().hex[:10]}"
    if is_live or deleted_paths:
        detail = [{
            "pipeline_id": run_id,
            "title": f"整理目录存量残留清理（{cleaned_count} 项）",
            "action": "cleaned" if is_live else "dry_run_eligible",
            "paths": deleted_paths,
            "reasons": skipped,
            "verify_result": "已通过 115+STRM 复核并清理残留视频与刮削目录" if is_live else "Dry-Run 模拟预览",
            "logical_bytes": logical_bytes,
            "freed_bytes": freed_bytes,
        }]
        with store.write() as db:
            db.execute(
                """
                INSERT INTO pt_cleanup_runs(
                    run_id, phase, mode, status, eligible_count, cleaned_count,
                    blocked_count, logical_bytes, freed_bytes, detail_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id, "orphan_residuals", "live" if is_live else "dry_run",
                    "completed", cleaned_count, cleaned_count if is_live else 0,
                    len(skipped), logical_bytes, freed_bytes,
                    json.dumps(detail, ensure_ascii=False), stamp,
                ),
            )
    return {
        "run_id": run_id,
        "mode": "live" if is_live else "dry_run",
        "cleaned_count": cleaned_count,
        "skipped_count": len(skipped),
        "skipped": skipped,
        "deleted_paths": deleted_paths,
        "logical_bytes": logical_bytes,
        "freed_bytes": freed_bytes,
        "real_115_writes": 0,
    }
