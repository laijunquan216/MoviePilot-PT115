"""PT 自动化 Phase P2：后台分块本地 SHA1、115 云端一致性、STRM 核验、限速 ffprobe 抽检与账本回写。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from time import sleep, time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import core_config, core_executor, core_ledger, core_mp_adapter, core_probe
from .cloud_provider import configured_storages

SHA1_CHUNK_BYTES = 4 * 1024 * 1024
DEFAULT_VERIFY_THROTTLE_SECONDS = 2.5
_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".sup", ".vtt", ".sub", ".idx"})
_RATE_LIMIT_MARKERS = ("403", "429", "forbidden", "限流", "风控", "too many requests", "频繁", "access denied")
_YEAR_DIR_RE = re.compile(r"\(\d{4}\)|（\d{4}）|\b(?:19|20)\d{2}\b")


def _is_rate_limit_text(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(m in low for m in _RATE_LIMIT_MARKERS)


def _derive_categories_from_cloud_path(cloud_path: str, library_roots: list[str], title: str = "") -> tuple[str, str]:
    """严格按真实目录层级推导 (top_category, category)，绝不把带年份的作品目录误当二级分类。"""
    cpath = str(cloud_path or "").strip()
    if not cpath:
        return "", ""
    rel = ""
    for lr in library_roots or []:
        root = str(lr or "").strip().rstrip("/")
        if root and (cpath == root or cpath.startswith(root + "/")):
            rel = cpath[len(root):].lstrip("/")
            break
    if not rel:
        rel = cpath.lstrip("/")
    parts = [p for p in PurePosixPath(rel).parts[:-1] if p and p != "/"]
    if not parts:
        return "", ""
    top_cat = parts[0]
    sub_cat = ""
    if len(parts) >= 3:
        candidate = parts[1]
        clean_title = str(title or "").strip().lower()
        if not _YEAR_DIR_RE.search(candidate) and (not clean_title or candidate.lower() != clean_title):
            sub_cat = candidate
    return top_cat, sub_cat


def compute_file_sha1(path: str | Path, *, chunk_size: int = SHA1_CHUNK_BYTES) -> str | None:
    """分块计算本地文件 SHA1（小写 40 位十六进制），避免大文件占用过多内存。"""
    p = Path(str(path or ""))
    if not str(path or "").strip() or not p.is_file():
        return None
    digest = hashlib.sha1()
    try:
        with p.open("rb") as fh:
            while True:
                buf = fh.read(chunk_size)
                if not buf:
                    break
                digest.update(buf)
        return digest.hexdigest().lower()
    except OSError:
        return None


def derive_strm_path(cloud_path: str, library_roots: list[str], strm_root: str) -> str:
    """按 115 资源库根目录与本地 STRM 输出目录映射推导出对应的 .strm 路径。"""
    cpath = str(cloud_path or "").strip()
    sroot = str(strm_root or "").strip().rstrip("/")
    if not cpath or not sroot:
        return ""
    for lroot in library_roots or []:
        lr = str(lroot or "").strip().rstrip("/")
        if lr and (cpath == lr or cpath.startswith(lr + "/")):
            rel = cpath[len(lr):].lstrip("/")
            rel_posix = PurePosixPath(rel).with_suffix(".strm")
            return f"{sroot}/{rel_posix.as_posix()}"
    return ""


def verify_strm_file(
    strm_path: str | Path,
    *,
    expected_pickcode: str = "",
    expected_cloud_path: str = "",
) -> dict[str, Any]:
    """核验本地 .strm 文件存在、非空且指向预期 115 云端对象。"""
    sp = Path(str(strm_path or ""))
    if not str(strm_path or "").strip() or not sp.is_file():
        return {"exists": False, "readable": False, "matches_cloud": False, "url": "", "reason": "STRM 文件不存在"}
    try:
        raw = sp.read_bytes()[:4096]
        text = raw.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        return {"exists": True, "readable": False, "matches_cloud": False, "url": "", "reason": f"STRM 不可读: {exc}"}
    if not text:
        return {"exists": True, "readable": False, "matches_cloud": False, "url": "", "reason": "STRM 内容为空"}

    first_line = text.splitlines()[0].strip()
    matches = False
    reason = "ok"
    if expected_pickcode:
        try:
            qs = parse_qs(urlsplit(first_line).query)
            pc_vals = qs.get("pickcode") or qs.get("pick_code") or []
            if any(v.strip() == expected_pickcode for v in pc_vals) or expected_pickcode in first_line:
                matches = True
            else:
                reason = f"STRM pickcode 与云端不一致 (预期 {expected_pickcode})"
        except Exception:
            if expected_pickcode in first_line:
                matches = True
            else:
                reason = "STRM URL 解析失败且未匹配 pickcode"
    elif expected_cloud_path:
        fname = PurePosixPath(expected_cloud_path).name
        if expected_cloud_path in first_line or (fname and fname in first_line):
            matches = True
        else:
            reason = "STRM 路径与预期云端文件不匹配"
    else:
        matches = first_line.startswith(("http://", "https://", "/"))
        if not matches:
            reason = "STRM 内容不是有效路径或链接"

    return {
        "exists": True,
        "readable": True,
        "matches_cloud": matches,
        "url": first_line,
        "reason": reason if not matches else "ok",
    }


def check_companion_metadata(strm_path: str | Path) -> dict[str, Any]:
    """核查 .strm 同目录是否已保存必要 NFO、海报与字幕元数据。"""
    sp = Path(str(strm_path or ""))
    if not str(strm_path or "").strip() or not sp.parent.is_dir():
        return {"nfo": False, "poster": False, "subtitles": [], "ok": False}
    parent = sp.parent
    stem = sp.stem
    nfo = any(
        (parent / name).is_file()
        for name in (f"{stem}.nfo", "movie.nfo", "tvshow.nfo")
    )
    poster = any(
        (parent / name).is_file()
        for name in ("poster.jpg", "poster.png", "folder.jpg", f"{stem}-poster.jpg", f"{stem}-poster.png")
    )
    subs: list[str] = []
    try:
        for child in parent.iterdir():
            if child.is_file() and child.suffix.lower() in _SUB_EXTS:
                if child.name.startswith(stem) or len(subs) < 10:
                    subs.append(child.name)
    except OSError:
        pass
    return {
        "nfo": nfo,
        "poster": poster,
        "subtitles": subs[:10],
        "ok": bool(nfo and poster),
    }


def _default_cloud_lookup(store, cloud_path: str, *, storage_id: str = "") -> dict[str, Any] | None:
    """优先查 SQLite cloud_objects 索引，再回退 MP StorageChain（兼容 storage-UUID 与 u115）。"""
    cpath = str(cloud_path or "").strip()
    if not cpath:
        return None
    # 1. 尝试从 cloud_objects 索引读取
    try:
        with store.read() as db:
            row = db.execute(
                """
                SELECT object_id, provider_id, path, size, sha1, pickcode
                FROM cloud_objects
                WHERE path=? AND kind='file'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (cpath,),
            ).fetchone()
            if row:
                return {
                    "exists": True,
                    "file_id": str(row["provider_id"] or row["object_id"] or ""),
                    "pickcode": str(row["pickcode"] or ""),
                    "size": int(row["size"] or 0),
                    "sha1": str(row["sha1"] or "").lower(),
                    "path": str(row["path"] or cpath),
                }
    except Exception:
        pass

    # 2. 回退 MP StorageChain 实时只读查询（优先解析 core_config.u115_storage 的真实 storage-UUID）
    try:
        sid = core_ledger._resolve_u115_storage_id(storage_id) if storage_id else ""
        if not sid:
            storages = configured_storages()
            sid = str(storages[0]["id"]) if storages else "u115"
        from app.chain.storage import StorageChain  # type: ignore

        sc = StorageChain()
        item = None
        if hasattr(sc, "get_file_item_strict"):
            item = sc.get_file_item_strict(sid, Path(cpath))
        elif hasattr(sc, "get_file_item"):
            item = sc.get_file_item(sid, Path(cpath))
        if item is None:
            return {"exists": False, "file_id": "", "pickcode": "", "size": 0, "sha1": "", "path": cpath}
        return {
            "exists": True,
            "file_id": str(getattr(item, "fileid", "") or ""),
            "pickcode": str(getattr(item, "pickcode", "") or ""),
            "size": int(getattr(item, "size", 0) or 0),
            "sha1": str(getattr(item, "sha1", "") or "").lower(),
            "path": str(getattr(item, "path", cpath) or cpath),
        }
    except Exception as exc:
        if _is_rate_limit_text(str(exc)):
            raise RuntimeError(f"115 触发风控/限流已熔断: {exc}") from exc
        return None


