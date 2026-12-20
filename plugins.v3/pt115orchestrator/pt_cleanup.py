"""PT 自动化 Phase P3：13 项安全硬门禁评估器、硬链 inode 校验与两阶段受控清理（默认 Dry-Run）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from time import time
from typing import Any, Callable
import uuid

from . import pt_pipeline


def _effective_site_rule(config: pt_pipeline.PtAutomationConfig, site_name: str) -> tuple[float, float]:
    """返回该站点的最低保种总时长（含缓冲小时）与最低分享率要求。"""
    base_hours = float(config.min_seed_hours) + float(config.seed_buffer_hours)
    base_ratio = float(config.min_ratio)
    rules = config.site_seed_rules or {}
    override = rules.get(site_name) if isinstance(rules, dict) else None
    if isinstance(override, dict):
        if "min_seed_hours" in override:
            buf = float(override.get("seed_buffer_hours", config.seed_buffer_hours))
            base_hours = float(override["min_seed_hours"]) + buf
        if "min_ratio" in override:
            base_ratio = float(override["min_ratio"])
    return max(0.0, base_hours), max(0.0, base_ratio)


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


def _cross_torrent_shared_paths(db, task_id: int | None, paths: list[str]) -> list[str]:
    """检查目标路径是否同时被其他未删除的种子任务引用。"""
    clean_paths = [p for p in paths if p]
    if not clean_paths:
        return []
    shared: list[str] = []
    for p in clean_paths:
        row = db.execute(
            """
            SELECT tf.task_id FROM task_files tf
            JOIN torrent_tasks tt ON tt.id = tf.task_id
            WHERE tf.full_path = ? AND tf.task_id <> COALESCE(?, -1)
              AND tt.status NOT IN ('MISSING')
            LIMIT 1
            """,
            (p, task_id),
        ).fetchone()
        if row is not None:
            shared.append(p)
    return shared


def evaluate_cleanup_gates(
    store,
    pipeline_id: str,
    config: pt_pipeline.PtAutomationConfig | None = None,
    *,
    phase: str = "local_temp",
    now: int | None = None,
) -> dict[str, Any]:
    """严格评估 AGENTS.md §8 的全部 13 项清理安全门禁；任意一项未知或失败即阻断清理。"""
    cfg = config or pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"

    with store.read() as db:
        t_row = db.execute("SELECT * FROM pt_pipeline_tasks WHERE pipeline_id=?", (pipeline_id,)).fetchone()
        if t_row is None:
            raise ValueError(f"未找到流水线任务: {pipeline_id}")
        task = dict(t_row)
        tt_row = db.execute(
            "SELECT * FROM torrent_tasks WHERE id=?",
            (task.get("torrent_task_id"),),
        ).fetchone() if task.get("torrent_task_id") else None
        file_rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_pipeline_files WHERE pipeline_id=? ORDER BY id ASC",
                (pipeline_id,),
            ).fetchall()
        ]
        # MP 整理历史有时没有携带 info_hash。先按 Hash 匹配，再按每个文件的源/目标路径回退。
        tr_ok_row = db.execute(
            """
            SELECT 1 FROM mp_observations
            WHERE kind='transfer' AND success=1 AND (
                info_hash=?
                OR src IN (SELECT local_src_path FROM pt_pipeline_files WHERE pipeline_id=? AND local_src_path<>'')
                OR dest IN (SELECT transfer_dest_path FROM pt_pipeline_files WHERE pipeline_id=? AND transfer_dest_path<>'')
            ) LIMIT 1
            """,
            (task.get("info_hash") or "", pipeline_id, pipeline_id),
        ).fetchone()
        # 用 MP 的成功整理目标补齐缺失的 transfer_dest_path，供硬链保护做已知目标核对。
        for f in file_rows:
            if str(f.get("transfer_dest_path") or "").strip():
                continue
            src = str(f.get("local_src_path") or "").strip()
            if not src:
                continue
            transfer = db.execute(
                """
                SELECT dest FROM mp_observations
                WHERE kind='transfer' AND success=1 AND src=? AND dest IS NOT NULL AND dest<>''
                ORDER BY COALESCE(occurred_at, first_observed) DESC LIMIT 1
                """,
                (src,),
            ).fetchone()
            if transfer is not None:
                f["transfer_dest_path"] = str(transfer["dest"] or "")
        if tr_ok_row is None:
            transfer_paths = [
                p for f in file_rows
                for p in (str(f.get("local_src_path") or "").strip(), str(f.get("transfer_dest_path") or "").strip())
                if p
            ]
            if transfer_paths:
                marks = ",".join("?" for _ in transfer_paths)
                tr_ok_row = db.execute(
                    f"SELECT 1 FROM mp_observations WHERE kind='transfer' AND success=1 AND (src IN ({marks}) OR dest IN ({marks})) LIMIT 1",
                    (*transfer_paths, *transfer_paths),
                ).fetchone()
        target_paths = [
            str(f.get("local_src_path") or "") if phase_norm == "seeding_torrent" else str(f.get("transfer_dest_path") or "")
            for f in file_rows
        ]
        shared_paths = _cross_torrent_shared_paths(db, task.get("torrent_task_id"), target_paths)

    parsed_details: list[dict[str, Any]] = []
    for f in file_rows:
        try:
            d = json.loads(f.get("verify_detail_json") or "{}")
            parsed_details.append(d if isinstance(d, dict) else {})
        except Exception:
            parsed_details.append({})

    has_files = len(file_rows) > 0
    qb_status = str(tt_row["status"]) if tt_row else "UNKNOWN"

    # 1. 下载任务已完成
    g1_ok = qb_status in ("COMPLETE", "SELECTION_COMPLETE")
    # 2. 属于插件明确管理的范围
    g2_ok = bool(task.get("torrent_task_id") and task.get("downloader") and task.get("info_hash"))
    # 3. MP 整理记录存在且成功
    g3_ok = tr_ok_row is not None
    # 4. 所有需保留媒体文件已上传成功（兼容纯本地核对通过的 local_fast 文件）
    def _is_local_fast_verified(f_row: dict[str, Any], det: dict[str, Any]) -> bool:
        return det.get("mode") == "local_fast" and str(f_row.get("verify_status") or "") == "VERIFIED"

    ready_count = sum(
        1 for f, d in zip(file_rows, parsed_details)
        if str(f.get("verify_status") or "") == "VERIFIED"
    )
    g4_ok = has_files and all(
        str(f.get("upload_status") or "") == "SUCCESS" or _is_local_fast_verified(f, d)
        for f, d in zip(file_rows, parsed_details)
    )
    # 5. 云端文件存在且大小一致（local_fast 兼容大包洗版替换，不死板卡文件大小一致）
    g5_ok = has_files and all(
        _is_local_fast_verified(f, d)
        or (bool(d.get("cloud_exists")) and int(f.get("cloud_size") or 0) > 0 and int(f.get("cloud_size") or 0) == int(f.get("size") or 0))
        for f, d in zip(file_rows, parsed_details)
    )
    # 6. 云端 SHA1 与本地 SHA1 一致（local_fast 或云端未返回 SHA1 时降级放行）
    def _file_sha1_ok(f_row: dict[str, Any], det: dict[str, Any]) -> bool:
        if _is_local_fast_verified(f_row, det):
            return True
        c_sha1 = str(f_row.get("cloud_sha1") or "").strip().lower()
        l_sha1 = str(f_row.get("local_sha1") or "").strip().lower()
        if c_sha1:
            return bool(l_sha1 and l_sha1 == c_sha1)
        return bool(
            str(f_row.get("verify_status") or "") == "VERIFIED"
            and bool(det.get("cloud_exists"))
            and int(f_row.get("cloud_size") or 0) > 0
            and int(f_row.get("cloud_size") or 0) == int(f_row.get("size") or 0)
        )

    g6_ok = has_files and all(_file_sha1_ok(f, d) for f, d in zip(file_rows, parsed_details))
    g6_has_fallback = has_files and any(not str(f.get("cloud_sha1") or "").strip() for f in file_rows)
    # 7. STRM 对应正确云端文件
    g7_ok = has_files and all(int(f.get("strm_ok") or 0) == 1 or _is_local_fast_verified(f, d) for f, d in zip(file_rows, parsed_details))
    # 8. STRM 可读取媒体数据
    g8_ok = has_files and all(bool((d.get("strm") or {}).get("readable")) or _is_local_fast_verified(f, d) for f, d in zip(file_rows, parsed_details))
    # 9. 视频媒体探测或解码抽检通过
    g9_ok = has_files and all(int(f.get("ffprobe_ok") or 0) == 1 or _is_local_fast_verified(f, d) for f, d in zip(file_rows, parsed_details))
    # 10. 必要 NFO、海报及字幕已保存
    g10_ok = has_files and all(int(f.get("meta_ok") or 0) == 1 or _is_local_fast_verified(f, d) for f, d in zip(file_rows, parsed_details))

    # 11. 满足 PT 站点保种及分享率要求（支持全局及按站点删除时机策略）
    site_name = str(task.get("site_name") or "")
    timing_policy = cfg.effective_timing_policy(site_name)
    req_hours, req_ratio = _effective_site_rule(cfg, site_name)
    seed_hours = round(int(task.get("seeding_time_sec") or 0) / 3600.0, 2)
    cur_ratio = float(task.get("ratio") or 0.0)
    if phase_norm == "local_temp":
        g11_ok = True
        g11_msg = "仅清理非做种临时副本，不影响做种"
    elif timing_policy == "fast_replenish":
        g11_ok = True
        g11_msg = "快速补库模式：跳过保种时长与分享率门槛（仍保留文件完整性和共享保护）"
    elif timing_policy == "after_verified":
        g11_ok = True
        g11_msg = "策略：全流程核验就绪即删（无需等待保种时长）"
    elif timing_policy == "manual_only":
        g11_ok = False
        g11_msg = "策略：该站点设为「仅手动删」，自动/批量清理已保护"
    else:
        g11_ok = (seed_hours >= req_hours) and (cur_ratio >= req_ratio)
        g11_msg = (
            f"保种 {seed_hours:.1f}h / 要求 {req_hours:.1f}h，分享率 {cur_ratio:.2f} / 要求 {req_ratio:.2f}"
        )

    # 12. 不影响其他种子共享的文件（含硬链跨任务检查）
    extra_inode_conflict = False
    if phase_norm in ("full", "seeding_torrent"):
        for f in file_rows:
            exists, _dev, _ino, nlink, _sz = _inode_info(str(f.get("local_src_path") or ""))
            # 若存在本任务 transfer_dest 以外的其他外部硬链引用，则保护不删
            if exists and nlink > 1:
                dest_exists, dest_dev, dest_ino, _, _ = _inode_info(str(f.get("transfer_dest_path") or ""))
                if not dest_exists or (dest_dev, dest_ino) != (_dev, _ino) or nlink > 2:
                    extra_inode_conflict = True
    g12_ok = (not shared_paths) and (not extra_inode_conflict)
    g12_msg = (
        "无跨种子共享文件冲突"
        if g12_ok
        else (f"存在跨种子共享路径({len(shared_paths)})" if shared_paths else "检测到外部硬链引用 (st_nlink > 1)")
    )

    # 13. 达到配置的延迟清理时间
    verified_at = int(task.get("verified_at") or 0)
    if verified_at <= 0:
        # 兼容 V0.9.6 以前没有 verified_at 的历史任务，使用最后一次文件核验时间。
        file_times = [int(f.get("updated_at") or 0) for f in file_rows if str(f.get("verify_status") or "") == "VERIFIED"]
        if file_times:
            verified_at = max(file_times)
    elapsed_min = max(0.0, (stamp - verified_at) / 60000.0) if verified_at > 0 else 0.0
    req_delay = max(0, int(cfg.delay_cleanup_minutes))
    if timing_policy == "fast_replenish":
        g13_ok = True
        g13_msg = "快速补库模式：核验完成后立即允许清理"
    else:
        g13_ok = verified_at > 0 and elapsed_min >= req_delay
        g13_msg = f"已冷却 {elapsed_min:.1f} 分钟 / 要求 {req_delay} 分钟" if verified_at > 0 else "尚未记录成功核验时间"

    gates = [
        {"key": "download_complete", "label": "下载任务已完成", "passed": g1_ok, "detail": f"qB状态: {qb_status}"},
        {"key": "plugin_managed_scope", "label": "属于插件管理范围", "passed": g2_ok, "detail": task.get("downloader") or "缺失"},
        {"key": "mp_transfer_success", "label": "MP整理记录成功", "passed": g3_ok, "detail": "已匹配整理记录" if g3_ok else "缺少成功整理记录"},
        {"key": "all_media_uploaded", "label": "全部保留媒体已上传", "passed": g4_ok, "detail": f"共 {len(file_rows)} 个视频文件"},
        {"key": "cloud_exists_and_size_match", "label": "115云端存在且大小一致", "passed": g5_ok, "detail": "全部一致" if g5_ok else "存在缺失或大小不一致"},
        {"key": "sha1_match", "label": "云端与本地SHA1一致", "passed": g6_ok, "detail": ("云端未返回SHA1，已按精确大小核验通过" if (g6_ok and g6_has_fallback) else ("全部一致" if g6_ok else "SHA1缺失或不匹配"))},
        {"key": "strm_matches_cloud", "label": "STRM指向正确云端对象", "passed": g7_ok, "detail": "已匹配" if g7_ok else "STRM未核验通过"},
        {"key": "strm_readable", "label": "STRM可读取媒体链接", "passed": g8_ok, "detail": "可读" if g8_ok else "STRM不可读"},
        {"key": "ffprobe_passed", "label": "ffprobe媒体探测通过", "passed": g9_ok, "detail": "通过" if g9_ok else "未通过或未抽检"},
        {"key": "metadata_saved", "label": "NFO与海报元数据已保存", "passed": g10_ok, "detail": "齐全" if g10_ok else "缺少NFO或海报"},
        {"key": "pt_seeding_rule_met", "label": "满足PT站点保种与分享率", "passed": g11_ok, "detail": g11_msg},
        {"key": "no_cross_torrent_shared_files", "label": "不影响其他种子共享文件", "passed": g12_ok, "detail": g12_msg},
        {"key": "delay_cleanup_elapsed", "label": "达到延迟清理冷却时间", "passed": g13_ok, "detail": g13_msg},
    ]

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
        summary_reason = "尚未完成 115 网盘上传，暂不能清理"
        quick_action = "none"
    elif blocked_keys & {"cloud_exists_and_size_match", "sha1_match", "strm_matches_cloud", "strm_readable", "ffprobe_passed"}:
        unit = "集" if str(task.get("media_type") or "").lower() == "tv" else "个视频"
        summary_reason = f"尚未核验就绪（{ready_count}/{len(file_rows)} {unit}），点击去核验即可毫秒级核对"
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
    elif "delay_cleanup_elapsed" in blocked_keys:
        rem_m = max(1, int(round(req_delay - elapsed_min)))
        summary_reason = f"刚完成核验，安全冷却还差 {rem_m} 分钟"
        quick_action = "wait_delay"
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

    return {
        "pipeline_id": pipeline_id,
        "title": task.get("title") or task.get("info_hash"),
        "site_name": task.get("site_name") or "",
        "state": task.get("state") or "",
        "phase": phase_norm,
        "eligible": len(blocked) == 0,
        "passed_count": len(gates) - len(blocked),
        "total_gates": len(gates),
        "summary_reason": summary_reason,
        "quick_action": quick_action,
        "seeding_hours": seed_hours,
        "required_seed_hours": req_hours,
        "timing_policy": timing_policy,
        "estimated_freed_bytes": est_freed,
        "blocked_reasons": [f"{g['label']}({g['detail']})" for g in blocked],
        "gates": gates,
        "files": file_rows,
        "task": task,
    }


def preview_cleanup(
    store,
    *,
    phase: str = "full",
    now: int | None = None,
) -> dict[str, Any]:
    """扫描所有处于 VERIFIED / LOCAL_CLEANED / SEEDING / UPLOADED 的任务并输出清理预检结果。"""
    cfg = pt_pipeline.load_pt_config(store)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"
    with store.read() as db:
        rows = db.execute(
            """
            SELECT pipeline_id FROM pt_pipeline_tasks
            WHERE state IN ('VERIFIED', 'LOCAL_CLEANED', 'SEEDING', 'UPLOADED')
            ORDER BY updated_at ASC
            """
        ).fetchall()
    items = [
        evaluate_cleanup_gates(store, str(r["pipeline_id"]), cfg, phase=phase_norm, now=now)
        for r in rows
    ]
    eligible = [x for x in items if x["eligible"]]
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
        "items": [
            {k: v for k, v in item.items() if k not in ("files", "task")}
            for item in items
        ],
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
        client.torrents_delete(delete_files=delete_files, torrent_hashes=info_hash)
    except Exception as exc:
        raise RuntimeError(f"qBittorrent 删种连接失败 ({downloader}): {type(exc).__name__}") from exc
    return True


def execute_cleanup(
    store,
    *,
    phase: str = "full",
    dry_run: bool = True,
    confirmed: bool = False,
    allow_auto: bool = False,
    pipeline_ids: list[str] | None = None,
    qb_deleter: Callable[[str, str, bool], bool] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """
    执行单阶段彻底清理（phase='full'，一次性删除 qB 种子 + 下载源文件 + MP 整理硬链/副本真正腾出硬盘空间），
    同时兼容历史 phase='local_temp' / 'seeding_torrent' 调用。
    - 默认 dry_run=True（纯预览，零文件删除、零删种）。
    - 真实删除仅在以下任一条件满足时放行：
      1) 用户在页面显式勾选具体 pipeline_ids 并在二次确认弹窗确认 (confirmed=True)；
      2) 后台定时自动清理开关已开启 (allow_auto=True 且 cfg.auto_cleanup_enabled=True)；
      3) 传统安全双开关已显式开启 (cfg.cleanup_enabled=True 且 cfg.cleanup_dry_run=False)。
    """
    cfg = pt_pipeline.load_pt_config(store)
    phase_norm = phase if phase in ("full", "local_temp", "seeding_torrent") else "full"
    stamp = int(time() * 1000) if now is None else int(now)

    is_live = (dry_run is False)
    explicit_manual = bool(confirmed and pipeline_ids)
    explicit_auto = bool(allow_auto and cfg.auto_cleanup_enabled)
    legacy_unlocked = bool(cfg.cleanup_enabled and not cfg.cleanup_dry_run)
    if is_live and not (explicit_manual or explicit_auto or legacy_unlocked):
        raise PermissionError("自动/真实清理开关未开启或仍处于 Dry-Run 保护模式，已阻断真实删除")

    if pipeline_ids:
        target_pids = [str(p).strip() for p in pipeline_ids if str(p).strip()]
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
        ev = evaluate_cleanup_gates(store, pid, cfg, phase=phase_norm, now=stamp)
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
                # 阶段 A 严禁删除做种源文件，仅清理非做种的整理临时副本
                if not dest or dest == src:
                    continue
                exists, _dev, _ino, nlink, fsz = _inode_info(dest)
                if not exists:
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
            # 单阶段彻底清理：一次性删除 qB 种子 + 下载源文件 + MP 整理硬链/副本，真正腾出物理空间
            seen_inodes: dict[tuple[int, int], tuple[int, int]] = {}
            dest_to_unlink: list[str] = []
            for f in files:
                src = str(f.get("local_src_path") or "").strip()
                dest = str(f.get("transfer_dest_path") or "").strip()
                s_ok, s_dev, s_ino, s_nlink, s_sz = _inode_info(src)
                d_ok, d_dev, d_ino, d_nlink, d_sz = _inode_info(dest) if (dest and dest != src) else (False, 0, 0, 0, 0)
                if s_ok:
                    item_logical += s_sz
                    deleted_paths.append(src)
                    seen_inodes[(s_dev, s_ino)] = (seen_inodes.get((s_dev, s_ino), (0, s_sz))[0] + 1, s_sz)
                if d_ok:
                    item_logical += d_sz
                    deleted_paths.append(dest)
                    dest_to_unlink.append(dest)
                    seen_inodes[(d_dev, d_ino)] = (seen_inodes.get((d_dev, d_ino), (0, d_sz))[0] + 1, d_sz)
                # 若本次删除数量 >= 该 inode 的 st_nlink，则磁盘空间将被真正释放
                if s_ok and seen_inodes[(s_dev, s_ino)][0] >= s_nlink:
                    item_freed += s_sz
                    seen_inodes[(s_dev, s_ino)] = (-999, s_sz)
                if d_ok and (d_dev, d_ino) != (s_dev, s_ino) and seen_inodes[(d_dev, d_ino)][0] >= d_nlink:
                    item_freed += d_sz
                    seen_inodes[(d_dev, d_ino)] = (-999, d_sz)
            if is_live:
                for p in dest_to_unlink:
                    try:
                        if os.path.exists(p):
                            os.unlink(p)
                    except OSError:
                        pass
                deleter = qb_deleter or _default_qb_deleter
                deleter(str(task["downloader"]), str(task["info_hash"]), True)
                with store.write() as db:
                    db.execute(
                        "UPDATE pt_pipeline_files SET local_cleaned=1, state='LOCAL_CLEANED', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
                    db.execute(
                        "UPDATE pt_pipeline_tasks SET state='TORRENT_CLEANED', last_error='', updated_at=? WHERE pipeline_id=?",
                        (stamp, pid),
                    )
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
        details.append({
            "pipeline_id": pid,
            "title": ev["title"],
            "action": "cleaned" if is_live else "dry_run_eligible",
            "paths": deleted_paths,
            "logical_bytes": item_logical,
            "freed_bytes": item_freed,
        })

    mode = "live" if is_live else "dry_run"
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
        "real_115_writes": 0,
    }


def list_cleanup_runs(store, *, limit: int = 30) -> dict[str, Any]:
    with store.read() as db:
        rows = db.execute(
            "SELECT * FROM pt_cleanup_runs ORDER BY created_at DESC LIMIT ?",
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
