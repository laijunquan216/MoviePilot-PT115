"""PT 自动化 Phase P4：豆瓣/高分片单池、去重与磁盘/并发/队列/PT预算背压调度器。"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
from time import time
from typing import Any, Callable
import uuid

from . import core_config, pt_pipeline


INFLIGHT_ACTIVE_STATES = ("SUBSCRIBED", "DOWNLOADING", "UPLOADING", "VERIFYING")
TERMINAL_OR_CLEANED_STATES = ("VERIFIED", "LOCAL_CLEANED", "SEEDING", "TORRENT_CLEANED", "DISMISSED", "ARCHIVED")


class SubscriptionCheckUnavailable(RuntimeError):
    """MoviePilot 订阅去重查询不可用，必须阻断提交而不能按未订阅处理。"""


def _parse_media_identity(raw_tmdb_id: str, douban_id: str = "") -> tuple[str, str] | None:
    """解析并规范化受支持的 TMDB/Douban 媒体身份。"""
    raw = str(raw_tmdb_id or "").strip()
    if raw:
        match = re.fullmatch(r"(?:tmdb:)?(\d+)", raw, flags=re.IGNORECASE)
        if match:
            return "themoviedb", str(int(match.group(1)))
        match = re.fullmatch(r"douban:(\d+)", raw, flags=re.IGNORECASE)
        if match:
            return "douban", str(int(match.group(1)))
        return None
    raw_douban = str(douban_id or "").strip()
    match = re.fullmatch(r"(?:douban:)?(\d+)", raw_douban, flags=re.IGNORECASE)
    if match:
        return "douban", str(int(match.group(1)))
    return None


def _canonical_media_id(raw_tmdb_id: str, douban_id: str = "") -> str | None:
    parsed = _parse_media_identity(raw_tmdb_id, douban_id)
    if parsed is None:
        return None
    source, media_id = parsed
    return media_id if source == "themoviedb" else f"douban:{media_id}"


def _normalize_media_type(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if val in ("tv", "series", "电视剧", "剧集", "动漫", "综艺"):
        return "tv"
    return "movie"


def _ledger_has_work(db, media_type: str, tmdb_id: str) -> bool:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
    ).fetchone()
    if not exists:
        return False
    row = db.execute(
        "SELECT 1 FROM core_library_ledger WHERE media_type=? AND tmdb_id=? LIMIT 1",
        (media_type, str(tmdb_id)),
    ).fetchone()
    return row is not None


def _default_subscribe_checker(media_type: str, tmdb_id: str) -> bool:
    """兼容 MP 3.3.0/3.3.2 V3 SubscribeOper(media_source, media_id) 与历史签名。"""
    parsed = _parse_media_identity(tmdb_id)
    if parsed is None:
        raise ValueError("无法解析媒体 ID，拒绝调用 MoviePilot 订阅查询")
    source, ident = parsed
    try:
        from app.db.oper.subscribe import SubscribeOper  # type: ignore
        oper = SubscribeOper()
        mtype = "电视剧" if media_type == "tv" else "电影"
        if hasattr(oper, "exists"):
            try:
                return bool(oper.exists(media_source=source, media_id=ident, mtype=mtype))
            except TypeError:
                pass
        if hasattr(oper, "list_by_media_identity"):
            try:
                return bool(oper.list_by_media_identity(media_source=source, media_id=ident))
            except TypeError:
                pass
        # 严格 fail-closed：未成功调用到任何订阅去重接口时不得返回 False 放行重复订阅
        raise SubscriptionCheckUnavailable("MoviePilot SubscribeOper 去重接口签名不兼容或不可用")
    except (ValueError, SubscriptionCheckUnavailable):
        raise
    except Exception as exc:
        raise SubscriptionCheckUnavailable(str(exc) or exc.__class__.__name__) from exc


def _default_subscribe_adder(item: dict[str, Any]) -> tuple[int | None, str]:
    """兼容 MP 3.3.0/3.3.2 V3 SubscribeChain.add(media_source, media_id) 真实签名。"""
    try:
        from app.chain.subscribe import SubscribeChain  # type: ignore
        from app.schemas.types import MediaSource, MediaType  # type: ignore

        mtype = MediaType.TV if item.get("media_type") == "tv" else MediaType.MOVIE
        raw_id = str(item.get("tmdb_id") or "").strip()
        douban_id = str(item.get("douban_id") or "").strip()
        parsed = _parse_media_identity(raw_id, douban_id)
        if parsed is None:
            return None, "无法解析媒体 ID，已阻止提交 MoviePilot 订阅"
        source, media_id = parsed
        if source == "douban":
            media_source = MediaSource.Douban
        else:
            media_source = MediaSource.TheMovieDb

        sub_id, msg = SubscribeChain().add(
            title=str(item.get("title") or ""),
            year=str(item.get("year") or ""),
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            exist_ok=True,
        )
        return (int(sub_id) if sub_id else None), str(msg or "")
    except Exception as exc:
        return None, f"调用 MoviePilot SubscribeChain 失败: {exc}"


def _default_douban_fetcher(source: str, page: int = 1, count: int = 25) -> list[dict[str, Any]]:
    """复用 MoviePilot 原生 RecommendChain / DoubanChain 拉取豆瓣 Top250 或高分片单。"""
    raw_items: list[Any] = []
    # 豆瓣接口通常单页最多返回 25 条。原先调用方也固定传 25，导致 Top250 永远只进队列一页。
    # 这里按页拉取并合并，最多保留请求的数量，避免依赖接口是否接受 count=250。
    page_size = 25
    requested = max(1, min(250, int(count or page_size)))
    pages = max(1, (requested + page_size - 1) // page_size)
    for current_page in range(max(1, int(page or 1)), max(1, int(page or 1)) + pages):
        page_items: list[Any] = []
        try:
            from app.chain.recommend import RecommendChain  # type: ignore

            rc = RecommendChain()
            if source == "douban_top250" and hasattr(rc, "douban_movie_top250"):
                page_items = rc.douban_movie_top250(page=current_page, count=page_size) or []
            elif source == "douban_tv_hot" and hasattr(rc, "douban_tv_weekly_chinese"):
                page_items = rc.douban_tv_weekly_chinese(page=current_page, count=page_size) or []
            elif hasattr(rc, "douban_movie_hot"):
                page_items = rc.douban_movie_hot(page=current_page, count=page_size) or []
        except Exception:
            page_items = []

        if not page_items and source == "douban_top250":
            try:
                from app.chain.douban import DoubanChain  # type: ignore
                dc = DoubanChain()
                if hasattr(dc, "movie_top250"):
                    page_items = dc.movie_top250(page=current_page, count=page_size) or []
            except Exception:
                page_items = []
        raw_items.extend(page_items)
        if len(raw_items) >= requested:
            break

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw_items[:requested]:
        if isinstance(entry, dict):
            msrc = str(entry.get("media_source") or entry.get("source") or "").lower()
            mid = str(entry.get("media_id") or "").strip()
            tmdb = str(entry.get("tmdb_id") or entry.get("tmdbid") or (mid if "tmdb" in msrc or "themoviedb" in msrc else "")).strip()
            douban = str(entry.get("douban_id") or entry.get("doubanid") or (mid if "douban" in msrc else "") or entry.get("id") or "").strip()
            title = str(entry.get("title") or entry.get("name") or "").strip()
            year = entry.get("year")
            rating = entry.get("vote_average") or entry.get("rating")
            mtype = _normalize_media_type(str(entry.get("type") or entry.get("media_type") or ("tv" if "tv" in source else "movie")))
        else:
            tmdb = str(getattr(entry, "tmdb_id", "") or "").strip()
            douban = str(getattr(entry, "douban_id", "") or getattr(entry, "media_id", "") or "").strip()
            title = str(getattr(entry, "title", "") or "").strip()
            year = getattr(entry, "year", None)
            rating = getattr(entry, "vote_average", None)
            mtype = _normalize_media_type(str(getattr(entry, "type", "") or ("tv" if "tv" in source else "movie")))
        ident = tmdb or (f"douban:{douban}" if douban else "")
        if not ident or not title:
            continue
        if ident in seen:
            continue
        seen.add(ident)
        out.append({
            "source": source,
            "media_type": mtype,
            "tmdb_id": ident,
            "douban_id": douban,
            "title": title,
            "year": int(year) if str(year or "").isdigit() else None,
            "rating": float(rating) if rating is not None else None,
        })
    return out


def _existing_ancestor(path_str: str) -> str:
    """向上查找存在的目录（若只剩下根目录 '/' 则返回空串，避免误把容器根分区当媒体盘）。"""
    clean = str(path_str or "").strip()
    if not clean:
        return ""
    p = Path(clean)
    for cand in (p, *p.parents):
        s = str(cand)
        if s == "/":
            break
        if cand.exists():
            return s
    return ""


def _resolve_disk_probe_path(store) -> str:
    """优先检测 qB 下载目录 / MP 媒体目录 / STRM 目录所在真实存储卷，避免误测容器根分区 /。"""
    candidates: list[str] = []
    # 1. qB 种子实际 save_path
    try:
        with store.read() as db:
            rows = db.execute(
                """
                SELECT save_path, COUNT(*) AS cnt FROM pt_pipeline_tasks
                WHERE save_path<>'' GROUP BY save_path ORDER BY cnt DESC LIMIT 5
                """
            ).fetchall()
            for r in rows:
                candidates.append(str(r["save_path"] or ""))
    except Exception:
        pass

    # 2. MP DirectoryHelper 配置的下载目录与媒体库目录
    try:
        from app.helper.directory import DirectoryHelper  # type: ignore
        dirs = DirectoryHelper().get_dirs() or []
        for d in dirs:
            for attr in ("download_path", "library_path"):
                val = getattr(d, attr, None)
                if val:
                    candidates.append(str(val))
    except Exception:
        pass

    # 3. 插件配置的本地 STRM 目录
    try:
        cfg = core_config.load_core_config(store)
        if getattr(cfg, "local_strm_root", ""):
            candidates.append(str(cfg.local_strm_root))
    except Exception:
        pass

    for raw in candidates:
        found = _existing_ancestor(raw)
        if found:
            return found

    # 4. 常见 NAS 挂载点（仅当与容器根分区不同设备或存在目录时选用）
    try:
        root_dev = os.stat("/").st_dev
    except OSError:
        root_dev = None
    for mount in ("/media", "/downloads", "/网盘", "/vol1", "/data"):
        if os.path.isdir(mount):
            try:
                if root_dev is None or os.stat(mount).st_dev != root_dev:
                    return mount
            except OSError:
                continue
    return "/"


def _default_disk_free_info(store) -> tuple[float, str]:
    probe_path = _resolve_disk_probe_path(store)
    try:
        usage = shutil.disk_usage(probe_path)
        return round(usage.free / (1024 ** 3), 2), probe_path
    except OSError:
        return 0.0, probe_path


def _default_disk_free_gb(store) -> float:
    gb, _ = _default_disk_free_info(store)
    return gb


def import_batch_items(
    store,
    *,
    source: str = "manual",
    items: list[dict[str, Any]] | None = None,
    page: int = 1,
    count: int = 25,
    douban_fetcher: Callable[[str, int, int], list[dict[str, Any]]] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """导入豆瓣片单或手动 TMDB 列表，并自动对照 core_library_ledger 与 MoviePilot 订阅去重。"""
    stamp = int(time() * 1000) if now is None else int(now)
    src = str(source or "manual").strip()
    if items is not None:
        raw_list = list(items)
    else:
        fetcher = douban_fetcher or _default_douban_fetcher
        raw_list = fetcher(src, page, count)

    checker = subscribe_checker or _default_subscribe_checker
    imported = 0
    skipped_lib = 0
    skipped_sub = 0
    duplicates = 0

    with store.write() as db:
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            mtype = _normalize_media_type(str(item.get("media_type") or item.get("type") or "movie"))
            douban_id = str(item.get("douban_id") or "").strip()
            raw_tmdb_id = str(item.get("tmdb_id") or item.get("tmdbid") or "").strip()
            tmdb_id = _canonical_media_id(raw_tmdb_id, douban_id) or ""
            title = str(item.get("title") or "").strip() or f"TMDB-{tmdb_id}"
            if not tmdb_id:
                continue
            year_raw = item.get("year")
            year = int(year_raw) if str(year_raw or "").isdigit() else None
            rating_raw = item.get("rating")
            rating = float(rating_raw) if rating_raw is not None and str(rating_raw).strip() != "" else None
            priority = int(item.get("priority") or (100 + idx))

            existing = db.execute(
                "SELECT id FROM pt_batch_queue WHERE media_type=? AND tmdb_id=?",
                (mtype, tmdb_id),
            ).fetchone()
            if existing is not None:
                duplicates += 1
                continue

            status = "QUEUED"
            skip_reason = ""
            if _ledger_has_work(db, mtype, tmdb_id):
                status = "SKIPPED"
                skip_reason = "已在 115 资源库账本中"
                skipped_lib += 1
            elif checker(mtype, tmdb_id):
                status = "SKIPPED"
                skip_reason = "已在 MoviePilot 订阅列表中"
                skipped_sub += 1
            else:
                imported += 1

            db.execute(
                """
                INSERT INTO pt_batch_queue(
                    source, media_type, tmdb_id, douban_id, title, year, rating,
                    priority, status, skip_reason, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(item.get("source") or src), mtype, tmdb_id, douban_id,
                    title, year, rating, priority, status, skip_reason, stamp, stamp,
                ),
            )

    return {
        "source": src,
        "total_received": len(raw_list),
        "imported": imported,
        "skipped_in_library": skipped_lib,
        "skipped_subscribed": skipped_sub,
        "duplicates": duplicates,
        "real_115_writes": 0,
    }