def _default_ffprobe_runner(url: str, *, fallback_302_url: str = "") -> dict[str, Any]:
    headers = {"User-Agent": core_probe.DEFAULT_PROBE_USER_AGENT}
    candidates = [u for u in (url, fallback_302_url) if u]
    last_err = ""
    for target in candidates:
        try:
            raw = core_probe.run_ffprobe_on_url(target, headers=headers)
            parsed = core_probe.parse_ffprobe_json(raw)
            if parsed.get("resolution") or parsed.get("video_codec"):
                return {"ok": True, "parsed": parsed}
            last_err = "ffprobe 未解析出视频流"
        except Exception as exc:
            last_err = str(exc)
            if _is_rate_limit_text(last_err):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {last_err}") from exc
    return {"ok": False, "parsed": {}, "reason": last_err or "ffprobe 探测失败"}


def verify_pipeline_file(
    store,
    file_row: dict[str, Any],
    *,
    library_roots: list[str] | None = None,
    strm_root: str = "",
    storage_id: str = "",
    p115_helper_url: str = "",
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = True,
) -> dict[str, Any]:
    """对单个视频文件执行完整校验：本地 SHA1 -> 115 云端存在/大小/SHA1 -> STRM -> ffprobe -> 元数据。"""
    local_candidate = str(file_row.get("transfer_dest_path") or "").strip() or str(file_row.get("local_src_path") or "").strip()
    local_src = str(file_row.get("local_src_path") or "").strip()
    local_path = local_candidate if (local_candidate and Path(local_candidate).is_file()) else (
        local_src if (local_src and Path(local_src).is_file()) else local_candidate
    )

    local_sha1 = str(file_row.get("local_sha1") or "").strip().lower()
    if not local_sha1 and local_path:
        local_sha1 = compute_file_sha1(local_path) or ""

    expected_size = int(file_row.get("size") or 0)
    if expected_size <= 0 and local_path and Path(local_path).is_file():
        try:
            expected_size = Path(local_path).stat().st_size
        except OSError:
            pass

    cloud_path = str(file_row.get("cloud_path") or "").strip()
    cloud_info: dict[str, Any] | None = None
    if cloud_path:
        if cloud_lookup is not None:
            cloud_info = cloud_lookup(cloud_path)
        else:
            cloud_info = _default_cloud_lookup(store, cloud_path, storage_id=storage_id)

    cloud_exists = bool(cloud_info and cloud_info.get("exists"))
    cloud_file_id = str((cloud_info or {}).get("file_id") or file_row.get("cloud_fileid") or file_row.get("cloud_file_id") or "")
    cloud_pickcode = str((cloud_info or {}).get("pickcode") or file_row.get("cloud_pickcode") or "")
    cloud_size = int((cloud_info or {}).get("size") or file_row.get("cloud_size") or 0)
    cloud_sha1 = str((cloud_info or {}).get("sha1") or file_row.get("cloud_sha1") or "").strip().lower()

    size_ok = bool(cloud_exists and expected_size > 0 and cloud_size == expected_size)
    # 当 MP StorageChain 未返回云端 SHA1 时不再死锁，降级为「云端存在 + 精确大小一致」；有云端 SHA1 时仍严格比对
    if cloud_exists and cloud_sha1:
        sha1_ok = bool(local_sha1 and local_sha1 == cloud_sha1)
        sha1_mode = "strict_sha1"
        sha1_note = "云端与本地 SHA1 一致" if sha1_ok else ("本地 SHA1 不可用" if not local_sha1 else "SHA1 校验不匹配")
    elif cloud_exists and size_ok:
        sha1_ok = True
        sha1_mode = "size_fallback"
        sha1_note = "云端未返回 SHA1，已降级采用云端存在 + 精确大小一致核验"
    else:
        sha1_ok = False
        sha1_mode = "unavailable"
        sha1_note = "云端文件不存在或大小不一致"

    strm_path = str(file_row.get("strm_path") or "").strip()
    if not strm_path and cloud_path and strm_root:
        strm_path = derive_strm_path(cloud_path, library_roots or [], strm_root)

    strm_res = verify_strm_file(
        strm_path,
        expected_pickcode=cloud_pickcode,
        expected_cloud_path=cloud_path,
    ) if strm_path else {"exists": False, "readable": False, "matches_cloud": False, "url": "", "reason": "未配置或未定位到 STRM 路径"}

    meta_res = check_companion_metadata(strm_path) if strm_path else {"nfo": False, "poster": False, "subtitles": [], "ok": False}

    ffprobe_res: dict[str, Any] = {"checked": False, "ok": False, "reason": "未执行"}
    if not enable_ffprobe:
        ffprobe_res = {"checked": False, "ok": True, "reason": "已跳过 ffprobe 抽检"}
    elif strm_res.get("readable") and strm_res.get("url"):
        fallback_302 = ""
        if cloud_pickcode and p115_helper_url:
            try:
                fallback_302 = core_executor.build_p115_strm_url(p115_helper_url, cloud_pickcode, PurePosixPath(cloud_path or "video.mkv").name)
            except Exception:
                fallback_302 = ""
        try:
            if ffprobe_runner is not None:
                probe_out = ffprobe_runner(strm_res["url"])
            else:
                probe_out = _default_ffprobe_runner(strm_res["url"], fallback_302_url=fallback_302)
            ffprobe_res = {
                "checked": True,
                "ok": bool(probe_out.get("ok")),
                "parsed": probe_out.get("parsed") or {},
                "reason": "ok" if probe_out.get("ok") else str(probe_out.get("reason") or "媒体流探测未通过"),
            }
            if not ffprobe_res["ok"] and _is_rate_limit_text(ffprobe_res["reason"]):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {ffprobe_res['reason']}")
        except RuntimeError:
            raise
        except Exception as exc:
            if _is_rate_limit_text(str(exc)):
                raise RuntimeError(f"115 直链探测触发风控/限流已熔断: {exc}") from exc
            ffprobe_res = {"checked": True, "ok": False, "reason": f"ffprobe 探测异常: {exc}"}
    else:
        ffprobe_res = {"checked": False, "ok": False, "reason": "STRM 不可读，无法执行 ffprobe"}

    reasons: list[str] = []
    if not cloud_path:
        reasons.append("缺少 115 云端目标路径")
    elif cloud_info is None:
        reasons.append("115 云端查询暂不可用")
    elif not cloud_exists:
        reasons.append("115 云端文件不存在")
    else:
        if not size_ok:
            reasons.append(f"文件大小不一致(本地 {expected_size} vs 云端 {cloud_size})")
        if cloud_sha1:
            if not local_sha1:
                reasons.append("本地 SHA1 不可用")
            elif not sha1_ok:
                reasons.append("SHA1 校验不匹配")
    if not strm_res.get("exists"):
        reasons.append(strm_res.get("reason") or "STRM 不存在")
    elif not strm_res.get("matches_cloud"):
        reasons.append(strm_res.get("reason") or "STRM 与云端对象不匹配")
    if enable_ffprobe and not ffprobe_res.get("ok"):
        reasons.append(ffprobe_res.get("reason") or "ffprobe 探测未通过")

    if not reasons:
        verify_status = "VERIFIED"
    elif (
        (cloud_info is not None and not cloud_exists)
        or (cloud_exists and expected_size > 0 and cloud_size > 0 and cloud_size != expected_size)
        or (local_sha1 and cloud_sha1 and local_sha1 != cloud_sha1)
        or (strm_res.get("exists") and not strm_res.get("matches_cloud"))
        or (ffprobe_res.get("checked") and not ffprobe_res.get("ok"))
    ):
        verify_status = "FAILED"
    else:
        verify_status = "PENDING"

    return {
        "verify_status": verify_status,
        "local_sha1": local_sha1,
        "cloud_file_id": cloud_file_id,
        "cloud_pickcode": cloud_pickcode,
        "cloud_size": cloud_size,
        "cloud_sha1": cloud_sha1,
        "strm_path": strm_path,
        "reasons": reasons,
        "detail": {
            "cloud_exists": cloud_exists,
            "size_ok": size_ok,
            "sha1_ok": sha1_ok,
            "sha1_mode": sha1_mode,
            "sha1_note": sha1_note,
            "strm": strm_res,
            "ffprobe": ffprobe_res,
            "metadata": meta_res,
            "reasons": reasons,
        },
    }


