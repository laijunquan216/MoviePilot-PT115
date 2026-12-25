"""第三层按需手动媒体探测与批量安全探测（SQLite 永久缓存 + 串行限速 3.5s/个 + 115 限流/403 自动熔断）。"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import threading
from time import monotonic, sleep, time
from typing import Callable

from .core_config import CoreLoopConfig
from .core_executor import build_p115_strm_url, enrich_screening_with_executions
from .core_jobs import get_latest_done_job, update_job_result
from .core_ledger import (
    _evaluate_priority_with_compat,
    _load_ledger_maps,
    _pick_library_root,
    _resolve_u115_storage_id,
    detect_rule_group_exclusions,
    extract_resolution,
    normalize_keep_reason_code,
    resolution_label,
    screen_package_files,
)
from .core_mp_adapter import MPNativeAdapter

PROBE_MIN_INTERVAL_SECONDS = 2.0
BATCH_PROBE_INTERVAL_SECONDS = 3.5
PROBE_TIMEOUT_SECONDS = 25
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


def get_cached_probe(store, *, sha1: str = "", pickcode: str = "", source_path: str = "") -> dict | None:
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
                        return data
                except Exception:
                    continue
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
    """从 ffprobe JSON 中提取真实分辨率、视频编码、杜比视界/HDR 与内封中文字幕信息。"""
    streams = payload.get("streams") if isinstance(payload, dict) else []
    if not isinstance(streams, list):
        streams = []

    width = 0
    height = 0
    codec = ""
    dolby_vision = False
    hdr = False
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
                hdr = True
            for sd in (stream.get("side_data_list") or []):
                if not isinstance(sd, dict):
                    continue
                sd_type = str(sd.get("side_data_type") or "").lower()
                if "dovi" in sd_type or "dolby vision" in sd_type:
                    dolby_vision = True
                    hdr = True
            codec_tag_str = str(stream.get("codec_tag_string") or "").lower()
            if codec_tag_str.startswith(("dvhe", "dvh1", "dva1", "dvav")):
                dolby_vision = True
                hdr = True
        elif stype == "subtitle":
            tags = stream.get("tags") or {}
            lang = str(tags.get("language") or "").strip().lower()
            title = str(tags.get("title") or "").strip().lower()
            combined = f"{lang} {title}".strip()
            if lang and lang not in subtitle_langs:
                subtitle_langs.append(lang)
            if any(marker in combined for marker in _CHINESE_SUB_MARKERS):
                has_chinese_sub = True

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
    if dolby_vision:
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
        "hdr": hdr,
        "has_chinese_sub": has_chinese_sub,
        "subtitle_langs": subtitle_langs,
        "synthesized_tags": " ".join(tags),
    }


def _apply_probe_to_item(
    store,
    item: dict,
    probe: dict,
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    ledger_by_work: dict[str, dict] | None = None,
    rule_exclusions: set[str] | None = None,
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
    parent_name = PurePosixPath(source_path).parent.name
    probed_res = int(probe.get("resolution") or 0) or extract_resolution(source_path)
    probed_name = f"{name} {probe.get('synthesized_tags', '')}".strip()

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
    if probe.get("dolby_vision"):
        probe_desc_parts.append("杜比视界")
    elif probe.get("hdr"):
        probe_desc_parts.append("HDR")
    if probe.get("has_chinese_sub"):
        probe_desc_parts.append("内封中字")
    probe_summary = " / ".join(p for p in probe_desc_parts if p and p != "未知分辨率") or "已探测"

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
        updated["target"] = None
        updated["manual_target"] = target_info
        updated["staging_path"] = ""
        updated["upgrade_compare"] = None
        if probe.get("dolby_vision") and "dolby" in rule_exclusions:
            updated["keep_reason_code"] = "unrecognized_or_excluded"
            updated["manual_eligible"] = False
            updated["reason"] = (
                f"媒体探测检出杜比视界（{probe_summary}），触发规则组「{config.priority_rule_group}」排除项（!DOLBY），已自动移入规则排除栏"
            )
        else:
            updated["keep_reason_code"] = "missing_unmatched" if existing is None else "not_better_than_library"
            updated["manual_eligible"] = True
            updated["reason"] = (
                f"媒体探测（{probe_summary}）后仍未命中优先级规则组「{config.priority_rule_group}」，留在原大包（可手动勾选强行迁移）"
            )
    elif existing is None:
        updated["decision"] = "ADD"
        updated["decision_label"] = "新增入库"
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
) -> dict:
    """串行安全批量探测：仅针对「库内缺失·未命中规则」条目，3.5s/个限速、命中永久缓存免请求、遇 115 限流/403 立即熔断。"""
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
    ]

    total = len(candidate_indices)
    probed = 0
    cache_hits = 0
    promoted_add = 0
    promoted_upgrade = 0
    moved_excluded = 0
    still_unmatched = 0
    failed = 0
    circuit_broken = False
    circuit_reason = ""
    stopped_by_user = False

    ledger_by_work, _ = _load_ledger_maps(store)
    rule_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)

    def _flush_screen_result() -> dict | None:
        res_copy["items"] = items_list
        enriched = enrich_screening_with_executions(store, res_copy)
        if enriched is not None:
            update_job_result(store, latest_job["job_id"], enriched)
            return enriched.get("summary")
        return None

    for seq, idx in enumerate(candidate_indices, 1):
        if cancel_event is not None and cancel_event.is_set():
            stopped_by_user = True
            break
        row = items_list[idx]
        name = str(row.get("name") or "")
        if on_progress is not None:
            on_progress({
                "processed_files": seq - 1,
                "total_files": total,
                "recognized": promoted_add + promoted_upgrade,
                "unrecognized": failed,
                "cache_hits": cache_hits,
                "moved_excluded": moved_excluded,
                "current_path": str(row.get("source_path") or ""),
                "message": f"正在安全探测 ({seq}/{total}，串行限速 {interval_seconds:.1f}s/个)：{name}",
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
            updated = _apply_probe_to_item(
                store,
                row,
                probe,
                config,
                adapter,
                ledger_by_work=ledger_by_work,
                rule_exclusions=rule_exclusions,
            )
            items_list[idx] = updated
            probed += 1
            if from_cache:
                cache_hits += 1
            if updated["decision"] == "ADD":
                promoted_add += 1
            elif updated["decision"] == "UPGRADE":
                promoted_upgrade += 1
            elif updated.get("keep_reason_code") == "unrecognized_or_excluded":
                moved_excluded += 1
            else:
                still_unmatched += 1
            _flush_screen_result()
        except InterruptedError:
            stopped_by_user = True
            break
        except Exception as exc:
            err_msg = str(exc)
            failed += 1
            if is_rate_limit_or_forbidden_error(err_msg):
                circuit_broken = True
                circuit_reason = err_msg
                break

    final_summary = _flush_screen_result()
    return {
        "total_candidates": total,
        "probed": probed,
        "cache_hits": cache_hits,
        "promoted_add": promoted_add,
        "promoted_upgrade": promoted_upgrade,
        "moved_excluded": moved_excluded,
        "still_unmatched": still_unmatched,
        "failed": failed,
        "circuit_broken": circuit_broken,
        "circuit_reason": circuit_reason,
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
    return {
        "mode": "partial",
        "recomputed": len(subset_indices),
        "result": enriched,
        "real_115_writes": 0,
    }