def get_backpressure_status(
    store,
    config: pt_pipeline.PtAutomationConfig | None = None,
    *,
    disk_free_fn: Callable[[], float] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """计算磁盘剩余保护、并发下载、在途任务与月度 PT 预算四项背压水位。"""
    cfg = config or pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    month_cutoff = stamp - 30 * 86400 * 1000

    if disk_free_fn is not None:
        free_gb = float(disk_free_fn())
        disk_monitor_path = "custom"
    else:
        free_gb, disk_monitor_path = _default_disk_free_info(store)
    with store.read() as db:
        active_dl = int(
            db.execute(
                "SELECT COUNT(*) FROM pt_pipeline_tasks WHERE state='DOWNLOADING'"
            ).fetchone()[0]
        )
        # 在途任务与统一状态机对齐：计入活跃在途状态，排除已核验/已清理/保种终态
        inflight = int(
            db.execute(
                """
                SELECT COUNT(*) FROM pt_pipeline_tasks
                WHERE state IN ('SUBSCRIBED', 'DOWNLOADING', 'UPLOADING', 'VERIFYING')
                   OR (state IN ('DOWNLOADED', 'TRANSFERRED') AND seeding_time_sec < 3600)
                """
            ).fetchone()[0]
        )
        # 按任务首次下载/创建时间统计近 30 天 PT 消耗，避免保种刷新 updated_at 导致月度预算永不衰减
        monthly_bytes = int(
            db.execute(
                """
                SELECT COALESCE(SUM(pt.estimated_pt_bytes), 0)
                FROM pt_pipeline_tasks pt
                LEFT JOIN torrent_tasks tt ON tt.id = pt.torrent_task_id
                WHERE COALESCE(tt.added_at, pt.created_at) >= ?
                """,
                (month_cutoff,),
            ).fetchone()[0]
        )
        queued_cnt = int(
            db.execute("SELECT COUNT(*) FROM pt_batch_queue WHERE status='QUEUED'").fetchone()[0]
        )

    monthly_gb = round(monthly_bytes / (1024 ** 3), 2)
    disk_ok = free_gb >= float(cfg.min_free_disk_gb)
    concurrency_ok = active_dl < int(cfg.max_concurrent_downloads)
    inflight_ok = inflight < int(cfg.max_inflight_tasks)
    budget_limit = float(cfg.pt_monthly_budget_gb)
    budget_ok = (budget_limit <= 0) or (monthly_gb < budget_limit)

    block_reasons: list[str] = []
    if not disk_ok:
        block_reasons.append(f"磁盘剩余 {free_gb:.1f}GB 低于保护阈值 {cfg.min_free_disk_gb:.1f}GB")
    if not concurrency_ok:
        block_reasons.append(f"并发下载 {active_dl} 已达上限 {cfg.max_concurrent_downloads}")
    if not inflight_ok:
        block_reasons.append(f"在途任务 {inflight} 已达上限 {cfg.max_inflight_tasks}")
    if not budget_ok:
        block_reasons.append(f"近30天 PT 消耗 {monthly_gb:.1f}GB 已达月度预算 {budget_limit:.1f}GB")

    return {
        "schedule_enabled": cfg.schedule_enabled,
        "schedule_paused": cfg.schedule_paused,
        "disk_free_gb": free_gb,
        "disk_monitor_path": disk_monitor_path,
        "min_free_disk_gb": float(cfg.min_free_disk_gb),
        "disk_ok": disk_ok,
        "active_downloads": active_dl,
        "max_concurrent_downloads": int(cfg.max_concurrent_downloads),
        "concurrency_ok": concurrency_ok,
        "inflight_tasks": inflight,
        "max_inflight_tasks": int(cfg.max_inflight_tasks),
        "inflight_ok": inflight_ok,
        "monthly_pt_usage_gb": monthly_gb,
        "pt_monthly_budget_gb": budget_limit,
        "budget_ok": budget_ok,
        "queued_count": queued_cnt,
        "can_submit": len(block_reasons) == 0,
        "block_reasons": block_reasons,
    }


def run_scheduler_tick(
    store,
    *,
    disk_free_fn: Callable[[], float] | None = None,
    subscribe_checker: Callable[[str, str], bool] | None = None,
    subscribe_adder: Callable[[dict[str, Any]], tuple[int | None, str]] | None = None,
    alert_fn: Callable[[str, str], None] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """执行一轮背压感知的分批订阅调度（默认关闭/暂停，开启后按水位安全提交）。"""
    cfg = pt_pipeline.load_pt_config(store)
    stamp = int(time() * 1000) if now is None else int(now)
    bp = get_backpressure_status(store, cfg, disk_free_fn=disk_free_fn, now=stamp)

    if not cfg.schedule_enabled or cfg.schedule_paused:
        return {
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "blocked": True,
            "reasons": ["自动调度未开启或已暂停"],
            "backpressure": bp,
            "items": [],
            "real_115_writes": 0,
        }

    if not bp["can_submit"]:
        if alert_fn is not None and (not bp["disk_ok"] or not bp["budget_ok"]):
            alert_fn("PT115 自动调度触发背压保护", "；".join(bp["block_reasons"]))
        return {
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "blocked": True,
            "reasons": bp["block_reasons"],
            "backpressure": bp,
            "items": [],
            "real_115_writes": 0,
        }

    slots = min(
        int(cfg.batch_submit_size),
        max(0, int(cfg.max_concurrent_downloads) - int(bp["active_downloads"])),
        max(0, int(cfg.max_inflight_tasks) - int(bp["inflight_tasks"])),
    )
    if slots <= 0:
        return {
            "submitted": 0, "skipped": 0, "failed": 0, "blocked": True,
            "reasons": ["无可用调度配额"], "backpressure": bp, "items": [], "real_115_writes": 0,
        }

    # 只恢复已经过期的短租约。恢复后仍必须重新执行去重检查。
    with store.write() as db:
        db.execute(
            """
            UPDATE pt_batch_queue
            SET status='QUEUED', claim_token='', claim_until=0, claim_error='', updated_at=?
            WHERE status='CLAIMED' AND claim_until>0 AND claim_until<=?
            """,
            (stamp, stamp),
        )

    with store.read() as db:
        candidates = [
            dict(r)
            for r in db.execute(
                """
                SELECT * FROM pt_batch_queue
                WHERE status='QUEUED'
                ORDER BY priority ASC, id ASC
                LIMIT ?
                """,
                (slots * 2,),
            ).fetchall()
        ]

    checker = subscribe_checker or _default_subscribe_checker
    adder = subscribe_adder or _default_subscribe_adder
    submitted = 0
    skipped = 0
    failed = 0
    results: list[dict[str, Any]] = []

    for item in candidates:
        if submitted >= slots:
            break
        claim_token = uuid.uuid4().hex
        claim_until = stamp + 5 * 60 * 1000
        with store.write() as db:
            claimed = db.execute(
                """
                UPDATE pt_batch_queue
                SET status='CLAIMED', claim_token=?, claim_until=?, claim_error='', updated_at=?
                WHERE id=? AND status='QUEUED'
                """,
                (claim_token, claim_until, stamp, item["id"]),
            ).rowcount
        if claimed != 1:
            continue
        with store.read() as db:
            in_lib = _ledger_has_work(db, item["media_type"], item["tmdb_id"])
        try:
            subscribed = checker(item["media_type"], item["tmdb_id"])
        except ValueError as exc:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='FAILED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error=?, updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (str(exc)[:300], str(exc)[:300], stamp, item["id"], claim_token),
                )
            failed += 1
            results.append({"id": item["id"], "title": item["title"], "status": "FAILED", "reason": str(exc)})
            continue
        except Exception as exc:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='QUEUED', claim_token='', claim_until=0,
                        claim_error=?, updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (f"MoviePilot 去重查询失败: {type(exc).__name__}", stamp, item["id"], claim_token),
                )
            return {
                "submitted": submitted,
                "skipped": skipped,
                "failed": failed,
                "blocked": True,
                "reasons": [f"MoviePilot 去重查询失败: {type(exc).__name__}"],
                "backpressure": bp,
                "items": results,
                "real_115_writes": 0,
            }
        if in_lib or subscribed:
            reason = "已在 115 资源库账本中" if in_lib else "已在 MoviePilot 订阅列表中"
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='SKIPPED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (reason, stamp, item["id"], claim_token),
                )
            skipped += 1
            results.append({"id": item["id"], "title": item["title"], "status": "SKIPPED", "reason": reason})
            continue

        sub_id, msg = adder(item)
        if sub_id is not None:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='SUBMITTED', subscribe_id=?, submitted_at=?, skip_reason='',
                        claim_token='', claim_until=0, claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (sub_id, stamp, stamp, item["id"], claim_token),
                )
            submitted += 1
            results.append({"id": item["id"], "title": item["title"], "status": "SUBMITTED", "subscribe_id": sub_id})
        else:
            with store.write() as db:
                db.execute(
                    """
                    UPDATE pt_batch_queue
                    SET status='FAILED', skip_reason=?, claim_token='', claim_until=0,
                        claim_error='', updated_at=?
                    WHERE id=? AND claim_token=?
                    """,
                    (msg[:300] or "提交订阅失败", stamp, item["id"], claim_token),
                )
            failed += 1
            results.append({"id": item["id"], "title": item["title"], "status": "FAILED", "reason": msg})
            if alert_fn is not None:
                alert_fn("PT115 片单提交订阅失败", f"{item['title']}: {msg}")

    return {
        "submitted": submitted,
        "skipped": skipped,
        "failed": failed,
        "blocked": False,
        "reasons": [],
        "backpressure": get_backpressure_status(store, cfg, disk_free_fn=disk_free_fn, now=stamp),
        "items": results,
        "real_115_writes": 0,
    }