def _sync_verified_task_to_ledger(
    store,
    task: dict[str, Any],
    verified_files: list[dict[str, Any]],
    *,
    now: int,
) -> int:
    """校验通过后自动写入 core_library_ledger，完整填充分类/原始名/档位，绝不污染资源库清单。"""
    work_key = str(task.get("work_key") or "").strip()
    media_type = str(task.get("media_type") or "").strip()
    tmdb_id = str(task.get("tmdb_id") or "").strip()
    if not work_key or not tmdb_id:
        return 0

    core_cfg = core_config.load_core_config(store)
    library_roots = list(getattr(core_cfg, "u115_library_roots", None) or [])
    rule_group = str(getattr(core_cfg, "priority_rule_group", "") or getattr(core_cfg, "rule_group", "") or "")
    adapter = core_mp_adapter.MPNativeAdapter()

    best_by_work: dict[str, dict[str, Any]] = {}
    for idx, f in enumerate(verified_files):
        cloud_path = str(f.get("cloud_path") or "").strip()
        if not cloud_path:
            continue
        wk = work_key if len(verified_files) == 1 else f"{work_key}:f{idx + 1}"
        orig_name = PurePosixPath(str(f.get("local_src_path") or cloud_path)).name
        top_cat, sub_cat = _derive_categories_from_cloud_path(cloud_path, library_roots, str(task.get("title") or ""))

        prio_rank = 0
        prio_label = "未命中"
        pri_order = 0
        if rule_group:
            try:
                ev = core_ledger._evaluate_priority_with_compat(
                    adapter,
                    orig_name or PurePosixPath(cloud_path).name,
                    rule_group,
                    media_type=media_type or "movie",
                    category=sub_cat or top_cat,
                )
                if isinstance(ev, dict):
                    prio_rank = int(ev.get("rank") or 0)
                    prio_label = str(ev.get("label") or "未命中")
                    pri_order = int(ev.get("pri_order") or 0)
            except Exception:
                pass

        best_by_work[wk] = {
            "work_key": wk,
            "media_type": media_type or "movie",
            "tmdb_id": tmdb_id,
            "title": str(task.get("title") or ""),
            "year": str(task.get("year") or ""),
            "season": None,
            "episode": None,
            "object_id": str(f.get("cloud_file_id") or f.get("cloud_fileid") or ""),
            "provider_id": str(f.get("cloud_file_id") or f.get("cloud_fileid") or ""),
            "pickcode": str(f.get("cloud_pickcode") or ""),
            "sha1": str(f.get("cloud_sha1") or f.get("local_sha1") or ""),
            "size": int(f.get("cloud_size") or f.get("size") or 0),
            "cloud_path": cloud_path,
            "rule_group": rule_group,
            "priority_rank": prio_rank,
            "priority_label": prio_label,
            "pri_order": pri_order,
            "strm_path": str(f.get("strm_path") or ""),
            "strm_status": "valid" if f.get("strm_path") else "missing",
            "top_category": top_cat,
            "category": sub_cat,
            "poster_url": "",
            "original_name": orig_name,
            "updated_at": now,
        }
    if not best_by_work:
        return 0
    core_ledger.persist_library_ledger_entries(
        store,
        best_by_work,
        unrecognized=0,
        rule_group=rule_group,
        prune_missing=False,
    )
    return len(best_by_work)


