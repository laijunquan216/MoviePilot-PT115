"""第三层按需手动媒体探测与批量安全探测（SQLite 永久缓存 + 串行限速 3.5s/个 + 115 限流/403 自动熔断）。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import threading
from time import monotonic, sleep, time
from typing import Any, Callable

from .core_config import CoreLoopConfig
from . import core_executor as _core_executor_mod
from .core_executor import build_p115_strm_url, enrich_screening_with_executions
from .core_jobs import get_latest_done_job, update_job_result
from .core_ledger import (
    _evaluate_priority_with_compat,
    _load_ledger_maps,
    _pick_library_root,
    _resolve_u115_storage_id,
    compute_screening_summary,
    detect_rule_group_exclusions,
    extract_resolution,
    normalize_keep_reason_code,
    resolution_label,
    screen_package_files,
)
from .core_mp_adapter import MPNativeAdapter

_FAKE_HDR_TAG_RE = re.compile(r"(?<![a-z0-9])(?:hdr10\+|hdr10plus|hdr10|hdr|hlg)(?![a-z0-9])", re.IGNORECASE)
_FAKE_RES_TAG_RE = re.compile(r"(?<![a-z0-9])(?:4320p|8k|2160p|4k|uhd|1080p|1080i|fhd|720p)(?![a-z0-9])", re.IGNORECASE)
_SPEC_DV_RE = re.compile(r"(?<![a-z0-9])(?:dv|dovi|dolby[ ._-]?vision)(?![a-z0-9])|杜比视界", re.IGNORECASE)
_SPEC_HDR_RE = re.compile(r"(?<![a-z0-9])(?:hdr10\+|hdr10plus|hdr10|hdr|hlg)(?![a-z0-9])", re.IGNORECASE)
_SPEC_CODEC_PATTERNS = (
    ("HEVC", re.compile(r"(?<![a-z0-9])(?:hevc|h\.?265|x265)(?![a-z0-9])", re.IGNORECASE)),
    ("H264", re.compile(r"(?<![a-z0-9])(?:avc|h\.?264|x264)(?![a-z0-9])", re.IGNORECASE)),
    ("AV1", re.compile(r"(?<![a-z0-9])av1(?![a-z0-9])", re.IGNORECASE)),
    ("MPEG2", re.compile(r"(?<![a-z0-9])mpeg2(?![a-z0-9])", re.IGNORECASE)),
)
_SPEC_SOURCE_PATTERNS = (
    ("REMUX", re.compile(r"(?<![a-z0-9])remux(?![a-z0-9])", re.IGNORECASE)),
    ("BLURAY", re.compile(r"(?<![a-z0-9])(?:blu[ ._-]?ray|bdrip|uhd[ ._-]?blu[ ._-]?ray)(?![a-z0-9])", re.IGNORECASE)),
    ("WEB-DL", re.compile(r"(?<![a-z0-9])web[ ._-]?dl(?![a-z0-9])", re.IGNORECASE)),
    ("WEBRIP", re.compile(r"(?<![a-z0-9])web[ ._-]?rip(?![a-z0-9])", re.IGNORECASE)),
    ("HDTV", re.compile(r"(?<![a-z0-9])hdtv(?![a-z0-9])", re.IGNORECASE)),
)
_SPEC_ZH_SUB_RE = re.compile(r"中字|中英|简繁|简体|繁体|国语|双语|(?<![a-z0-9])(?:chs|cht|zh)(?![a-z0-9])", re.IGNORECASE)
_SPEC_RELEASE_GROUP_RE = re.compile(r"-([A-Za-z0-9][A-Za-z0-9_@]{1,24})$")


def build_tv_spec_signature(row: dict) -> str | None:
    """为剧集分集构建「作品 + 季 + 规格签名」抽样分组键；电影或缺少作品/季信息返回 None（不抽样，逐部实探）。
    规格签名包含：父目录 + 分辨率 + 编码 + DV/HDR 声明 + 字幕声明 + 来源 + 发布组，确保不同版本/不同 DV 声明绝不混组。
    """
    mtype = str(row.get("media_type") or "").strip().lower()
    if mtype != "tv":
        return None
    tmdb_id = str(row.get("tmdb_id") or "").strip()
    season = row.get("season")
    if not tmdb_id or season is None:
        return None
    try:
        season_num = int(season)
    except (TypeError, ValueError):
        return None

    source_path = str(row.get("source_path") or row.get("cloud_path") or "").strip()
    name = str(row.get("name") or PurePosixPath(source_path).name).strip()
    stem = PurePosixPath(name).stem
    parent_dir = PurePosixPath(source_path).parent.as_posix().lower() if source_path else ""

    res_val = extract_resolution(name) or int(row.get("resolution") or 0)
    res_tag = f"{res_val}p" if res_val > 0 else "RES_UNK"

    codec_tag = "CODEC_UNK"
    for label, pat in _SPEC_CODEC_PATTERNS:
        if pat.search(name):
            codec_tag = label
            break

    has_dv = bool(_SPEC_DV_RE.search(name))
    has_hdr = bool(_SPEC_HDR_RE.search(name))
    if has_dv and has_hdr:
        hdr_dv_tag = "DV+HDR"
    elif has_dv:
        hdr_dv_tag = "DV_ONLY"
    elif has_hdr:
        hdr_dv_tag = "HDR_ONLY"
    else:
        hdr_dv_tag = "SDR"

    sub_tag = "ZH_SUB" if _SPEC_ZH_SUB_RE.search(name) else "NO_SUB_TAG"

    source_tag = "SRC_UNK"
    for label, pat in _SPEC_SOURCE_PATTERNS:
        if pat.search(name):
            source_tag = label
            break

    grp_m = _SPEC_RELEASE_GROUP_RE.search(stem)
    group_tag = grp_m.group(1).lower() if grp_m else "GRP_NONE"

    return (
        f"tv:{tmdb_id}:S{season_num:02d}"
        f"|dir={parent_dir}|res={res_tag}|codec={codec_tag}"
        f"|dyn={hdr_dv_tag}|sub={sub_tag}|src={source_tag}|grp={group_tag}"
    )


def _group_candidates_for_sampling(
    items: list[dict],
    candidate_indices: list[int],
    store,
) -> list[dict]:
    """将待探测候选按剧集规格签名分组；电影各自独立成组（不抽样）。
    每组优先挑选已命中有效 probe_cache 的分集作为代表样本（0 次 115 请求），否则取按集号排序的首集。
    """
    tv_groups: dict[str, list[int]] = {}
    ordered_keys: list[tuple[str, str | None, int]] = []
    for idx in candidate_indices:
        row = items[idx]
        sig = build_tv_spec_signature(row)
        if sig is None:
            ordered_keys.append(("single", None, idx))
        else:
            if sig not in tv_groups:
                tv_groups[sig] = []
                ordered_keys.append(("tv", sig, idx))
            tv_groups[sig].append(idx)

    groups: list[dict] = []
    for kind, sig, first_idx in ordered_keys:
        if kind == "single":
            groups.append({
                "signature": None,
                "is_tv_group": False,
                "indices": [first_idx],
                "sample_idx": first_idx,
            })
            continue
        assert sig is not None
        members = sorted(
            tv_groups[sig],
            key=lambda i: (int(items[i].get("episode") or 0), str(items[i].get("source_path") or "")),
        )
        sample_idx = members[0]
        # 优先复用已有有效缓存的分集作为代表样本，避免重复请求 115
        for m_idx in members:
            mrow = items[m_idx]
            if get_cached_probe(
                store,
                sha1=str(mrow.get("sha1") or ""),
                pickcode=str(mrow.get("pickcode") or ""),
                source_path=str(mrow.get("source_path") or ""),
            ) is not None:
                sample_idx = m_idx
                break
        groups.append({
            "signature": sig,
            "is_tv_group": len(members) > 1,
            "indices": members,
            "sample_idx": sample_idx,
        })
    return groups

PROBE_MIN_INTERVAL_SECONDS = 2.0
BATCH_PROBE_INTERVAL_SECONDS = 3.5
PROBE_TIMEOUT_SECONDS = 25
# 探测熔断无人值守退避恢复序列（秒）：15分钟 → 30分钟 → 60分钟 → 120分钟
CIRCUIT_COOLDOWN_SCHEDULE_SECONDS: tuple[int, ...] = (900, 1800, 3600, 7200)
DEFAULT_MAX_CIRCUIT_RECOVERIES = 4
DEFAULT_PROBE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_PROBE_LOCK = threading.Lock()
_LAST_PROBE_TS = 0.0

_CHINESE_SUB_MARKERS = ("chi", "zho", "zh", "chs", "cht", "cmn", "中文", "简体", "繁体", "中字", "国语")
_RATE_LIMIT_MARKERS = ("403", "429", "forbidden", "限流", "风控", "too many requests", "频繁", "access denied")

_PROBE_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS core_probe_cache (
    cache_key TEXT PRIMARY KEY,
    sha1 TEXT NOT NULL DEFAULT '',
    pickcode TEXT NOT NULL DEFAULT '',
    probe_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)
"""


def _build_probe_cache_keys(*, sha1: str = "", pickcode: str = "", source_path: str = "") -> list[str]:
    keys: list[str] = []
    clean_sha1 = str(sha1 or "").strip().lower()
    clean_pc = str(pickcode or "").strip()
    clean_path = str(source_path or "").strip()
    if clean_sha1:
        keys.append(f"sha1:{clean_sha1}")
    if clean_pc:
        keys.append(f"pc:{clean_pc}")
    if not keys and clean_path:
        keys.append(f"path:{clean_path}")
    return keys


def is_legacy_dv_probe_cache(probe: dict | None) -> bool:
    """判断缓存是否为 v0.9.57 之前写入的旧版 DV 探测结果（dolby_vision=True 但缺少 dv_profile/pure_dv，无法区分 P5 与 P8.1）。"""
    if not isinstance(probe, dict):
        return False
    if not probe.get("dolby_vision"):
        return False
    return ("pure_dv" not in probe) and ("dv_profile" not in probe)


def get_cached_probe(
    store,
    *,
    sha1: str = "",
    pickcode: str = "",
    source_path: str = "",
    allow_legacy_dv: bool = False,
) -> dict | None:
    keys = _build_probe_cache_keys(sha1=sha1, pickcode=pickcode, source_path=source_path)
    if not keys:
        return None
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_probe_cache'"
        ).fetchone()
        if not exists:
            return None
        for key in keys:
            row = db.execute("SELECT probe_json FROM core_probe_cache WHERE cache_key=?", (key,)).fetchone()
            if row and row["probe_json"]:
                try:
                    data = json.loads(row["probe_json"])
                    if isinstance(data, dict):
                        if not allow_legacy_dv and is_legacy_dv_probe_cache(data):
                            return None
                        return data
                except Exception:
                    continue
    return None