def toggle_scheduler(store, *, enabled: bool | None = None, paused: bool | None = None) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if enabled is not None:
        patch["schedule_enabled"] = bool(enabled)
    if paused is not None:
        patch["schedule_paused"] = bool(paused)
    saved = pt_pipeline.save_pt_config(store, patch)
    return {
        "schedule_enabled": saved.schedule_enabled,
        "schedule_paused": saved.schedule_paused,
        "real_115_writes": 0,
    }


def list_batch_queue(
    store,
    *,
    status: str = "",
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    with store.read() as db:
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM pt_batch_queue ORDER BY priority ASC, id DESC"
            ).fetchall()
        ]
    counts: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "QUEUED")
        counts[st] = counts.get(st, 0) + 1
    st_filter = str(status or "").strip().upper()
    filtered = [r for r in rows if not st_filter or str(r.get("status") or "").upper() == st_filter]
    total = len(filtered)
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    start = (page - 1) * page_size
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "status_counts": counts,
        "items": filtered[start:start + page_size],
        "backpressure": get_backpressure_status(store),
        "real_115_writes": 0,
    }


def remove_batch_item(store, item_id: int) -> dict[str, Any]:
    with store.write() as db:
        cur = db.execute("DELETE FROM pt_batch_queue WHERE id=?", (int(item_id),))
        removed = cur.rowcount
    return {"removed": removed > 0, "id": int(item_id), "real_115_writes": 0}
