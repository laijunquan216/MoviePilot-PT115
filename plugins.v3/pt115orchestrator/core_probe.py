"""第三层按需手动媒体探测（严格防风控：仅单文件人工触发、内置限速、ffprobe 读取真实流信息并重算优先级）。"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import threading
from time import monotonic, sleep
from typing import Callable

from .core_config import CoreLoopConfig
from .core_executor import enrich_screening_with_executions
from .core_jobs import get_latest_done_job, update_job_result
from .core_ledger import (
    _evaluate_priority_with_compat,
    _load_ledger_maps,
    _pick_library_root,
    _resolve_u115_storage_id,
    extract_resolution,
    resolution_label,
)
from .core_mp_adapter import MPNativeAdapter

PROBE_MIN_INTERVAL_SECONDS = 2.0
PROBE_TIMEOUT_SECONDS = 25

_PROBE_LOCK = threading.Lock()
_LAST_PROBE_TS = 0.0

_CHINESE_SUB_MARKERS = ("chi", "zho", "zh", "chs", "cht", "cmn", "中文", "简体", "繁体", "中字", "国语")


def check_ffprobe_available() -> str:
    """检查宿主环境是否安装 ffprobe；未安装时给出明确中文提示。"""
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError(
            "宿主环境未安装 ffprobe，无法执行媒体探测（请在 MoviePilot 容器内安装 ffmpeg 后重试）"
        )
    return exe


def _enforce_probe_throttle(*, min_interval: float = PROBE_MIN_INTERVAL_SECONDS, sleep_fn=sleep) -> None:
    global _LAST_PROBE_TS
    with _PROBE_LOCK:
        now = monotonic()
        wait = float(min_interval) - (now - _LAST_PROBE_TS)
        if _LAST_PROBE_TS > 0 and wait > 0:
            sleep_fn(wait)
        _LAST_PROBE_TS = monotonic()


def resolve_115_stream_url(storage_id: str, cloud_path: str, pickcode: str = "") -> tuple[str, dict[str, str]]:
    """通过 MP 原生 U115 存储客户端获取单个文件的临时直链与请求头（仅按需单文件调用）。"""
    resolved_storage = _resolve_u115_storage_id(storage_id)
    if not resolved_storage:
        raise ValueError("未配置 115 存储实例，无法获取文件直链")
    from app.core.module import ModuleManager
    from app.schemas.file import FileItem

    file_item = FileItem(
        storage=resolved_storage,
        path=str(cloud_path or ""),
        pickcode=str(pickcode or ""),
        type="file",
    )
    module = ModuleManager().get_running_module("StorageModule")
    storage_client = None
    if module is not None:
        get_storage = getattr(module, "get_storage", None)
        if callable(get_storage):
            storage_client = get_storage(resolved_storage)
        if storage_client is None:
            storages_map = getattr(module, "_storages", None) or {}
            storage_client = storages_map.get(resolved_storage)
    if storage_client is None or not hasattr(storage_client, "get_stream_url"):
        raise RuntimeError("当前 115 存储客户端不支持按需获取直链（请确认 MoviePilot 已登录 115 存储）")
    res = storage_client.get_stream_url(file_item)
    if not res or not res[0]:
        raise RuntimeError("获取 115 文件直链失败（可能触发限流或文件不存在，请稍后重试）")
    url, headers = res[0], (res[1] if len(res) > 1 and isinstance(res[1], dict) else {})
    return str(url), {str(k): str(v) for k, v in headers.items()}


def run_ffprobe_on_url(url: str, headers: dict[str, str] | None = None, *, timeout: int = PROBE_TIMEOUT_SECONDS) -> dict:
    """调用 ffprobe 读取远程媒体流元信息（仅拉取头部封装数据，不下载整部视频）。"""
    exe = check_ffprobe_available()
    cmd = [
        exe,
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
    ]
    if headers:
        header_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k and v)
        if header_lines:
            cmd.extend(["-headers", header_lines])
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
) -> dict:
    """对单个未命中大包条目执行限速 115 直链 + ffprobe 真实媒体探测，并自动重算优先级与三态决策。"""
    if not isinstance(item, dict):
        raise ValueError("探测请求参数无效")
    source_path = str(item.get("source_path") or "").strip()
    name = str(item.get("name") or PurePosixPath(source_path).name).strip()
    object_id = str(item.get("object_id") or "").strip()
    pickcode = str(item.get("pickcode") or "").strip()
    work_key = str(item.get("work_key") or "").strip()
    if not source_path or not object_id:
        raise ValueError("探测请求缺少 object_id 或 source_path")
    if not work_key:
        raise ValueError("该条目尚未识别出影视身份，无法按优先级规则组重算")

    if ffprobe_fn is None:
        check_ffprobe_available()
    _enforce_probe_throttle(min_interval=min_interval, sleep_fn=sleep_fn)

    url_resolver = stream_url_fn or resolve_115_stream_url
    probe_runner = ffprobe_fn or run_ffprobe_on_url
    stream_url, headers = url_resolver(config.u115_storage, source_path, pickcode)
    raw_probe = probe_runner(stream_url, headers)
    probe = parse_ffprobe_json(raw_probe)

    ledger_by_work, _ = _load_ledger_maps(store)
    existing = ledger_by_work.get(work_key) or item.get("existing")
    size = int(item.get("size") or 0)
    parent_name = PurePosixPath(source_path).parent.name
    probed_res = int(probe["resolution"] or 0) or extract_resolution(source_path)
    probed_name = f"{name} {probe['synthesized_tags']}".strip() if probe["synthesized_tags"] else name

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
    target_info = (
        item.get("target")
        or item.get("manual_target")
        or adapter.recommend_target(source_path, rec_stub, library_root=lib_root, existing_paths=existing_cloud_paths)
    )

    updated = dict(item)
    updated["probe_info"] = probe
    updated["resolution"] = probed_res
    updated["resolution_label"] = resolution_label(probed_res)
    updated["existing"] = existing
    updated["priority"] = prio

    probe_desc_parts = [probe["resolution_label"]]
    if probe["codec_tag"]:
        probe_desc_parts.append(probe["codec_tag"])
    if probe["dolby_vision"]:
        probe_desc_parts.append("杜比视界")
    elif probe["hdr"]:
        probe_desc_parts.append("HDR")
    if probe["has_chinese_sub"]:
        probe_desc_parts.append("内封中字")
    probe_summary = " / ".join(p for p in probe_desc_parts if p and p != "未知分辨率") or "已探测"

    if not prio:
        updated["decision"] = "KEEP_IN_PACKAGE"
        updated["decision_label"] = "留在原大包"
        updated["keep_reason_code"] = "missing_unmatched" if existing is None else "not_better_than_library"
        updated["manual_eligible"] = True
        updated["target"] = None
        updated["manual_target"] = target_info
        updated["staging_path"] = ""
        updated["upgrade_compare"] = None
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

    # 持久化回写至最新已完成的 package_screen 任务，确保刷新页面不丢失探测结果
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