_EXEC_GATE_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS core_exec_gate_cache (
    screen_job_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT 'pass',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (screen_job_id, object_id)
)
"""


def compute_rule_group_fingerprint(adapter, rule_group_name: str, exclusions: set[str] | None = None) -> str:
    """计算规则组配置指纹（含规则组名、规则定义与排除集合），规则任何变动均触发门禁缓存失效。"""
    rg_name = str(rule_group_name or "").strip()
    rg_payload: Any = None
    list_fn = getattr(adapter, "list_rule_groups", None)
    if callable(list_fn):
        try:
            for g in (list_fn() or []):
                if isinstance(g, dict) and str(g.get("name") or "").strip() == rg_name:
                    rg_payload = g
                    break
        except Exception:
            rg_payload = None
    raw = json.dumps(
        {
            "rule_group": rg_name,
            "exclusions": sorted(str(x) for x in (exclusions or set())),
            "definition": rg_payload,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def compute_exec_gate_fingerprint(
    task: dict,
    cached_probe: dict | None,
    *,
    rule_sig: str,
    ledger_row: dict | None = None,
) -> str:
    """计算单条执行门禁校验指纹（绑定条目身份、规则签名、探测缓存内容与同作品现库状态）。"""
    probe_src = cached_probe if isinstance(cached_probe, dict) and cached_probe else (
        task.get("probe_info") if isinstance(task.get("probe_info"), dict) and task.get("probe_info") else None
    )
    probe_sig = ""
    if isinstance(probe_src, dict):
        probe_sig = "|".join(
            str(probe_src.get(k, ""))
            for k in (
                "width", "height", "codec", "dolby_vision", "hdr",
                "dv_profile", "dv_bl_signal_compatibility_id", "pure_dv",
                "has_chinese_sub",
            )
        )
    ledger_sig = ""
    if isinstance(ledger_row, dict) and ledger_row:
        ledger_sig = f"{ledger_row.get('cloud_path') or ''}|{ledger_row.get('pri_order') or 0}|{ledger_row.get('size') or 0}"
    raw = "|".join([
        str(rule_sig or ""),
        str(task.get("object_id") or ""),
        str(task.get("source_path") or ""),
        str(task.get("work_key") or ""),
        str(task.get("decision") or ""),
        str(task.get("confidence") or ""),
        "1" if task.get("probe_verified") is True else ("0" if task.get("probe_verified") is False else ""),
        str(task.get("sha1") or "").lower(),
        str(task.get("pickcode") or ""),
        str(task.get("size") or 0),
        "C" if cached_probe is not None else "N",
        probe_sig,
        ledger_sig,
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def load_exec_gate_cache(store, screen_job_id: str) -> dict[str, str]:
    """一次查询载入指定筛选轮次已通过门禁的 {object_id: fingerprint} 映射。"""
    jid = str(screen_job_id or "").strip()
    if not jid:
        return {}
    out: dict[str, str] = {}
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_exec_gate_cache'"
        ).fetchone()
        if not exists:
            return out
        for row in db.execute(
            "SELECT object_id, fingerprint FROM core_exec_gate_cache WHERE screen_job_id=? AND verdict='pass'",
            (jid,),
        ).fetchall():
            oid = str(row["object_id"] or "")
            fp = str(row["fingerprint"] or "")
            if oid and fp:
                out[oid] = fp
    return out


def save_exec_gate_cache(store, screen_job_id: str, passed_fps: dict[str, str]) -> None:
    """持久化本轮已通过门禁的指纹，并顺手清理旧筛选轮次的历史门禁缓存。"""
    jid = str(screen_job_id or "").strip()
    if not jid or not passed_fps:
        return
    stamp = int(time() * 1000)
    rows = [(jid, str(oid), str(fp), "pass", stamp) for oid, fp in passed_fps.items() if oid and fp]
    if not rows:
        return
    with store.write() as db:
        db.execute(_EXEC_GATE_CACHE_DDL)
        db.executemany(
            """
            INSERT INTO core_exec_gate_cache(screen_job_id, object_id, fingerprint, verdict, updated_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(screen_job_id, object_id) DO UPDATE SET
                fingerprint=excluded.fingerprint, verdict=excluded.verdict, updated_at=excluded.updated_at
            """,
            rows,
        )
        db.execute("DELETE FROM core_exec_gate_cache WHERE screen_job_id<>?", (jid,))


def clear_exec_gate_cache(store, screen_job_id: str = "") -> None:
    """清空门禁校验缓存（筛选重算或强制重验时调用）。"""
    jid = str(screen_job_id or "").strip()
    with store.write() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_exec_gate_cache'"
        ).fetchone()
        if not exists:
            return
        if jid:
            db.execute("DELETE FROM core_exec_gate_cache WHERE screen_job_id=?", (jid,))
        else:
            db.execute("DELETE FROM core_exec_gate_cache")


def load_all_cached_probes(store, *, allow_legacy_dv: bool = False) -> dict[str, dict]:
    """一次查询批量载入全部有效探测缓存（用于 48,826 量级执行门禁，避免逐条 SQLite 查询）。"""
    out: dict[str, dict] = {}
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_probe_cache'"
        ).fetchone()
        if not exists:
            return out
        for row in db.execute("SELECT cache_key, probe_json FROM core_probe_cache").fetchall():
            ck = str(row["cache_key"] or "")
            raw = row["probe_json"]
            if not ck or not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if not allow_legacy_dv and is_legacy_dv_probe_cache(data):
                continue
            out[ck] = data
    return out


def lookup_cached_probe_from_map(
    cache_map: dict[str, dict],
    *,
    sha1: str = "",
    pickcode: str = "",
    source_path: str = "",
) -> dict | None:
    if not cache_map:
        return None
    for key in _build_probe_cache_keys(sha1=sha1, pickcode=pickcode, source_path=source_path):
        hit = cache_map.get(key)
        if hit is not None:
            return hit
    return None


def save_cached_probe(store, *, sha1: str = "", pickcode: str = "", source_path: str = "", probe: dict) -> None:
    keys = _build_probe_cache_keys(sha1=sha1, pickcode=pickcode, source_path=source_path)
    if not keys or not isinstance(probe, dict):
        return
    stamp = int(time() * 1000)
    payload = json.dumps(probe, ensure_ascii=False)
    clean_sha1 = str(sha1 or "").strip().lower()
    clean_pc = str(pickcode or "").strip()
    with store.write() as db:
        db.execute(_PROBE_CACHE_DDL)
        for key in keys:
            db.execute(
                """
                INSERT INTO core_probe_cache(cache_key, sha1, pickcode, probe_json, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    sha1=excluded.sha1, pickcode=excluded.pickcode,
                    probe_json=excluded.probe_json, updated_at=excluded.updated_at
                """,
                (key, clean_sha1, clean_pc, payload, stamp),
            )


def is_rate_limit_or_forbidden_error(err_text: str) -> bool:
    low = str(err_text or "").lower()
    return any(marker in low for marker in _RATE_LIMIT_MARKERS)


def _wait_circuit_cooldown(
    wait_seconds: float,
    *,
    attempt: int,
    max_attempts: int,
    total_recoveries: int = 0,
    max_total_recoveries: int = 0,
    remaining_items: int,
    err_reason: str,
    sleep_fn=sleep,
    cancel_event=None,
    on_progress: Callable[[dict], None] | None = None,
    progress_base: dict | None = None,
    flush_fn: Callable[[], None] | None = None,
) -> bool:
    """熔断冷却退避等待：等待前先落盘当前进度，支持取消，等待期间定期汇报倒计时；被取消返回 False，冷却完成返回 True。"""
    if callable(flush_fn):
        try:
            flush_fn()
        except Exception:
            pass
    total_wait = max(0.0, float(wait_seconds))
    base = dict(progress_base or {})
    tot_rec = max(attempt, int(total_recoveries or attempt))
    max_tot = max(max_attempts, int(max_total_recoveries or max_attempts))

    def _emit(rem: float) -> None:
        if on_progress is None:
            return
        mins = max(1, int((rem + 59) // 60)) if rem >= 60 else 0
        rem_label = f"约 {mins} 分钟" if mins > 0 else f"{int(max(1, round(rem)))} 秒"
        tot_suffix = f"（累计第 {tot_rec}/{max_tot} 次）" if tot_rec > attempt else ""
        on_progress({
            **base,
            "cooldown_active": True,
            "cooldown_remaining_seconds": int(max(0, round(rem))),
            "circuit_recoveries": tot_rec,
            "max_circuit_recoveries": max_tot,
            "message": (
                f"检测到 115 限流/403，进入第 {attempt}/{max_attempts} 次自动冷却退避{tot_suffix}"
                f"（{rem_label}后自动续探剩余 {remaining_items} 项；原因：{err_reason}）"
            ),
        })

    _emit(total_wait)
    if total_wait <= 0:
        return not (cancel_event is not None and cancel_event.is_set())

    # 单测注入自定义 sleep_fn 时单次调用便于断言退避秒数；生产 sleep 分片等待以随时响应取消并刷新倒计时
    if sleep_fn is not sleep:
        if cancel_event is not None and cancel_event.is_set():
            return False
        sleep_fn(total_wait)
        return not (cancel_event is not None and cancel_event.is_set())

    remaining = total_wait
    last_report = total_wait
    while remaining > 0:
        if cancel_event is not None and cancel_event.is_set():
            return False
        step = min(5.0, remaining)
        sleep_fn(step)
        remaining -= step
        if remaining > 0 and (last_report - remaining) >= 30.0:
            _emit(remaining)
            last_report = remaining
    return not (cancel_event is not None and cancel_event.is_set())


def check_ffprobe_available() -> str:
    """检查宿主环境是否安装 ffprobe；未安装时给出明确中文提示。"""
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError(
            "宿主环境未安装 ffprobe，无法执行媒体探测（请在 MoviePilot 容器内安装 ffmpeg 后重试）"
        )
    return exe


def _enforce_probe_throttle(
    *,
    min_interval: float = PROBE_MIN_INTERVAL_SECONDS,
    sleep_fn=sleep,
    cancel_event=None,
) -> bool:
    """串行限速等待；返回 False 表示等待期间收到停止信号。"""
    global _LAST_PROBE_TS
    with _PROBE_LOCK:
        now = monotonic()
        wait = float(min_interval) - (now - _LAST_PROBE_TS)
        if _LAST_PROBE_TS > 0 and wait > 0:
            if cancel_event is not None:
                if cancel_event.wait(wait):
                    return False
            else:
                sleep_fn(wait)
        _LAST_PROBE_TS = monotonic()
    return True


def build_p115_probe_302_candidates(
    config: CoreLoopConfig,
    pickcode: str,
    file_name: str,
) -> list[tuple[str, dict[str, str], str]]:
    """按通用配置构造 P115StrmHelper 302 候选直链（优先用户配置地址，并兼容容器内本机回环地址）。"""
    pc = str(pickcode or "").strip()
    if not pc:
        return []
    origins: list[tuple[str, str]] = []
    if config.strm_helper_origin:
        origins.append((config.strm_helper_origin.strip(), "P115StrmHelper 302"))
    for loopback in ("http://127.0.0.1:3001", "http://127.0.0.1:3000"):
        if all(o[0].rstrip("/") != loopback for o in origins):
            origins.append((loopback, f"本机回环 302 ({loopback})"))

    candidates: list[tuple[str, dict[str, str], str]] = []
    for origin, source_label in origins:
        try:
            url = build_p115_strm_url(
                origin,
                pc,
                file_name,
                url_format=config.strm_url_format,
            )
            candidates.append((url, {"User-Agent": DEFAULT_PROBE_USER_AGENT}, source_label))
        except ValueError:
            continue
    return candidates


def _get_u115_pan_client(storage_id: str, probe_path: str = ""):
    """按 MP 3.3.2 真实路径获取已初始化的 U115Pan 客户端实例。"""
    resolved_id = _resolve_u115_storage_id(storage_id)
    if not resolved_id:
        return None, ""
    client = None
    try:
        from app.modules.filemanager.storages.u115 import U115Pan

        client = U115Pan.get_existing_instance(resolved_id)
    except Exception:
        client = None
    if client is None:
        try:
            from app.core.module import ModuleManager

            fm = ModuleManager().get_running_module("FileManagerModule")
            if fm is not None:
                getter = getattr(fm, "_FileManagerModule__get_storage_oper", None)
                if callable(getter):
                    client = getter(resolved_id)
        except Exception:
            client = None
    if client is None and probe_path and probe_path != "/":
        try:
            from app.chain.storage import StorageChain
            from app.modules.filemanager.storages.u115 import U115Pan

            StorageChain().get_file_item_strict(resolved_id, Path(probe_path))
            client = U115Pan.get_existing_instance(resolved_id)
        except Exception:
            client = None
    return client, resolved_id


def resolve_115_stream_url(storage_id: str, cloud_path: str, pickcode: str = "") -> tuple[str, dict[str, str]]:
    """备选回退：通过 MP 3.3.2 原生 U115Pan.get_stream_url 获取单个文件的临时直链与请求头。"""
    client, resolved_id = _get_u115_pan_client(storage_id, probe_path=cloud_path)
    if not resolved_id:
        raise ValueError("未配置 115 存储实例，无法获取文件直链")
    if client is None or not hasattr(client, "get_stream_url"):
        raise RuntimeError("未找到已就绪的 U115Pan 存储客户端实例，请检查 115 存储登录状态")
    from app.schemas.file import FileItem

    file_item = FileItem(
        storage=resolved_id,
        path=str(cloud_path or ""),
        pickcode=str(pickcode or ""),
        type="file",
    )
    res = client.get_stream_url(file_item)
    if not res or not res[0]:
        raise RuntimeError("U115Pan 获取文件直链返回空响应（可能触发限流或文件不存在，请稍后重试）")
    url, headers = res[0], (res[1] if len(res) > 1 and isinstance(res[1], dict) else {})
    return str(url), {str(k): str(v) for k, v in headers.items()}


def _ensure_pickcode(storage_id: str, cloud_path: str, pickcode: str) -> str:
    pc = str(pickcode or "").strip()
    if pc:
        return pc
    resolved_id = _resolve_u115_storage_id(storage_id)
    if not resolved_id or not cloud_path:
        return ""
    try:
        from app.chain.storage import StorageChain

        item = StorageChain().get_file_item_strict(resolved_id, Path(cloud_path))
        if item is not None and getattr(item, "pickcode", None):
            return str(item.pickcode).strip()
    except Exception:
        pass
    return ""


def run_ffprobe_on_url(url: str, headers: dict[str, str] | None = None, *, timeout: int = PROBE_TIMEOUT_SECONDS) -> dict:
    """调用 ffprobe 读取远程媒体流元信息（原生跟随 HTTP 302，仅拉取文件头，不下载整部视频）。"""
    exe = check_ffprobe_available()
    cmd = [
        exe,
        "-v", "error",
        "-analyzeduration", "5000000",
        "-probesize", "5000000",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
    ]
    ua = ""
    extra_headers: list[str] = []
    if headers:
        for k, v in headers.items():
            if not k or not v:
                continue
            if k.lower() == "user-agent":
                ua = str(v)
            else:
                extra_headers.append(f"{k}: {v}\r\n")
    if ua:
        cmd.extend(["-user_agent", ua])
    if extra_headers:
        cmd.extend(["-headers", "".join(extra_headers)])
    cmd.append(str(url))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffprobe 媒体探测超时（>{timeout} 秒），请稍后重试") from exc
    except OSError as exc:
        raise RuntimeError(f"调用 ffprobe 失败：{exc}") from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        err = (proc.stderr or "").strip()[:180]
        raise RuntimeError(f"ffprobe 探测未返回有效媒体流{f'：{err}' if err else ''}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe 输出解析失败") from exc


def parse_ffprobe_json(payload: dict) -> dict:
    """从 ffprobe JSON 中提取真实分辨率、视频编码、精确杜比视界 Profile/HDR 兼容层与内封中文字幕信息。"""
    streams = payload.get("streams") if isinstance(payload, dict) else []
    if not isinstance(streams, list):
        streams = []

    width = 0
    height = 0
    codec = ""
    dolby_vision = False
    dv_profile: int | None = None
    dv_bl_compat_id: int | None = None
    has_hdr_transfer = False
    has_hdr_side_data = False
    subtitle_langs: list[str] = []
    has_chinese_sub = False

    for stream in streams:
        if not isinstance(stream, dict):
            continue
        stype = str(stream.get("codec_type") or "").lower()
        if stype == "video" and width == 0 and height == 0:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            codec = str(stream.get("codec_name") or "").lower()
            transfer = str(stream.get("color_transfer") or "").lower()
            if transfer in ("smpte2084", "arib-std-b67"):
                has_hdr_transfer = True
            for sd in (stream.get("side_data_list") or []):
                if not isinstance(sd, dict):
                    continue
                sd_type = str(sd.get("side_data_type") or "").lower()
                if "dovi" in sd_type or "dolby vision" in sd_type:
                    dolby_vision = True
                    raw_prof = sd.get("dv_profile")
                    if raw_prof is not None and str(raw_prof).strip() != "":
                        try:
                            dv_profile = int(raw_prof)
                        except (TypeError, ValueError):
                            pass
                    raw_compat = sd.get("dv_bl_signal_compatibility_id")
                    if raw_compat is not None and str(raw_compat).strip() != "":
                        try:
                            dv_bl_compat_id = int(raw_compat)
                        except (TypeError, ValueError):
                            pass
                elif "mastering display" in sd_type or "content light level" in sd_type:
                    has_hdr_side_data = True
            codec_tag_str = str(stream.get("codec_tag_string") or "").lower()
            if codec_tag_str.startswith(("dvhe", "dvh1", "dva1", "dvav")):
                dolby_vision = True
        elif stype == "subtitle":
            tags = stream.get("tags") or {}
            lang = str(tags.get("language") or "").strip().lower()
            title = str(tags.get("title") or "").strip().lower()
            combined = f"{lang} {title}".strip()
            if lang and lang not in subtitle_langs:
                subtitle_langs.append(lang)
            if any(marker in combined for marker in _CHINESE_SUB_MARKERS):
                has_chinese_sub = True

    # 精确区分纯杜比视界 Profile 5（无 HDR10 基础层，播放偏紫绿）与 DV+HDR（如 Profile 8.1 compat=1 / Profile 7）：
    # 1) 明确为 Profile 5 或 compatibility_id == 0 -> 强制 hdr=False, pure_dv=True；
    # 2) 存在 HDR10/HLG 兼容基础层（compat in (1, 2, 4) 或 smpte2084/arib-std-b67 或 mastering display 实证）-> hdr=True, pure_dv=False；
    # 3) 检出 DV 但既无兼容层标识也无 HDR10 传输特征 -> 保守判 hdr=False, pure_dv=True（宁可不入库，不可错入库）。
    if dolby_vision:
        if dv_profile == 5 or dv_bl_compat_id == 0:
            hdr = False
            pure_dv = True
        elif (
            dv_bl_compat_id in (1, 2, 4)
            or has_hdr_transfer
            or has_hdr_side_data
            or (dv_profile in (7, 8) and dv_bl_compat_id is None)
        ):
            hdr = True
            pure_dv = False
        else:
            hdr = False
            pure_dv = True
    else:
        hdr = bool(has_hdr_transfer or has_hdr_side_data)
        pure_dv = False

    if width >= 7000 or height >= 4000:
        res_level = 4320
    elif width >= 3500 or height >= 1800:
        res_level = 2160
    elif width >= 1700 or height >= 900:
        res_level = 1080
    elif width >= 1100 or height >= 600:
        res_level = 720
    elif width >= 640 or height >= 400:
        res_level = 480
    else:
        res_level = 0

    codec_tag = ""
    if codec in ("hevc", "h265"):
        codec_tag = "x265"
    elif codec in ("h264", "avc"):
        codec_tag = "x264"
    elif codec == "av1":
        codec_tag = "AV1"
    elif codec:
        codec_tag = codec.upper()

    tags: list[str] = []
    if res_level == 4320:
        tags.append("4320p")
    elif res_level == 2160:
        tags.append("2160p")
    elif res_level == 1080:
        tags.append("1080p")
    elif res_level == 720:
        tags.append("720p")
    elif res_level == 480:
        tags.append("480p")
    if codec_tag:
        tags.append(codec_tag)
    if dolby_vision and hdr:
        # DV+HDR（如 Profile 8.1）同时输出 DV 与 HDR，确保文件名未写 HDR 时 (!DOLBY | HDR) 也能正确放行
        tags.extend(["DV", "HDR"])
    elif dolby_vision:
        tags.append("DV")
    elif hdr:
        tags.append("HDR")
    if has_chinese_sub:
        tags.append("中字 CHS")

    return {
        "width": width,
        "height": height,
        "resolution": res_level,
        "resolution_label": resolution_label(res_level),
        "codec": codec,
        "codec_tag": codec_tag,
        "dolby_vision": dolby_vision,
        "dv_profile": dv_profile,
        "dv_bl_signal_compatibility_id": dv_bl_compat_id,
        "pure_dv": pure_dv,
        "hdr": hdr,
        "has_chinese_sub": has_chinese_sub,
        "subtitle_langs": subtitle_langs,
        "synthesized_tags": " ".join(tags),
    }


def is_pure_dolby_vision_probe(probe: dict | None) -> bool:
    """判断探测结果是否为无 HDR10/HLG 兜底的纯杜比视界（如 Profile 5, compat=0）。"""
    if not isinstance(probe, dict):
        return False
    if probe.get("pure_dv") is True:
        return True
    if probe.get("dv_profile") == 5 or probe.get("dv_bl_signal_compatibility_id") == 0:
        return True
    return bool(probe.get("dolby_vision") and not probe.get("hdr"))


def _sanitize_name_with_probe(name: str, probe: dict) -> str:
    """用实测 ffprobe 参数修正文件名中的虚假标签（纯 P5 剥离伪 HDR、假 4K 替换虚标分辨率），防止误放行。"""
    cleaned = str(name or "").strip()
    if is_pure_dolby_vision_probe(probe):
        cleaned = _FAKE_HDR_TAG_RE.sub("", cleaned)
    probed_res = int(probe.get("resolution") or 0)
    name_res = extract_resolution(cleaned)
    if probed_res > 0 and name_res > 0 and name_res != probed_res:
        cleaned = _FAKE_RES_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ._-")
    synth = str(probe.get("synthesized_tags") or "").strip()
    if is_pure_dolby_vision_probe(probe):
        synth = _FAKE_HDR_TAG_RE.sub("", synth).strip()
        if "DV" not in synth.upper():
            synth = f"{synth} DV".strip()
    elif probe.get("dolby_vision") and probe.get("hdr") and not is_legacy_dv_probe_cache(probe):
        if "HDR" not in synth.upper():
            synth = f"{synth} HDR".strip()
    return f"{cleaned} {synth}".strip()


def _sanitize_parent_name_with_probe(parent_name: str, probe: dict) -> str:
    """用实测 ffprobe 参数清理父目录名中与文件实测矛盾的标签：
    - 实测无 HDR 或纯 DV P5 时剥离父目录 HDR/HLG 标签，防止父目录 HDR 掩盖单集纯 P5；
    - 实测分辨率与父目录标称分辨率不一致时剥离父目录虚假分辨率标签（如 4K 目录内混有 1080p 集）；
    - 保留父目录中字/国语标签（因 ffprobe 无法检测硬字幕与外挂字幕，避免误杀国剧与硬字幕压制版）。
    """
    cleaned = str(parent_name or "").strip()
    if not cleaned:
        return ""
    if is_pure_dolby_vision_probe(probe) or (not probe.get("hdr") and not is_legacy_dv_probe_cache(probe)):
        cleaned = _FAKE_HDR_TAG_RE.sub("", cleaned)
    probed_res = int(probe.get("resolution") or 0)
    parent_res = extract_resolution(cleaned)
    if probed_res > 0 and parent_res > 0 and parent_res != probed_res:
        cleaned = _FAKE_RES_TAG_RE.sub("", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ._-")


def _explain_unmatched_probe_reasons(probe: dict, name: str, rule_exclusions: set[str]) -> list[str]:
    """根据实测媒体流参数提炼人话未命中原因（无中字 / 分辨率不足 / 编码不符 / 纯杜比视界等），绝不放宽规则。"""
    reasons: list[str] = []
    if is_pure_dolby_vision_probe(probe) and ("dolby" in rule_exclusions or "dolby_pure" in rule_exclusions):
        reasons.append("纯杜比视界无HDR")
    elif probe.get("dolby_vision") and "dolby" in rule_exclusions:
        reasons.append("杜比视界已排除")
    has_zh_name = bool(re.search(r"中字|中英|简繁|简体|繁体|国语|双语|\b(?:chs|cht|zh)\b", str(name or ""), re.IGNORECASE))
    if not probe.get("has_chinese_sub") and not has_zh_name:
        reasons.append("无中文字幕")
    res = int(probe.get("resolution") or 0)
    if 0 < res < 2160:
        reasons.append(f"分辨率不足({resolution_label(res)})")
    codec = str(probe.get("codec") or "").lower()
    if codec in ("h264", "avc", "mpeg4", "mpeg2video", "vc1", "vp8"):
        reasons.append(f"编码不符({probe.get('codec_tag') or codec.upper()})")
    return reasons


def _apply_probe_to_item(
    store,
    item: dict,
    probe: dict,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    ledger_by_work: dict[str, dict] | None = None,
    rule_exclusions: set[str] | None = None,
    skip_target_recommend: bool = False,
) -> dict:
    """将 ffprobe 探测结果应用到单个大包条目，重算优先级、规则排除与完整 MP 命名目标路径。"""
    source_path = str(item.get("source_path") or "").strip()
    name = str(item.get("name") or PurePosixPath(source_path).name).strip()
    work_key = str(item.get("work_key") or "").strip()
    if ledger_by_work is None:
        ledger_by_work, _ = _load_ledger_maps(store)
    if rule_exclusions is None:
        rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)

    existing = ledger_by_work.get(work_key) or item.get("existing")
    size = int(item.get("size") or 0)
    parent_name = _sanitize_parent_name_with_probe(PurePosixPath(source_path).parent.name, probe)
    probed_res = int(probe.get("resolution") or 0) or extract_resolution(source_path)
    probed_name = _sanitize_name_with_probe(name, probe)

    rec_stub = {
        "media_type": item.get("media_type") or ("tv" if work_key.startswith("tv:") else "movie"),
        "tmdb_id": str(item.get("tmdb_id") or ""),
        "title": str(item.get("title") or name),
        "year": item.get("year"),
        "season": item.get("season"),
        "episode": item.get("episode"),
        "category": str(item.get("category") or ""),
        "cloud_path": source_path,
    }
    prio, _ = _evaluate_priority_with_compat(
        adapter,
        probed_name,
        rule_group=config.priority_rule_group,
        size=size,
        recognition=rec_stub,
        parent_name=parent_name,
        resolved_res=probed_res,
    )

    if skip_target_recommend:
        # 执行前门禁仅校验规则优先级、纯 DV P5 硬守卫、suspected 与洗版判定，目标路径已在筛选阶段确定，
        # 无需每集展开全量 ledger 路径并重复调用 MediaChain.recognize_media / TransferChain.recommend_name（消除 O(N²) 退化）。
        existing_target = item.get("target") if isinstance(item.get("target"), dict) else None
        existing_manual = item.get("manual_target") if isinstance(item.get("manual_target"), dict) else None
        target_info = dict(existing_target or existing_manual or {})
    else:
        lib_root = _pick_library_root(rec_stub["media_type"], config.u115_library_roots)
        existing_cloud_paths = [str(r.get("cloud_path") or "") for r in ledger_by_work.values() if r.get("cloud_path")]
        target_info = adapter.recommend_target(
            source_path,
            rec_stub,
            library_root=lib_root,
            existing_paths=existing_cloud_paths,
            probe_info=probe,
        )

    updated = dict(item)
    updated["probed"] = True
    updated["probe_info"] = probe
    updated["resolution"] = probed_res
    updated["resolution_label"] = resolution_label(probed_res)
    updated["existing"] = existing
    updated["priority"] = prio
    if target_info.get("category"):
        cat_tail = str(target_info["category"]).strip("/").split("/")[-1]
        if cat_tail:
            updated["category"] = cat_tail

    probe_desc_parts = [probe.get("resolution_label") or ""]
    if probe.get("codec_tag"):
        probe_desc_parts.append(str(probe["codec_tag"]))
    if is_pure_dolby_vision_probe(probe):
        prof = probe.get("dv_profile")
        probe_desc_parts.append(f"纯杜比视界 P{prof}(无HDR)" if prof is not None else "纯杜比视界(无HDR)")
    elif probe.get("dolby_vision") and probe.get("hdr"):
        prof = probe.get("dv_profile")
        compat = probe.get("dv_bl_signal_compatibility_id")
        if prof is not None and compat is not None:
            probe_desc_parts.append(f"杜比视界 P{prof}.{compat}+HDR")
        elif prof is not None:
            probe_desc_parts.append(f"杜比视界 P{prof}+HDR")
        else:
            probe_desc_parts.append("杜比视界+HDR")
    elif probe.get("hdr"):
        probe_desc_parts.append("HDR")
    if probe.get("has_chinese_sub"):
        probe_desc_parts.append("内封中字")
    probe_summary = " / ".join(p for p in probe_desc_parts if p and p != "未知分辨率") or "已探测"

    # 纯杜比视界（Profile 5 无 HDR 基础层）及全量 !DOLBY 硬守卫：
    # 无条件优先于 suspected 人工确认与 prio 命中结果，父目录 HDR/中字标签绝不得掩盖实测纯 DV P5，
    # 且强制 manual_eligible=False（彻底封堵 suspected 项通过手动强迁绕过执行前探测门）。
    is_pure_dv_blocked = is_pure_dolby_vision_probe(probe) and (
        "dolby" in rule_exclusions or "dolby_pure" in rule_exclusions
    )
    is_all_dv_blocked = bool(probe.get("dolby_vision")) and ("dolby" in rule_exclusions)
    if is_pure_dv_blocked or is_all_dv_blocked:
        updated["priority"] = None
        updated["priority_label"] = "未命中"
        updated["decision"] = "KEEP_IN_PACKAGE"
        updated["decision_label"] = "留在原大包"
        updated["probe_verified"] = True
        updated["probe_verify_status"] = "demoted" if str(item.get("decision") or "") in ("ADD", "UPGRADE") else "verified"
        updated["keep_reason_code"] = "unrecognized_or_excluded"
        updated["manual_eligible"] = False
        updated["target"] = None
        updated["manual_target"] = target_info
        updated["staging_path"] = ""
        updated["upgrade_compare"] = None
        if is_pure_dv_blocked:
            updated["unmatched_reasons"] = ["纯杜比视界无HDR"]
            updated["reason"] = (
                f"媒体探测检出纯杜比视界无 HDR 基础层（{probe_summary}），触发规则组「{config.priority_rule_group}」排除项，已强制移入规则排除栏（不受父目录标签影响）"
            )
        else:
            updated["unmatched_reasons"] = ["杜比视界已排除"]
            updated["reason"] = (
                f"媒体探测检出杜比视界（{probe_summary}），触发规则组「{config.priority_rule_group}」排除项（!DOLBY），已强制移入规则排除栏"
            )
        return updated

    # 严格守卫「宁可不认、不可认错」：疑似识别（confidence=='suspected'）无论是否通过探测或命中优先级，
    # 绝不允许自动升级为 ADD / UPGRADE，必须保持 KEEP_IN_PACKAGE 与疑似识别原因待人工确认。
    if str(item.get("confidence") or "").lower() == "suspected":
        sus_title = str(item.get("title") or name)
        sus_year = f"({item['year']})" if item.get("year") else ""
        sus_tmdb = str(item.get("tmdb_id") or "")
        updated["confidence"] = "suspected"
        updated["decision"] = "KEEP_IN_PACKAGE"
        updated["decision_label"] = "留在原大包"
        updated["keep_reason_code"] = "unrecognized_or_excluded"
        updated["manual_eligible"] = True
        updated["target"] = None
        updated["manual_target"] = target_info
        updated["staging_path"] = ""
        updated["reason"] = (
            f"疑似识别：《{sus_title}》{sus_year} [TMDB {sus_tmdb}]"
            f"（仅片名吻合缺年份双确认，不自动入库，请人工确认；媒体探测：{probe_summary}）"
        )
        return updated

    if not prio:
        updated["decision"] = "KEEP_IN_PACKAGE"
        updated["decision_label"] = "留在原大包"
        updated["probe_verified"] = True
        updated["probe_verify_status"] = "demoted" if str(item.get("decision") or "") in ("ADD", "UPGRADE") else "verified"
        updated["target"] = None
        updated["manual_target"] = target_info
        updated["staging_path"] = ""
        updated["upgrade_compare"] = None
        if is_pure_dolby_vision_probe(probe) and ("dolby" in rule_exclusions or "dolby_pure" in rule_exclusions):
            updated["keep_reason_code"] = "unrecognized_or_excluded"
            updated["manual_eligible"] = False
            updated["reason"] = (
                f"媒体探测检出纯杜比视界无 HDR 基础层（{probe_summary}），触发规则组「{config.priority_rule_group}」排除项，已自动移入规则排除栏"
            )
        elif probe.get("dolby_vision") and "dolby" in rule_exclusions:
            updated["keep_reason_code"] = "unrecognized_or_excluded"
            updated["manual_eligible"] = False
            updated["reason"] = (
                f"媒体探测检出杜比视界（{probe_summary}），触发规则组「{config.priority_rule_group}」排除项（!DOLBY），已自动移入规则排除栏"
            )
        else:
            updated["keep_reason_code"] = "missing_unmatched" if existing is None else "not_better_than_library"
            updated["manual_eligible"] = True
            unmatched_reasons = _explain_unmatched_probe_reasons(probe, name, rule_exclusions)
            updated["unmatched_reasons"] = unmatched_reasons
            reason_head = f"未命中原因：{'、'.join(unmatched_reasons)}；" if unmatched_reasons else ""
            updated["reason"] = (
                f"{reason_head}实测参数（{probe_summary}）未命中规则组「{config.priority_rule_group}」，留在原大包（可手动勾选强行迁移）"
            )
    elif existing is None:
        updated["decision"] = "ADD"
        updated["decision_label"] = "新增入库"
        updated["probe_verified"] = True
        updated["probe_verify_status"] = "verified"
        updated["keep_reason_code"] = ""
        updated["manual_eligible"] = False
        updated["target"] = target_info
        updated["manual_target"] = None
        updated["staging_path"] = ""
        updated["upgrade_compare"] = None
        updated["reason"] = f"媒体探测（{probe_summary}）后命中 {prio['label']}，资源库缺失，建议新增入库"
    else:
        old_res = extract_resolution(existing.get("cloud_path") or "")
        new_pri = int(prio["pri_order"])
        old_pri = int(existing.get("pri_order") or 0)
        allow_upgrade = (
            (old_res > 0 and probed_res > old_res)
            or (probed_res == old_res and new_pri > old_pri)
            or (old_res == 0 and probed_res > 0 and new_pri > old_pri)
        )
        if old_res > 0 and probed_res > 0 and probed_res < old_res:
            allow_upgrade = False
        if allow_upgrade:
            updated["decision"] = "UPGRADE"
            updated["decision_label"] = "洗版替换"
            updated["probe_verified"] = True
            updated["probe_verify_status"] = "verified"
            updated["keep_reason_code"] = ""
            updated["manual_eligible"] = False
            updated["target"] = target_info
            updated["manual_target"] = None
            staging_root = (config.u115_staging_root or "/PT115洗版暂存").rstrip("/")
            updated["staging_path"] = f"{staging_root}/{PurePosixPath(existing['cloud_path']).name}"
            updated["upgrade_compare"] = {
                "old_label": existing["priority_label"],
                "old_rank": existing["priority_rank"],
                "old_pri_order": old_pri,
                "old_resolution": old_res,
                "old_resolution_label": resolution_label(old_res),
                "new_label": prio["label"],
                "new_rank": prio["rank"],
                "new_pri_order": new_pri,
                "new_resolution": probed_res,
                "new_resolution_label": resolution_label(probed_res),
                "old_cloud_path": existing["cloud_path"],
                "old_object_id": existing["object_id"],
            }
            updated["reason"] = (
                f"媒体探测（{probe_summary}）后命中 {prio['label']}，优于现库 {existing['priority_label']}，建议洗版替换"
            )
        else:
            updated["decision"] = "KEEP_IN_PACKAGE"
            updated["decision_label"] = "留在原大包"
            updated["probe_verified"] = True
            updated["probe_verify_status"] = "demoted" if str(item.get("decision") or "") in ("ADD", "UPGRADE") else "verified"
            updated["keep_reason_code"] = "not_better_than_library"
            updated["manual_eligible"] = True
            updated["target"] = None
            updated["manual_target"] = target_info
            updated["staging_path"] = ""
            updated["upgrade_compare"] = None
            updated["reason"] = (
                f"媒体探测（{probe_summary}）后命中 {prio['label']}，但不优于现库 {resolution_label(old_res)}（{existing['priority_label']}），留在原大包"
            )
    return updated


def _fetch_probe_for_item(
    store,
    item: dict,
    config: CoreLoopConfig,
    *,
    stream_url_fn: Callable[[str, str, str], tuple[str, dict[str, str]]] | None = None,
    ffprobe_fn: Callable[[str, dict[str, str]], dict] | None = None,
    min_interval: float = PROBE_MIN_INTERVAL_SECONDS,
    sleep_fn=sleep,
    cancel_event=None,
    use_cache: bool = True,
) -> tuple[dict, bool]:
    """获取单条目的 ffprobe 解析结果（优先命中永久缓存；未命中时限速探测并落盘缓存）。返回 (probe, from_cache)。"""
    source_path = str(item.get("source_path") or "").strip()
    name = str(item.get("name") or PurePosixPath(source_path).name).strip()
    pickcode = str(item.get("pickcode") or "").strip()
    sha1 = str(item.get("sha1") or "").strip().lower()

    if use_cache:
        cached = get_cached_probe(store, sha1=sha1, pickcode=pickcode, source_path=source_path)
        if cached is not None:
            return {**cached, "cached": True}, True

    if ffprobe_fn is None:
        check_ffprobe_available()
    if not _enforce_probe_throttle(min_interval=min_interval, sleep_fn=sleep_fn, cancel_event=cancel_event):
        raise InterruptedError("cancelled")

    probe_runner = ffprobe_fn or run_ffprobe_on_url
    raw_probe: dict | None = None
    probe_source = ""
    errors: list[str] = []

    if stream_url_fn is not None:
        stream_url, headers = stream_url_fn(config.u115_storage, source_path, pickcode)
        raw_probe = probe_runner(stream_url, headers)
        probe_source = "custom_stream_url"
    else:
        effective_pc = _ensure_pickcode(config.u115_storage, source_path, pickcode)
        if not effective_pc:
            errors.append(f"pickcode 缺失（路径 {source_path} 未能反查到 115 pickcode，跳过 302 直链）")
        for url_302, hdrs_302, label_302 in build_p115_probe_302_candidates(config, effective_pc, name):
            try:
                candidate_res = probe_runner(url_302, hdrs_302)
                if isinstance(candidate_res, dict) and candidate_res.get("streams"):
                    raw_probe = candidate_res
                    probe_source = label_302
                    break
            except Exception as exc:
                errors.append(f"{label_302}: {exc}")
                if is_rate_limit_or_forbidden_error(str(exc)):
                    raise RuntimeError(f"115 限流或 403 拒绝访问：{exc}") from exc

        if raw_probe is None:
            try:
                stream_url, headers = resolve_115_stream_url(config.u115_storage, source_path, effective_pc)
                candidate_res = probe_runner(stream_url, headers)
                if isinstance(candidate_res, dict) and candidate_res.get("streams"):
                    raw_probe = candidate_res
                    probe_source = "U115Pan 直链"
            except Exception as exc:
                errors.append(f"U115Pan 直链: {exc}")
                if is_rate_limit_or_forbidden_error(str(exc)):
                    raise RuntimeError(f"115 限流或 403 拒绝访问：{exc}") from exc

    if raw_probe is None:
        detail = "；".join(errors[:2]) if errors else "未读取到有效视频流"
        raise RuntimeError(f"媒体探测失败（已尝试 P115StrmHelper 302 与 U115Pan 直链）：{detail}")

    probe = parse_ffprobe_json(raw_probe)
    probe["source"] = probe_source
    probe["cached"] = False
    save_cached_probe(store, sha1=sha1, pickcode=pickcode, source_path=source_path, probe=probe)
    return probe, False


def probe_single_package_item(
    store,
    item: dict,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    stream_url_fn: Callable[[str, str, str], tuple[str, dict[str, str]]] | None = None,
    ffprobe_fn: Callable[[str, dict[str, str]], dict] | None = None,
    min_interval: float = PROBE_MIN_INTERVAL_SECONDS,
    sleep_fn=sleep,
    use_cache: bool = True,
) -> dict:
    """对单个未命中大包条目执行限速媒体探测（支持永久缓存），并自动重算优先级、规则排除与完整命名路径。"""
    if not isinstance(item, dict):
        raise ValueError("探测请求参数无效")
    source_path = str(item.get("source_path") or "").strip()
    object_id = str(item.get("object_id") or "").strip()
    work_key = str(item.get("work_key") or "").strip()
    if not source_path or not object_id:
        raise ValueError("探测请求缺少 object_id 或 source_path")
    if not work_key:
        raise ValueError("该条目尚未识别出影视身份，无法按优先级规则组重算")

    probe, _ = _fetch_probe_for_item(
        store,
        item,
        config,
        stream_url_fn=stream_url_fn,
        ffprobe_fn=ffprobe_fn,
        min_interval=min_interval,
        sleep_fn=sleep_fn,
        use_cache=use_cache,
    )
    updated = _apply_probe_to_item(store, item, probe, config, adapter)

    updated["probe_failed"] = False
    updated["probe_error"] = ""
    latest_summary = None
    latest_job = get_latest_done_job(store, kind="package_screen")
    if latest_job and isinstance(latest_job.get("result"), dict):
        res_copy = dict(latest_job["result"])
        items_list = list(res_copy.get("items") or [])
        replaced = False
        for i, row in enumerate(items_list):
            if str(row.get("object_id") or "") == object_id:
                items_list[i] = updated
                replaced = True
                break
        if replaced:
            res_copy["items"] = items_list
            enriched = enrich_screening_with_executions(store, res_copy)
            if enriched is not None:
                update_job_result(store, latest_job["job_id"], enriched)
                latest_summary = enriched.get("summary")

    return {
        "item": updated,
        "probe": probe,
        "summary": latest_summary,
        "real_115_writes": 0,
    }


def run_safe_batch_probe(
    store,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    interval_seconds: float = BATCH_PROBE_INTERVAL_SECONDS,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    stream_url_fn: Callable[[str, str, str], tuple[str, dict[str, str]]] | None = None,
    ffprobe_fn: Callable[[str, dict[str, str]], dict] | None = None,
    sleep_fn=sleep,
    max_circuit_recoveries: int = 0,
    cooldown_schedule_seconds: tuple[int, ...] = CIRCUIT_COOLDOWN_SCHEDULE_SECONDS,
) -> dict:
    """串行安全批量探测：仅针对「库内缺失·未命中规则」条目，3.5s/个限速、命中永久缓存免请求、遇 115 限流/403 自动冷却退避续探（达到上限才停止）。"""
    latest_job = get_latest_done_job(store, kind="package_screen")
    if not latest_job or not isinstance(latest_job.get("result"), dict):
        raise ValueError("暂无已完成的大包筛选结果，请先点击「开始扫描筛选」")

    if ffprobe_fn is None:
        check_ffprobe_available()

    res_copy = dict(latest_job["result"])
    items_list = [dict(r) for r in (res_copy.get("items") or [])]
    candidate_indices = [
        idx for idx, row in enumerate(items_list)
        if not row.get("executed")
        and row.get("decision") == "KEEP_IN_PACKAGE"
        and row.get("work_key")
        and normalize_keep_reason_code(row) == "missing_unmatched"
        and not row.get("probed")
        and not row.get("probe_info")
        and not row.get("probe_failed")
    ]

    total = len(candidate_indices)
    groups = _group_candidates_for_sampling(items_list, candidate_indices, store)
    total_groups = len(groups)
    probed = 0
    probed_groups = 0
    sampled_files = 0
    cache_hits = 0
    promoted_add = 0
    promoted_upgrade = 0
    moved_excluded = 0
    still_unmatched = 0
    failed = 0
    failed_groups: list[dict[str, Any]] = []
    circuit_broken = False
    circuit_reason = ""
    circuit_recoveries = 0
    total_cooldown_seconds = 0
    stopped_by_user = False

    ledger_by_work, _ = _load_ledger_maps(store)
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
    schedule = tuple(max(0, int(s)) for s in (cooldown_schedule_seconds or CIRCUIT_COOLDOWN_SCHEDULE_SECONDS)) or (900,)
    max_rec = max(0, int(max_circuit_recoveries or 0))
    max_total_rec = max(max_rec, max_rec * 2)
    consecutive_breaks = 0
    fresh_success_since_break = 0

    def _flush_screen_result() -> dict | None:
        res_copy["items"] = items_list
        enriched = enrich_screening_with_executions(store, res_copy)
        if enriched is not None:
            update_job_result(store, latest_job["job_id"], enriched)
            return enriched.get("summary")
        return None

    def _record_outcome(upd: dict) -> None:
        nonlocal promoted_add, promoted_upgrade, moved_excluded, still_unmatched
        if upd["decision"] == "ADD":
            promoted_add += 1
        elif upd["decision"] == "UPGRADE":
            promoted_upgrade += 1
        elif upd.get("keep_reason_code") == "unrecognized_or_excluded":
            moved_excluded += 1
        else:
            still_unmatched += 1

    pos = 0
    while pos < total_groups:
        if cancel_event is not None and cancel_event.is_set():
            stopped_by_user = True
            break
        grp = groups[pos]
        g_seq = pos + 1
        sample_idx = grp["sample_idx"]
        row = items_list[sample_idx]
        name = str(row.get("name") or "")
        grp_size = len(grp["indices"])
        progress_snapshot = {
            "processed_files": probed,
            "total_files": total,
            "processed_groups": probed_groups,
            "total_groups": total_groups,
            "covered_files": probed,
            "recognized": promoted_add + promoted_upgrade,
            "unrecognized": failed,
            "cache_hits": cache_hits,
            "moved_excluded": moved_excluded,
            "circuit_recoveries": circuit_recoveries,
            "current_path": str(row.get("source_path") or ""),
        }
        if on_progress is not None:
            grp_note = f"（剧集同规格组 {grp_size} 集抽样）" if grp["is_tv_group"] else ""
            on_progress({
                **progress_snapshot,
                "cooldown_active": False,
                "message": f"正在安全探测第 {g_seq}/{total_groups} 组（已覆盖 {probed}/{total} 文件）{grp_note}：{name}",
            })
        try:
            probe, from_cache = _fetch_probe_for_item(
                store,
                row,
                config,
                stream_url_fn=stream_url_fn,
                ffprobe_fn=ffprobe_fn,
                min_interval=interval_seconds,
                sleep_fn=sleep_fn,
                cancel_event=cancel_event,
                use_cache=True,
            )
            updated_sample = _apply_probe_to_item(
                store,
                row,
                probe,
                config,
                adapter,
                ledger_by_work=ledger_by_work,
                rule_exclusions=rule_exclusions,
            )
            updated_sample["probe_method"] = "direct"
            updated_sample["probe_sample_source"] = ""
            updated_sample["probe_failed"] = False
            updated_sample["probe_error"] = ""
            items_list[sample_idx] = updated_sample
            probed += 1
            probed_groups += 1
            if from_cache:
                cache_hits += 1
            else:
                fresh_success_since_break += 1
                if fresh_success_since_break >= 10:
                    consecutive_breaks = 0
            _record_outcome(updated_sample)

            # 同规格剧集组其余分集按样本参数推导结论（保留各自 work_key/目标路径/现库对比，并明确标注抽样推导来源）
            sample_label = name or PurePosixPath(str(row.get("source_path") or "")).name
            for sib_idx in grp["indices"]:
                if sib_idx == sample_idx:
                    continue
                sib_row = items_list[sib_idx]
                upd_sib = _apply_probe_to_item(
                    store,
                    sib_row,
                    probe,
                    config,
                    adapter,
                    ledger_by_work=ledger_by_work,
                    rule_exclusions=rule_exclusions,
                )
                upd_sib["probe_method"] = "sampled"
                upd_sib["probe_sample_source"] = sample_label
                upd_sib["probe_failed"] = False
                upd_sib["probe_error"] = ""
                upd_sib["reason"] = f"{upd_sib.get('reason') or ''}（同组抽样代表集：{sample_label}）"
                items_list[sib_idx] = upd_sib
                probed += 1
                sampled_files += 1
                _record_outcome(upd_sib)

            _flush_screen_result()
            pos += 1
        except InterruptedError:
            stopped_by_user = True
            break
        except Exception as exc:
            err_msg = str(exc)
            if is_rate_limit_or_forbidden_error(err_msg):
                if consecutive_breaks < max_rec and circuit_recoveries < max_total_rec:
                    wait_sec = schedule[min(consecutive_breaks, len(schedule) - 1)]
                    consecutive_breaks += 1
                    circuit_recoveries += 1
                    fresh_success_since_break = 0
                    total_cooldown_seconds += wait_sec
                    resumed = _wait_circuit_cooldown(
                        wait_sec,
                        attempt=consecutive_breaks,
                        max_attempts=max_rec,
                        total_recoveries=circuit_recoveries,
                        max_total_recoveries=max_total_rec,
                        remaining_items=total_groups - pos,
                        err_reason=err_msg,
                        sleep_fn=sleep_fn,
                        cancel_event=cancel_event,
                        on_progress=on_progress,
                        progress_base=progress_snapshot,
                        flush_fn=_flush_screen_result,
                    )
                    if not resumed:
                        stopped_by_user = True
                        break
                    # 冷却结束，原地重试当前组并继续剩余池
                    continue
                failed += 1
                circuit_broken = True
                circuit_reason = err_msg
                break
            # 非限流探测失败：明确记录样本文件与具体原因并持久化到同组所有条目，
            # 与「真未探测」彻底区分，避免页面无提示且重复补跑陷入死循环
            clean_err = (err_msg or exc.__class__.__name__)[:300]
            sample_path = str(row.get("source_path") or "")
            sample_label = name or PurePosixPath(sample_path).name
            failed += 1
            if len(failed_groups) < 50:
                failed_groups.append({
                    "title": str(row.get("title") or sample_label),
                    "sample_name": sample_label,
                    "sample_path": sample_path,
                    "count": grp_size,
                    "reason": clean_err,
                })
            for g_idx in grp["indices"]:
                f_row = dict(items_list[g_idx])
                f_row["probe_failed"] = True
                f_row["probe_error"] = clean_err
                f_row["probe_sample_source"] = sample_label
                items_list[g_idx] = f_row
            _flush_screen_result()
            if on_progress is not None:
                on_progress({
                    **progress_snapshot,
                    "unrecognized": failed,
                    "failed_groups": failed_groups[:10],
                    "message": f"第 {g_seq}/{total_groups} 组探测失败（{sample_label}）：{clean_err}",
                })
            pos += 1

    final_summary = _flush_screen_result()
    return {
        "total_candidates": total,
        "total_groups": total_groups,
        "probed_groups": probed_groups,
        "sampled_files": sampled_files,
        "probed": probed,
        "cache_hits": cache_hits,
        "promoted_add": promoted_add,
        "promoted_upgrade": promoted_upgrade,
        "moved_excluded": moved_excluded,
        "still_unmatched": still_unmatched,
        "failed": failed,
        "failed_groups": failed_groups,
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
        "circuit_recoveries": circuit_recoveries,
        "total_cooldown_seconds": total_cooldown_seconds,
        "stopped": stopped_by_user,
        "summary": final_summary,
        "real_115_writes": 0,
    }


def _reapply_intra_package_dedup(items: list[dict]) -> None:
    """对重算/应用探测缓存后的 ADD/UPGRADE 条目再执行一次包内按 work_key 去重。"""
    groups: dict[str, list[dict]] = {}
    for row in items:
        wk = row.get("work_key")
        if wk and not row.get("executed") and row.get("decision") in ("ADD", "UPGRADE"):
            groups.setdefault(wk, []).append(row)
    for members in groups.values():
        if len(members) <= 1:
            continue
        winner = max(
            members,
            key=lambda it: (
                int(it.get("resolution") or 0),
                int((it.get("priority") or {}).get("pri_order") or 0),
                int(it.get("size") or 0),
            ),
        )
        w_res = resolution_label(int(winner.get("resolution") or 0))
        w_pri = str((winner.get("priority") or {}).get("label") or "未命中")
        for member in members:
            if member is winner:
                continue
            member["manual_target"] = member.get("target") or member.get("manual_target")
            member["decision"] = "KEEP_IN_PACKAGE"
            member["decision_label"] = "留在原大包"
            member["keep_reason_code"] = "duplicate_in_package"
            member["manual_eligible"] = True
            member["target"] = None
            member["staging_path"] = ""
            member["upgrade_compare"] = None
            member["replaced_by"] = winner.get("name", "")
            member["replaced_by_object_id"] = winner.get("object_id", "")
            member["reason"] = (
                f"大包内同作品存在更优版本，已被「{winner.get('name', '')}」（{w_res} / {w_pri}）替代，留在原大包"
            )


def _cached_row_to_raw_file(row: dict) -> dict:
    path = str(row.get("source_path") or row.get("path") or "")
    return {
        "id": str(row.get("object_id") or path),
        "object_id": str(row.get("object_id") or path),
        "provider_id": str(row.get("provider_id") or row.get("object_id") or ""),
        "pickcode": str(row.get("pickcode") or ""),
        "sha1": str(row.get("sha1") or "").lower(),
        "size": int(row.get("size") or 0),
        "name": str(row.get("name") or PurePosixPath(path).name),
        "path": path,
        "kind": "file",
        "vdi": row.get("vdi"),
    }


def recompute_cached_screening(
    store,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    source_paths: list[str] | None = None,
    recompute_all: bool = False,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
) -> dict:
    """免扫 115 重算：基于已缓存的大包文件清单与媒体探测缓存，重新执行识别、规则组求值、包内去重与 MP 目标路径计算。"""
    latest_job = get_latest_done_job(store, kind="package_screen")
    if not latest_job or not isinstance(latest_job.get("result"), dict):
        raise ValueError("暂无已缓存的大包筛选结果，请先点击「开始扫描筛选」")

    base_res = dict(latest_job["result"])
    existing_items = [dict(r) for r in (base_res.get("items") or [])]
    if not existing_items:
        raise ValueError("已缓存的大包筛选结果为空，请先点击「开始扫描筛选」")

    old_by_oid = {str(r.get("object_id") or ""): r for r in existing_items}
    old_by_path = {str(r.get("source_path") or ""): r for r in existing_items}
    ledger_by_work, _ = _load_ledger_maps(store)
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)

    def _apply_cached_probes(items: list[dict]) -> None:
        for i, row in enumerate(items):
            if not row.get("work_key"):
                continue
            old_row = old_by_oid.get(str(row.get("object_id") or "")) or old_by_path.get(str(row.get("source_path") or "")) or {}
            cached_probe = get_cached_probe(
                store,
                sha1=str(row.get("sha1") or ""),
                pickcode=str(row.get("pickcode") or ""),
                source_path=str(row.get("source_path") or ""),
            )
            probe_data = cached_probe or (old_row.get("probe_info") if isinstance(old_row.get("probe_info"), dict) else None)
            if probe_data:
                items[i] = _apply_probe_to_item(
                    store,
                    row,
                    probe_data,
                    config,
                    adapter,
                    ledger_by_work=ledger_by_work,
                    rule_exclusions=rule_exclusions,
                )

    if recompute_all:
        raw_files = [_cached_row_to_raw_file(r) for r in existing_items if r.get("source_path")]
        screened = screen_package_files(
            store, raw_files, config, adapter, on_progress=on_progress, cancel_event=cancel_event,
        )
        new_items = list(screened.get("items") or [])
        _apply_cached_probes(new_items)
        _reapply_intra_package_dedup(new_items)
        screened["items"] = new_items
        if base_res.get("scan"):
            screened["scan"] = base_res["scan"]
        enriched = enrich_screening_with_executions(store, screened) or screened
        update_job_result(store, latest_job["job_id"], enriched)
        clear_exec_gate_cache(store, latest_job["job_id"])
        return {
            "mode": "all",
            "recomputed": len(new_items),
            "result": enriched,
            "real_115_writes": 0,
        }

    target_paths = {str(p).strip() for p in (source_paths or []) if str(p).strip()}
    if not target_paths:
        raise ValueError("请提供非空的 source_paths 列表或指定 all=true")

    # 收集目标条目及同 work_key 兄弟条目以保持包内去重一致
    target_work_keys = {
        str(r.get("work_key") or "")
        for r in existing_items
        if str(r.get("source_path") or "") in target_paths and r.get("work_key")
    }
    subset_indices = [
        idx for idx, r in enumerate(existing_items)
        if str(r.get("source_path") or "") in target_paths
        or (r.get("work_key") and str(r.get("work_key")) in target_work_keys)
    ]
    if not subset_indices:
        raise ValueError("在已缓存的大包筛选结果中未找到指定文件")

    raw_subset = [_cached_row_to_raw_file(existing_items[idx]) for idx in subset_indices]
    screened_sub = screen_package_files(
        store, raw_subset, config, adapter, on_progress=on_progress, cancel_event=cancel_event,
    )
    sub_items = list(screened_sub.get("items") or [])
    _apply_cached_probes(sub_items)
    _reapply_intra_package_dedup(sub_items)

    by_oid_sub = {str(r.get("object_id") or ""): r for r in sub_items}
    by_path_sub = {str(r.get("source_path") or ""): r for r in sub_items}
    merged_items = list(existing_items)
    for idx in subset_indices:
        old_r = merged_items[idx]
        repl = by_oid_sub.get(str(old_r.get("object_id") or "")) or by_path_sub.get(str(old_r.get("source_path") or ""))
        if repl is not None:
            merged_items[idx] = repl

    base_res["items"] = merged_items
    base_res["rule_group"] = config.priority_rule_group
    enriched = enrich_screening_with_executions(store, base_res) or base_res
    update_job_result(store, latest_job["job_id"], enriched)
    clear_exec_gate_cache(store, latest_job["job_id"])
    return {
        "mode": "partial",
        "recomputed": len(subset_indices),
        "result": enriched,
        "real_115_writes": 0,
    }


def _probe_single_media_payload(
    store,
    *,
    cloud_path: str,
    pickcode: str = "",
    sha1: str = "",
    config: CoreLoopConfig,
    probe_fn: Callable[[dict], dict] | None = None,
    interval_seconds: float = PROBE_MIN_INTERVAL_SECONDS,
    sleep_fn=sleep,
    cancel_event=None,
) -> tuple[dict | None, bool, str]:
    """统一探测单个 115 视频文件：优先命中 core_probe_cache（零 115 请求），未命中才限速探测并落盘缓存。
    返回 (probe_dict, cache_hit, error_text)。若遇到 115 限流/403 抛出 RuntimeError 供上层熔断。
    """
    cached = get_cached_probe(store, sha1=sha1, pickcode=pickcode, source_path=cloud_path)
    if isinstance(cached, dict) and cached:
        return cached, True, ""

    if probe_fn is not None:
        raw_out = probe_fn({
            "source_path": cloud_path,
            "cloud_path": cloud_path,
            "pickcode": pickcode,
            "sha1": sha1,
            "name": PurePosixPath(cloud_path).name if cloud_path else "",
        })
        if isinstance(raw_out, dict):
            parsed = parse_ffprobe_json(raw_out) if "streams" in raw_out else dict(raw_out)
            save_cached_probe(store, sha1=sha1, pickcode=pickcode, source_path=cloud_path, probe=parsed)
            return parsed, False, ""
        return None, False, "媒体探测未返回有效结果"

    if not _enforce_probe_throttle(min_interval=interval_seconds, sleep_fn=sleep_fn, cancel_event=cancel_event):
        return None, False, "已收到停止信号"

    pc = _ensure_pickcode(config.u115_storage, cloud_path, pickcode)
    fname = PurePosixPath(cloud_path).name if cloud_path else "video.mkv"
    candidates = build_p115_probe_302_candidates(config, pc, fname)
    last_err = ""
    raw_json = None
    for url, headers, _label in candidates:
        try:
            raw_json = run_ffprobe_on_url(url, headers=headers)
            last_err = ""
            break
        except Exception as exc:
            last_err = str(exc)
            if is_rate_limit_or_forbidden_error(last_err):
                raise RuntimeError(f"115 限流/403 熔断：{last_err}") from exc

    if raw_json is None and config.u115_storage:
        try:
            url, headers = resolve_115_stream_url(config.u115_storage, cloud_path, pickcode=pc)
            raw_json = run_ffprobe_on_url(url, headers=headers)
            last_err = ""
        except Exception as exc:
            last_err = str(exc)
            if is_rate_limit_or_forbidden_error(last_err):
                raise RuntimeError(f"115 限流/403 熔断：{last_err}") from exc

    if raw_json is None:
        return None, False, last_err or "媒体探测失败"

    parsed = parse_ffprobe_json(raw_json)
    save_cached_probe(store, sha1=sha1, pickcode=pc or pickcode, source_path=cloud_path, probe=parsed)
    return parsed, False, ""


def run_actionable_verify_probe(
    store,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    interval_seconds: float = BATCH_PROBE_INTERVAL_SECONDS,
    sleep_fn=sleep,
    probe_fn: Callable[[dict], dict] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    max_circuit_recoveries: int = 0,
    cooldown_schedule_seconds: tuple[int, ...] = CIRCUIT_COOLDOWN_SCHEDULE_SECONDS,
) -> dict:
    """筛选阶段自动探测门：后台异步校验所有待新增/待洗版项的真实流参数（缓存+限速+熔断自动冷却恢复），
    与规则判定不一致（如纯 DV P5、假 4K）直接降回留在原大包并写明原因，实时持久化到筛选结果。
    """
    latest_job = get_latest_done_job(store, kind="package_screen")
    if not latest_job or not isinstance(latest_job.get("result"), dict):
        raise ValueError("尚未有已完成的大包筛选结果，请先执行一次「开始扫描筛选」")
    base_res = dict(latest_job["result"])
    items = list(base_res.get("items") or [])
    candidate_indices = [
        idx for idx, row in enumerate(items)
        if not row.get("executed")
        and row.get("decision") in ("ADD", "UPGRADE")
        and row.get("probe_verified") is not True
    ]
    total_candidates = len(candidate_indices)
    if total_candidates == 0:
        return {
            "scope": "actionable",
            "total_candidates": 0,
            "total_groups": 0,
            "probed_groups": 0,
            "sampled_files": 0,
            "probed": 0,
            "cache_hits": 0,
            "verified": 0,
            "demoted": 0,
            "failed": 0,
            "circuit_broken": False,
            "circuit_reason": "",
            "circuit_recoveries": 0,
            "total_cooldown_seconds": 0,
            "stopped": False,
            "real_115_writes": 0,
        }

    groups = _group_candidates_for_sampling(items, candidate_indices, store)
    total_groups = len(groups)
    ledger_by_work, _ = _load_ledger_maps(store)
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
    probed = 0
    probed_groups = 0
    sampled_files = 0
    cache_hits = 0
    verified = 0
    demoted = 0
    failed = 0
    circuit_broken = False
    circuit_reason = ""
    circuit_recoveries = 0
    total_cooldown_seconds = 0
    schedule = tuple(max(0, int(s)) for s in (cooldown_schedule_seconds or CIRCUIT_COOLDOWN_SCHEDULE_SECONDS)) or (900,)
    max_rec = max(0, int(max_circuit_recoveries or 0))
    max_total_rec = max(max_rec, max_rec * 2)
    consecutive_breaks = 0
    fresh_success_since_break = 0

    def _flush_screen_result() -> None:
        summary = compute_screening_summary(items)
        updated_res = {**base_res, "items": items, "summary": summary}
        update_job_result(store, latest_job["job_id"], updated_res)

    pos = 0
    while pos < total_groups:
        if cancel_event is not None and cancel_event.is_set():
            break
        grp = groups[pos]
        g_seq = pos + 1
        sample_idx = grp["sample_idx"]
        row = items[sample_idx]
        cpath = str(row.get("source_path") or "").strip()
        sample_name = str(row.get("name") or PurePosixPath(cpath).name)
        grp_size = len(grp["indices"])
        progress_snapshot = {
            "scope": "actionable",
            "processed_files": probed,
            "total_files": total_candidates,
            "processed_groups": probed_groups,
            "total_groups": total_groups,
            "covered_files": probed,
            "cache_hits": cache_hits,
            "recognized": verified,
            "moved_excluded": demoted,
            "circuit_recoveries": circuit_recoveries,
            "current_path": cpath,
        }
        if on_progress is not None:
            grp_note = f"（同规格剧集 {grp_size} 集抽样）" if grp["is_tv_group"] else ""
            on_progress({
                **progress_snapshot,
                "cooldown_active": False,
                "message": f"正在校验待入库第 {g_seq}/{total_groups} 组（已覆盖 {probed}/{total_candidates} 文件）{grp_note}：{sample_name}",
            })
        try:
            probe_data, hit, err_txt = _probe_single_media_payload(
                store,
                cloud_path=cpath,
                pickcode=str(row.get("pickcode") or ""),
                sha1=str(row.get("sha1") or ""),
                config=config,
                probe_fn=probe_fn,
                interval_seconds=interval_seconds,
                sleep_fn=sleep_fn,
                cancel_event=cancel_event,
            )
            if hit:
                cache_hits += 1
            if probe_data is None:
                # 样本探测失败：绝不整组放行，保持待校验并计失败（不污染同组其他集，留待下次或单集展开重探）
                failed += 1
                pos += 1
                continue
            probed += 1
            probed_groups += 1
            if not hit:
                fresh_success_since_break += 1
                if fresh_success_since_break >= 10:
                    consecutive_breaks = 0
            updated_sample = _apply_probe_to_item(
                store,
                row,
                probe_data,
                config,
                adapter,
                ledger_by_work=ledger_by_work,
                rule_exclusions=rule_exclusions,
            )
            updated_sample["probe_method"] = "direct"
            updated_sample["probe_sample_source"] = ""
            items[sample_idx] = updated_sample
            sample_passed = updated_sample.get("decision") in ("ADD", "UPGRADE")
            if sample_passed:
                verified += 1
            else:
                demoted += 1

            # 同规格剧集组其余分集推导：样本通过则逐集独立评估推导；样本不符则整组强制降级，绝不放行
            for sib_idx in grp["indices"]:
                if sib_idx == sample_idx:
                    continue
                sib_row = items[sib_idx]
                upd_sib = _apply_probe_to_item(
                    store,
                    sib_row,
                    probe_data,
                    config,
                    adapter,
                    ledger_by_work=ledger_by_work,
                    rule_exclusions=rule_exclusions,
                )
                if not sample_passed and upd_sib.get("decision") in ("ADD", "UPGRADE"):
                    upd_sib["decision"] = "KEEP_IN_PACKAGE"
                    upd_sib["decision_label"] = "留在原大包"
                    upd_sib["probe_verified"] = True
                    upd_sib["probe_verify_status"] = "demoted"
                    upd_sib["keep_reason_code"] = updated_sample.get("keep_reason_code") or "unrecognized_or_excluded"
                    upd_sib["manual_eligible"] = False
                    upd_sib["target"] = None
                    upd_sib["staging_path"] = ""
                    upd_sib["reason"] = f"同组抽样代表集「{sample_name}」实测不符（{updated_sample.get('reason') or ''}），整组已降回原大包"
                else:
                    upd_sib["reason"] = f"{upd_sib.get('reason') or ''}（同组抽样代表集：{sample_name}）"
                upd_sib["probe_method"] = "sampled"
                upd_sib["probe_sample_source"] = sample_name
                items[sib_idx] = upd_sib
                probed += 1
                sampled_files += 1
                if upd_sib.get("decision") in ("ADD", "UPGRADE"):
                    verified += 1
                else:
                    demoted += 1

            if probed_groups % 5 == 0:
                _flush_screen_result()
            pos += 1
        except RuntimeError as exc:
            err_msg = str(exc)
            if is_rate_limit_or_forbidden_error(err_msg):
                if consecutive_breaks < max_rec and circuit_recoveries < max_total_rec:
                    wait_sec = schedule[min(consecutive_breaks, len(schedule) - 1)]
                    consecutive_breaks += 1
                    circuit_recoveries += 1
                    fresh_success_since_break = 0
                    total_cooldown_seconds += wait_sec
                    resumed = _wait_circuit_cooldown(
                        wait_sec,
                        attempt=consecutive_breaks,
                        max_attempts=max_rec,
                        total_recoveries=circuit_recoveries,
                        max_total_recoveries=max_total_rec,
                        remaining_items=total_groups - pos,
                        err_reason=err_msg,
                        sleep_fn=sleep_fn,
                        cancel_event=cancel_event,
                        on_progress=on_progress,
                        progress_base=progress_snapshot,
                        flush_fn=_flush_screen_result,
                    )
                    if not resumed:
                        break
                    continue
                circuit_broken = True
                circuit_reason = err_msg
                break
            failed += 1
            pos += 1
        except Exception:
            failed += 1
            pos += 1

    _flush_screen_result()
    stopped = bool(cancel_event is not None and cancel_event.is_set())
    return {
        "scope": "actionable",
        "total_candidates": total_candidates,
        "total_groups": total_groups,
        "probed_groups": probed_groups,
        "sampled_files": sampled_files,
        "probed": probed,
        "cache_hits": cache_hits,
        "verified": verified,
        "demoted": demoted,
        "failed": failed,
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
        "circuit_recoveries": circuit_recoveries,
        "total_cooldown_seconds": total_cooldown_seconds,
        "stopped": stopped,
        "real_115_writes": 0,
    }


def load_cached_probes_for_tasks(
    store,
    tasks: list[dict],
    *,
    allow_legacy_dv: bool = False,
) -> dict[str, dict]:
    """按批次一次性批量预取 core_probe_cache（1 次 SQLite IN 查询替代每集 2 次冷查询）。"""
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        for k in _build_probe_cache_keys(
            sha1=str(t.get("sha1") or ""),
            pickcode=str(t.get("pickcode") or ""),
            source_path=str(t.get("source_path") or ""),
        ):
            if k not in seen_keys:
                seen_keys.add(k)
                all_keys.append(k)
    if not all_keys:
        return {}
    result: dict[str, dict] = {}
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_probe_cache'"
        ).fetchone()
        if not exists:
            return {}
        for i in range(0, len(all_keys), 400):
            chunk = all_keys[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"SELECT cache_key, probe_json FROM core_probe_cache WHERE cache_key IN ({ph})",
                chunk,
            ).fetchall()
            for row in rows:
                ck = str(row["cache_key"] or "")
                pj = row["probe_json"]
                if not ck or not pj:
                    continue
                try:
                    data = json.loads(pj)
                    if isinstance(data, dict):
                        if not allow_legacy_dv and is_legacy_dv_probe_cache(data):
                            continue
                        result[ck] = data
                except Exception:
                    continue
    return result


def lookup_prefetched_probe(
    prefetched: dict[str, dict] | None,
    *,
    sha1: str = "",
    pickcode: str = "",
    source_path: str = "",
) -> dict | None:
    if not prefetched:
        return None
    for k in _build_probe_cache_keys(sha1=sha1, pickcode=pickcode, source_path=source_path):
        hit = prefetched.get(k)
        if isinstance(hit, dict) and hit:
            return hit
    return None


def verify_task_before_live_execute(
    store,
    task: dict,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    probe_fn: Callable[[dict], dict] | None = None,
    ledger_by_work: dict[str, dict] | None = None,
    rule_exclusions: set[str] | None = None,
    cancel_event=None,
    prefetched_probe_cache: dict[str, dict] | None = None,
) -> tuple[bool, str, dict | None]:
    """真实执行前强制探测门：校验真实分辨率/编码/DV Profile，与规则判定不一致（如纯 DV P5、假 4K）时拦截留在大包。"""
    source_path = str(task.get("source_path") or "").strip()
    pickcode = str(task.get("pickcode") or "").strip()
    sha1 = str(task.get("sha1") or "").strip()

    # 若任务已在筛选/抽样阶段完成有效媒体探测（如剧集同规格抽样推导，且非旧版无 profile 的 DV 缓存），
    # 优先复用已有 probe_info（仍完整执行下方 _apply_probe_to_item 规则与纯 DV P5 硬守卫），避免对 47,000+ 抽样分集逐集重跑 115 直链 + ffprobe。
    probe_data = None
    probe_err = ""
    if probe_fn is None:
        if prefetched_probe_cache is not None:
            cached = lookup_prefetched_probe(
                prefetched_probe_cache, sha1=sha1, pickcode=pickcode, source_path=source_path,
            )
        else:
            cached = get_cached_probe(store, sha1=sha1, pickcode=pickcode, source_path=source_path)
        if isinstance(cached, dict) and cached:
            probe_data = cached
        elif (
            task.get("probe_verified") is True
            and isinstance(task.get("probe_info"), dict)
            and task["probe_info"]
            and not is_legacy_dv_probe_cache(task["probe_info"])
        ):
            probe_data = dict(task["probe_info"])

    if probe_data is None:
        probe_data, _cache_hit, probe_err = _probe_single_media_payload(
            store,
            cloud_path=source_path,
            pickcode=pickcode,
            sha1=sha1,
            config=config,
            probe_fn=probe_fn,
            interval_seconds=PROBE_MIN_INTERVAL_SECONDS,
            cancel_event=cancel_event,
        )
    if probe_data is None:
        return False, f"执行前强制探测未通过（无法确认真实流参数）：{probe_err}", None

    updated = _apply_probe_to_item(
        store,
        task,
        probe_data,
        config,
        adapter,
        ledger_by_work=ledger_by_work,
        rule_exclusions=rule_exclusions,
        skip_target_recommend=True,
    )
    new_decision = str(updated.get("decision") or "")
    if new_decision not in ("ADD", "UPGRADE"):
        reason = str(updated.get("reason") or "真实媒体流参数与规则判定不一致")
        return False, f"执行前探测门拦截：{reason}", updated
    return True, "", updated


def sweep_pure_dv_in_latest_screening(
    store,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
) -> dict:
    """存量纯 DV P5 零请求清扫：仅利用已有 probe_info 与本地 core_probe_cache，
    将最近已完成大包筛选结果中被父目录标签误放行的纯 DV P5（ADD/UPGRADE）无条件降回规则排除栏，绝不请求 115。
    """
    latest_job = get_latest_done_job(store, kind="package_screen")
    if not latest_job or not isinstance(latest_job.get("result"), dict):
        return {"swept": False, "demoted_count": 0, "demoted_object_ids": [], "real_115_writes": 0}
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
    if "dolby" not in rule_exclusions and "dolby_pure" not in rule_exclusions:
        return {"swept": False, "demoted_count": 0, "demoted_object_ids": [], "real_115_writes": 0}

    base_res = dict(latest_job["result"])
    items = [dict(r) for r in (base_res.get("items") or [])]
    ledger_by_work, _ = _load_ledger_maps(store)
    demoted_ids: list[str] = []

    for idx, row in enumerate(items):
        if row.get("executed"):
            continue
        is_actionable = row.get("decision") in ("ADD", "UPGRADE")
        is_manual_keep = row.get("decision") == "KEEP_IN_PACKAGE" and bool(row.get("manual_eligible"))
        if not is_actionable and not is_manual_keep:
            continue
        pinfo = row.get("probe_info") if isinstance(row.get("probe_info"), dict) else None
        if pinfo is None:
            pinfo = get_cached_probe(
                store,
                sha1=str(row.get("sha1") or ""),
                pickcode=str(row.get("pickcode") or ""),
                source_path=str(row.get("source_path") or ""),
            )
        if not isinstance(pinfo, dict):
            continue
        must_demote = (
            is_pure_dolby_vision_probe(pinfo)
            or (bool(pinfo.get("dolby_vision")) and "dolby" in rule_exclusions)
        )
        if not must_demote:
            continue
        updated = _apply_probe_to_item(
            store,
            row,
            pinfo,
            config,
            adapter,
            ledger_by_work=ledger_by_work,
            rule_exclusions=rule_exclusions,
        )
        items[idx] = updated
        demoted_ids.append(str(row.get("object_id") or row.get("source_path") or idx))

    if demoted_ids:
        base_res["items"] = items
        base_res["pure_dv_sweep"] = {
            "demoted_count": len(demoted_ids),
            "demoted_object_ids": demoted_ids[:200],
            "real_115_writes": 0,
        }
        enriched = enrich_screening_with_executions(store, base_res)
        if enriched is not None:
            enriched["pure_dv_sweep"] = base_res["pure_dv_sweep"]
            update_job_result(store, latest_job["job_id"], enriched)

    return {
        "swept": True,
        "demoted_count": len(demoted_ids),
        "demoted_object_ids": demoted_ids,
        "real_115_writes": 0,
    }


def audit_library_pure_dv(
    store,
    config: CoreLoopConfig,
    *,
    limit: int = 0,
    interval_seconds: float = BATCH_PROBE_INTERVAL_SECONDS,
    sleep_fn=sleep,
    probe_fn: Callable[[dict], dict] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event=None,
    max_circuit_recoveries: int = 0,
    cooldown_schedule_seconds: tuple[int, ...] = CIRCUIT_COOLDOWN_SCHEDULE_SECONDS,
) -> dict:
    """已入库漏网检查（纯只读报告）：扫描 core_library_ledger，复用缓存+限速直链读头检出纯 DV Profile 5 清单，绝不自动删除或替换。"""
    with store.read() as db:
        has_ledger = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_library_ledger'"
        ).fetchone()
        if not has_ledger:
            rows: list[dict] = []
        else:
            sql = """
                SELECT work_key, media_type, tmdb_id, title, year, season, episode,
                       pickcode, sha1, size, cloud_path
                FROM core_library_ledger
                WHERE cloud_path <> ''
                ORDER BY updated_at DESC
            """
            if int(limit or 0) > 0:
                rows = [dict(r) for r in db.execute(sql + " LIMIT ?", (int(limit),)).fetchall()]
            else:
                rows = [dict(r) for r in db.execute(sql).fetchall()]

    total = len(rows)
    checked = 0
    cache_hits = 0
    errors = 0
    pure_dv_items: list[dict] = []
    circuit_broken = False
    circuit_reason = ""
    circuit_recoveries = 0
    total_cooldown_seconds = 0
    schedule = tuple(max(0, int(s)) for s in (cooldown_schedule_seconds or CIRCUIT_COOLDOWN_SCHEDULE_SECONDS)) or (900,)
    max_rec = max(0, int(max_circuit_recoveries or 0))
    max_total_rec = max(max_rec, max_rec * 2)
    consecutive_breaks = 0
    fresh_success_since_break = 0

    pos = 0
    while pos < total:
        if cancel_event is not None and cancel_event.is_set():
            break
        row = rows[pos]
        seq = pos + 1
        cpath = str(row.get("cloud_path") or "").strip()
        progress_snapshot = {
            "processed_files": seq - 1,
            "total_files": total,
            "cache_hits": cache_hits,
            "pure_dv_found": len(pure_dv_items),
            "circuit_recoveries": circuit_recoveries,
            "current_path": cpath,
        }
        if on_progress is not None:
            on_progress({
                **progress_snapshot,
                "cooldown_active": False,
                "message": f"正在检查已入库纯 DV P5 漏网 ({seq}/{total})：{row.get('title') or PurePosixPath(cpath).name}",
            })
        try:
            probe_data, hit, err_txt = _probe_single_media_payload(
                store,
                cloud_path=cpath,
                pickcode=str(row.get("pickcode") or ""),
                sha1=str(row.get("sha1") or ""),
                config=config,
                probe_fn=probe_fn,
                interval_seconds=interval_seconds,
                sleep_fn=sleep_fn,
                cancel_event=cancel_event,
            )
            if hit:
                cache_hits += 1
            if probe_data is None:
                errors += 1
                pos += 1
                continue
            checked += 1
            if not hit:
                fresh_success_since_break += 1
                if fresh_success_since_break >= 10:
                    consecutive_breaks = 0
            if is_pure_dolby_vision_probe(probe_data):
                prof = probe_data.get("dv_profile")
                compat = probe_data.get("dv_bl_signal_compatibility_id")
                pure_dv_items.append({
                    "work_key": str(row.get("work_key") or ""),
                    "media_type": str(row.get("media_type") or "movie"),
                    "tmdb_id": str(row.get("tmdb_id") or ""),
                    "title": str(row.get("title") or PurePosixPath(cpath).stem),
                    "year": row.get("year"),
                    "season": row.get("season"),
                    "episode": row.get("episode"),
                    "cloud_path": cpath,
                    "dv_profile": prof,
                    "dv_bl_signal_compatibility_id": compat,
                    "profile_label": (
                        f"Profile {prof} (compat={compat})" if (prof is not None and compat is not None)
                        else (f"Profile {prof}" if prof is not None else "纯杜比视界(无HDR)")
                    ),
                    "resolution_label": str(probe_data.get("resolution_label") or ""),
                    "codec_tag": str(probe_data.get("codec_tag") or ""),
                })
            pos += 1
        except RuntimeError as exc:
            err_msg = str(exc)
            if is_rate_limit_or_forbidden_error(err_msg):
                if consecutive_breaks < max_rec and circuit_recoveries < max_total_rec:
                    wait_sec = schedule[min(consecutive_breaks, len(schedule) - 1)]
                    consecutive_breaks += 1
                    circuit_recoveries += 1
                    fresh_success_since_break = 0
                    total_cooldown_seconds += wait_sec
                    resumed = _wait_circuit_cooldown(
                        wait_sec,
                        attempt=consecutive_breaks,
                        max_attempts=max_rec,
                        total_recoveries=circuit_recoveries,
                        max_total_recoveries=max_total_rec,
                        remaining_items=total - pos,
                        err_reason=err_msg,
                        sleep_fn=sleep_fn,
                        cancel_event=cancel_event,
                        on_progress=on_progress,
                        progress_base=progress_snapshot,
                    )
                    if not resumed:
                        break
                    continue
                circuit_broken = True
                circuit_reason = err_msg
                break
            errors += 1
            pos += 1
        except Exception:
            errors += 1
            pos += 1

    stopped = bool(cancel_event is not None and cancel_event.is_set())
    return {
        "total": total,
        "checked": checked,
        "cache_hits": cache_hits,
        "errors": errors,
        "pure_dv_count": len(pure_dv_items),
        "pure_dv_items": pure_dv_items,
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
        "circuit_recoveries": circuit_recoveries,
        "total_cooldown_seconds": total_cooldown_seconds,
        "stopped": stopped,
        "real_115_writes": 0,
    }


# 注册执行前强制探测门钩子至 core_executor（避免循环导入）
_core_executor_mod._PRE_EXEC_PROBE_HOOK = verify_task_before_live_execute
_core_executor_mod._GET_CACHED_PROBE_HOOK = get_cached_probe
_core_executor_mod._LOAD_CACHED_PROBES_BATCH_HOOK = load_cached_probes_for_tasks
_core_executor_mod._LOOKUP_PREFETCHED_PROBE_HOOK = lookup_prefetched_probe
_core_executor_mod._IS_RATE_LIMIT_HOOK = is_rate_limit_or_forbidden_error