def verify_pipeline_task(
    store,
    pipeline_id: str,
    *,
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = True,
    sync_ledger: bool = True,
    throttle_seconds: float = DEFAULT_VERIFY_THROTTLE_SECONDS,
    sleep_fn: Callable[[float], None] = sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event=None,
    now: int | None = None,
) -> dict[str, Any]:
    """按文件逐项串行限速校验整条 PT 流水线任务，遇 115 风控/403/429 立即熔断停止。"""
    pid = str(pipeline_id or "").strip()
    if not pid:
        raise ValueError("缺少 pipeline_id")
    stamp = int(time() * 1000) if now is None else int(now)

    core_cfg = core_config.load_core_config(store)
    library_roots = list(getattr(core_cfg, "u115_library_roots", None) or [])
    strm_root = str(core_cfg.local_strm_root or "")
    storage_id = str(getattr(core_cfg, "u115_storage", "") or "")
    p115_helper_url = str(getattr(core_cfg, "p115_helper_url", "") or "")

    with store.read() as db:
        task_row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pid,)).fetchone()
        if task_row is None:
            raise ValueError(f"未找到流水线任务: {pid}")
        task = dict(task_row)
        file_rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? ORDER BY id ASC",
                (pid,),
            ).fetchall()
        ]

    if not file_rows:
        return {
            "pipeline_id": pid,
            "state": task["state"],
            "verified_files": 0,
            "total_files": 0,
            "ledger_synced": 0,
            "circuit_broken": False,
            "reasons": ["任务暂无可校验的视频文件"],
            "real_115_writes": 0,
        }

    results: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    circuit_broken = False
    circuit_reason = ""
    delay = max(0.0, float(throttle_seconds or 0.0))

    for idx, f in enumerate(file_rows):
        if cancel_event is not None and cancel_event.is_set():
            break
        if idx > 0 and delay > 0:
            sleep_fn(delay)
        if on_progress is not None:
            on_progress({
                "processed_files": idx,
                "total_files": len(file_rows),
                "current_path": str(f.get("cloud_path") or f.get("local_src_path") or ""),
                "message": f"正在串行校验 {idx + 1}/{len(file_rows)}：{PurePosixPath(str(f.get('cloud_path') or f.get('file_key'))).name}",
            })
        try:
            vr = verify_pipeline_file(
                store,
                f,
                library_roots=library_roots,
                strm_root=strm_root,
                storage_id=storage_id,
                p115_helper_url=p115_helper_url,
                cloud_lookup=cloud_lookup,
                ffprobe_runner=ffprobe_runner,
                enable_ffprobe=enable_ffprobe,
            )
            results.append((int(f["id"]), f, vr))
        except RuntimeError as exc:
            if _is_rate_limit_text(str(exc)):
                circuit_broken = True
                circuit_reason = str(exc)
                break
            raise

    statuses = [vr["verify_status"] for _, _, vr in results]
    all_verified = (not circuit_broken) and len(results) == len(file_rows) and bool(statuses) and all(st == "VERIFIED" for st in statuses)
    any_failed = any(st == "FAILED" for st in statuses)

    if circuit_broken:
        next_task_state = str(task["state"])
        task_error = circuit_reason
    elif all_verified:
        next_task_state = "VERIFIED"
        task_error = ""
    elif any_failed:
        next_task_state = "FAILED"
        failed_reasons = [
            r for _, _, vr in results if vr["verify_status"] == "FAILED" for r in vr["reasons"]
        ]
        task_error = "；".join(dict.fromkeys(failed_reasons))[:500] or "文件完整性校验失败"
    else:
        next_task_state = str(task["state"])
        task_error = ""

    updated_files: list[dict[str, Any]] = []
    with store.write() as db:
        for fid, orig, vr in results:
            f_state = (
                "VERIFIED" if vr["verify_status"] == "VERIFIED"
                else ("FAILED" if vr["verify_status"] == "FAILED" else str(orig.get("state") or "UPLOADED"))
            )
            db.execute(
                """
                UPDATE pt_pipeline_files
                SET local_sha1=?, cloud_fileid=?, cloud_pickcode=?, cloud_size=?,
                    cloud_sha1=?, strm_path=?, verify_status=?, verify_detail_json=?,
                    strm_ok=?, ffprobe_ok=?, meta_ok=?, state=?, updated_at=?
                WHERE id=?
                """,
                (
                    vr["local_sha1"], vr["cloud_file_id"], vr["cloud_pickcode"], vr["cloud_size"],
                    vr["cloud_sha1"], vr["strm_path"], vr["verify_status"],
                    json.dumps(vr["detail"], ensure_ascii=False),
                    1 if vr["detail"]["strm"].get("matches_cloud") else 0,
                    1 if vr["detail"]["ffprobe"].get("ok") else 0,
                    1 if vr["detail"]["metadata"].get("ok") else 0,
                    f_state, stamp, fid,
                ),
            )
            merged = {**orig, **vr, "state": f_state}
            updated_files.append(merged)
        db.execute(
            """
            UPDATE pt_pipeline_tasks
            SET state=?, last_error=?, updated_at=?
            WHERE pipeline_id=?
            """,
            (next_task_state, task_error, stamp, pid),
        )

    ledger_synced = 0
    if all_verified and sync_ledger:
        ledger_synced = _sync_verified_task_to_ledger(store, task, updated_files, now=stamp)

    return {
        "pipeline_id": pid,
        "state": next_task_state,
        "verified_files": sum(1 for st in statuses if st == "VERIFIED"),
        "failed_files": sum(1 for st in statuses if st == "FAILED"),
        "total_files": len(file_rows),
        "processed_files": len(results),
        "ledger_synced": ledger_synced,
        "circuit_broken": circuit_broken,
        "last_error": task_error,
        "real_115_writes": 0,
    }


def verify_pending_tasks(
    store,
    *,
    limit: int = 10,
    cloud_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ffprobe_runner: Callable[[str], dict[str, Any]] | None = None,
    enable_ffprobe: bool = True,
    sync_ledger: bool = True,
    throttle_seconds: float = DEFAULT_VERIFY_THROTTLE_SECONDS,
    sleep_fn: Callable[[float], None] = sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event=None,
    now: int | None = None,
) -> dict[str, Any]:
    """批量串行限速校验处于 UPLOADED 状态（待核验）的流水线任务，遇风控自动熔断。"""
    with store.read() as db:
        rows = db.execute(
            """
            SELECT pipeline_id FROM pt_pipeline_tasks
            WHERE state='UPLOADED'
            ORDER BY updated_at ASC LIMIT ?
            """,
            (max(1, int(limit or 10)),),
        ).fetchall()
    pids = [str(r["pipeline_id"]) for r in rows]
    outcomes: list[dict[str, Any]] = []
    circuit_broken = False
    circuit_reason = ""
    delay = max(0.0, float(throttle_seconds or 0.0))

    for idx, pid in enumerate(pids):
        if cancel_event is not None and cancel_event.is_set():
            break
        if idx > 0 and delay > 0:
            sleep_fn(delay)
        if on_progress is not None:
            on_progress({
                "processed_files": idx,
                "total_files": len(pids),
                "message": f"正在批量串行校验任务 {idx + 1}/{len(pids)} ({pid})…",
            })
        out = verify_pipeline_task(
            store,
            pid,
            cloud_lookup=cloud_lookup,
            ffprobe_runner=ffprobe_runner,
            enable_ffprobe=enable_ffprobe,
            sync_ledger=sync_ledger,
            throttle_seconds=delay,
            sleep_fn=sleep_fn,
            cancel_event=cancel_event,
            now=now,
        )
        outcomes.append(out)
        if out.get("circuit_broken"):
            circuit_broken = True
            circuit_reason = str(out.get("last_error") or "115 触发风控/限流已自动熔断")
            break

    return {
        "checked": len(outcomes),
        "verified": sum(1 for o in outcomes if o["state"] == "VERIFIED"),
        "failed": sum(1 for o in outcomes if o["state"] == "FAILED"),
        "ledger_synced": sum(int(o.get("ledger_synced") or 0) for o in outcomes),
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
        "items": outcomes,
        "real_115_writes": 0,
    }
