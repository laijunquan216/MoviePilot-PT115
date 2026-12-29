"""V0.6 核心闭环执行引擎：115 转移重命名 + 洗版暂存 + P115StrmHelper 兼容 STRM + MP 刮削 + 逆序回滚。

安全硬门禁：
- REAL_115_WRITE_ENABLED 默认恒为 False；开发与离线/双宿主验收期间真实 115 写入恒为 0。
- 洗版旧文件仅移入用户配置的 u115_staging_root 暂存区，绝不硬删除任何源文件。
- 任一步骤失败自动逆序回滚，且支持按 run_id 事后一键逆序回滚并持久化至 SQLite。
"""
from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from typing import Final
import unicodedata
from urllib.parse import quote
from uuid import uuid4

from .cloud_verify import REDIRECT_PATH, parse_origin
from .core_config import CoreLoopConfig
from .core_jobs import (
    get_job,
    get_latest_done_job,
    mark_screen_items_executed_incremental,
    update_job_result,
)
from .core_ledger import (
    _LEDGER_DDL,
    _load_ledger_map_for_works,
    _load_ledger_maps,
    invalidate_library_ledger_cache,
    _pick_library_root,
    compute_local_strm_path,
    compute_screening_summary,
    detect_rule_group_exclusions,
    ensure_ledger_schema,
    infer_directory_categories,
    normalize_keep_reason_code,
)

# 由 core_probe 在加载时注册，避免循环导入与离线动态加载相对导入失败
_PRE_EXEC_PROBE_HOOK = None
_GET_CACHED_PROBE_HOOK = None
_LOAD_CACHED_PROBES_BATCH_HOOK = None
_LOOKUP_PREFETCHED_PROBE_HOOK = None
_IS_RATE_LIMIT_HOOK = None
from .core_mp_adapter import MPNativeAdapter, normalize_lower_ext

_PICKCODE_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_logger = logging.getLogger(__name__)
_MAX_CACHE_ENTRIES: Final[int] = 2000
# 仅凭 115 明确错误文案关键词判定重名冲突；20004 在 115 开放接口中表示「文件/记录不存在」，严禁归入重名冲突
_NAME_CONFLICT_KEYWORDS: Final[tuple[str, ...]] = (
    "已存在", "重名", "同名", "already exist", "file exist", "duplicate", "name exist",
)


class _AcceptAllErrorCodes:
    """配合 U115Pan._request_api 的 accepted_codes，返回完整 115 业务响应字典以捕获真实错误码与 message。"""

    def __contains__(self, _item: object) -> bool:
        return True


_ACCEPT_ALL_ERROR_CODES = _AcceptAllErrorCodes()


class NameConflictBlockedError(RuntimeError):
    """115 重命名因目标同名冲突被拒绝（文件已移回大包，应标 blocked 而非真失败）。"""


def _log_mp(level: str, msg: str, *args) -> None:
    """双路输出至标准 logger 与 MoviePilot 宿主 app.log.logger，确保生产日志在 moviepilot.log 与 docker logs 可见。"""
    try:
        formatted = (msg % args) if args else str(msg)
    except Exception:
        formatted = f"{msg} {args}"
    log_fn = getattr(_logger, level, None) or _logger.info
    log_fn(formatted)
    try:
        from app.log import logger as mp_logger

        mp_fn = getattr(mp_logger, level, None) or getattr(mp_logger, "info", None)
        if callable(mp_fn):
            mp_fn(formatted)
    except Exception:
        pass


def _norm_cloud_name(name: str) -> str:
    """云端文件名统一 Unicode NFC 正规化 + 大小写折叠，用于严格碰撞比对与目录缓存索引。"""
    return unicodedata.normalize("NFC", str(name or "").strip()).casefold()


def _bounded_cache_set(cache: dict, key, value, *, limit: int = _MAX_CACHE_ENTRIES) -> None:
    if key in cache:
        cache[key] = value
        return
    if len(cache) >= limit:
        # 逐出最早插入的 10% 键，避免大批量任务下缓存无限增长，同时保留当前活跃季
        drop_n = max(1, limit // 10)
        for old_k in list(cache.keys())[:drop_n]:
            cache.pop(old_k, None)
    cache[key] = value


def _supports_accepted_codes(fn) -> bool:
    if not callable(fn):
        return False
    try:
        sig = inspect.signature(fn)
        return "accepted_codes" in sig.parameters
    except (TypeError, ValueError):
        return False


def _format_115_error(resp: object, fallback: str = "无响应/网络或冷却") -> tuple[int | None, str, str]:
    """从 115 响应字典中提取 (code, message, formatted_detail)。"""
    if not isinstance(resp, dict):
        return None, fallback, fallback
    raw_code = resp.get("code")
    if raw_code is None:
        raw_code = resp.get("errno")
    code_int: int | None = None
    if raw_code is not None and str(raw_code).strip().lstrip("-").isdigit():
        code_int = int(str(raw_code).strip())
    msg = str(resp.get("message") or resp.get("error") or resp.get("msg") or "").strip()
    if code_int is not None and msg:
        detail = f"code={code_int}, message={msg}"
    elif code_int is not None:
        detail = f"code={code_int}"
    elif msg:
        detail = f"message={msg}"
    else:
        detail = f"state={resp.get('state')}"
    return code_int, msg, detail


def _is_115_name_conflict(code: int | None, message: str) -> bool:
    # 20004 / 430004 在 115 开放接口中明确表示「记录/路径不存在」，绝不误判为重名冲突
    if code in (20004, 430004):
        return False
    low = str(message or "").lower()
    return any(kw in low for kw in _NAME_CONFLICT_KEYWORDS)


def _notify_if_115_rate_limited(code: int | None, message: str) -> None:
    if (code == 429) or ("已达到当前访问上限" in str(message or "")):
        GLOBAL_115_RATE_LIMITER.notify_rate_limited(60.0)


def classify_deterministic_blocked_keep_code(step: dict) -> str:
    """识别确定性拦截类 blocked 步骤（重名冲突 + 执行前探测门确定性拦截）对应的留包子类 keep_code；
    暂缓类 blocked（prefetch_dst 列举失败、探测请求异常/无法获取流参数）返回空字符串，保留在待处理供重试。
    """
    if not isinstance(step, dict) or str(step.get("status") or "") != "blocked":
        return ""
    bkind = str(step.get("block_kind") or "").strip()
    if bkind == "transient_defer":
        return ""
    if bkind in ("name_conflict", "probe_gate"):
        kc = str(step.get("demote_keep_code") or "").strip()
        if kc in ("missing_unmatched", "duplicate_in_package", "unrecognized_or_excluded", "not_better_than_library"):
            return kc
    err = str(step.get("error") or "")
    # 1) 确定性目标名冲突
    if "同批次目标文件名重复碰撞" in err:
        return "duplicate_in_package"
    if ("目标目录已存在同名目标文件" in err) or ("重命名命中同名冲突" in err):
        return "not_better_than_library"
    # 2) 执行前探测门确定性拦截（明确排除「执行前强制探测未通过」「执行前探测异常」等瞬时错误）
    if "执行前探测门拦截" in err or bkind == "probe_gate":
        if any(k in err for k in ("纯杜比视界", "杜比视界", "排除项", "疑似识别")):
            return "unrecognized_or_excluded"
        if any(k in err for k in ("不优于现库", "库内已有", "不优于")):
            return "not_better_than_library"
        if any(k in err for k in ("未命中规则", "未命中原因", "实测参数")):
            return "missing_unmatched"
        return "not_better_than_library"
    return ""


# 保持旧函数名向后兼容
classify_deterministic_conflict_keep_code = classify_deterministic_blocked_keep_code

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
        old_strm_path TEXT NOT NULL DEFAULT '',
        old_strm_content TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL
    )
    """,
)

_EXEC_STEP_EXTRA_COLUMNS = (
    ("old_strm_path", "TEXT NOT NULL DEFAULT ''"),
    ("old_strm_content", "TEXT NOT NULL DEFAULT ''"),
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


_SCRAPE_META_NAMES = frozenset({
    "movie.nfo", "tvshow.nfo", "season.nfo",
    "poster.jpg", "poster.png", "fanart.jpg", "fanart.png",
    "backdrop.jpg", "backdrop.png", "banner.jpg", "banner.png",
    "clearlogo.png", "logo.png", "landscape.jpg", "landscape.png",
    "disc.png", "folder.jpg", "folder.png", "thumb.jpg", "thumb.png",
})
_SCRAPE_EXTS = frozenset({".nfo", ".jpg", ".jpeg", ".png", ".webp", ".tbn", ".svg"})
_MEDIA_KEEP_EXTS = frozenset({".strm", ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".iso", ".m4v", ".flv", ".rmvb"})


def cleanup_local_strm_artifacts(strm_path: str, local_strm_root: str = "") -> list[str]:
    """删除本地 .strm、关联刮削产生的 .nfo/图片，并在目录（含子目录）无其他媒体文件时向上清理空目录。"""
    if not strm_path or not str(local_strm_root or "").strip():
        return []
    removed: list[str] = []
    target = Path(strm_path).resolve()
    root = Path(local_strm_root).resolve()
    if not target.is_relative_to(root):
        return []

    parent = target.parent
    stem_lower = target.stem.lower()
    if target.exists() and target.is_file():
        target.unlink(missing_ok=True)
        removed.append(str(target))

    if parent.exists() and parent.is_dir():
        # 1. 删除同名前缀的 .nfo / 图片（如 片名.nfo、片名-poster.jpg、片名-thumb.jpg）
        for child in list(parent.iterdir()):
            if not child.is_file():
                continue
            cname = child.name.lower()
            if child.suffix.lower() in _SCRAPE_EXTS and (
                child.stem.lower() == stem_lower
                or cname.startswith(f"{stem_lower}-")
                or cname.startswith(f"{stem_lower}.")
            ):
                child.unlink(missing_ok=True)
                removed.append(str(child))

        # 2. 递归检查目录及子目录内是否仍有其他 .strm 或视频文件，防止误删剧集根目录刮削文件
        has_other_media = any(
            c.is_file() and c.suffix.lower() in _MEDIA_KEEP_EXTS
            for c in parent.rglob("*")
        )
        if not has_other_media:
            for child in list(parent.iterdir()):
                if child.is_file() and (
                    child.name.lower() in _SCRAPE_META_NAMES or child.suffix.lower() in _SCRAPE_EXTS
                ):
                    child.unlink(missing_ok=True)
                    removed.append(str(child))
                elif child.is_dir() and child.name.lower() == ".actors":
                    shutil.rmtree(child, ignore_errors=True)
                    removed.append(str(child))

        # 3. 向上递归清理空目录（绝不删除 local_strm_root 本身）
        cur = parent
        while cur.exists() and cur.is_dir():
            if root is not None and (cur == root or not cur.is_relative_to(root)):
                break
            if root is None and cur == cur.parent:
                break
            try:
                next(cur.iterdir())
                break  # 目录非空，停止向上清理
            except StopIteration:
                try:
                    cur.rmdir()
                    removed.append(str(cur))
                except OSError:
                    break
                cur = cur.parent
            except OSError:
                break
    return removed


def cleanup_old_version_strm_and_nfo(
    old_strm_path: str,
    local_strm_root: str = "",
    *,
    keep_dir: str = "",
) -> list[str]:
    """洗版替换时删除本地旧版 .strm 及同名前缀 .nfo，若旧目录已空且不同于新版目录则清理空目录。"""
    if not old_strm_path or not str(local_strm_root or "").strip():
        return []
    removed: list[str] = []
    target = Path(old_strm_path).resolve()
    root = Path(local_strm_root).resolve()
    keep = Path(keep_dir).resolve() if keep_dir else None
    if not target.is_relative_to(root):
        return []

    parent = target.parent
    stem_lower = target.stem.lower()
    if target.exists() and target.is_file():
        target.unlink(missing_ok=True)
        removed.append(str(target))

    if parent.exists() and parent.is_dir():
        for child in list(parent.iterdir()):
            if not child.is_file():
                continue
            cname = child.name.lower()
            if child.suffix.lower() == ".nfo" and (
                child.stem.lower() == stem_lower
                or cname.startswith(f"{stem_lower}-")
                or cname.startswith(f"{stem_lower}.")
            ):
                child.unlink(missing_ok=True)
                removed.append(str(child))

        cur = parent
        while cur.exists() and cur.is_dir():
            if root is not None and (cur == root or not cur.is_relative_to(root)):
                break
            if keep is not None and (cur == keep or keep.is_relative_to(cur)):
                break
            if root is None and cur == cur.parent:
                break
            try:
                next(cur.iterdir())
                break
            except StopIteration:
                try:
                    cur.rmdir()
                    removed.append(str(cur))
                except OSError:
                    break
                cur = cur.parent
            except OSError:
                break
    return removed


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

    is_real_storage = False

    def __init__(self, initial_files: dict[str, dict] | None = None):
        self.files: dict[str, dict] = {k: dict(v) for k, v in (initial_files or {}).items()}
        self.ops: list[tuple[str, str, str]] = []
        self.fail_on_targets: set[str] = set()

    def exists(self, path: str, **_kwargs) -> bool:
        return path in self.files

    def move_and_rename(self, src: str, dst: str, **_kwargs) -> dict:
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


class U115RateLimiter:
    """进程级统一 115 请求限流器，跨模块共享节流窗口与风控冷却退避。"""

    def __init__(self, *, min_interval_seconds: float = 1.2) -> None:
        self._lock = Lock()
        self._min_interval = max(0.0, float(min_interval_seconds))
        self._last_call = 0.0
        self._cooldown_until = 0.0

    def pace(self, min_interval: float | None = None) -> float:
        interval = self._min_interval if min_interval is None else max(0.0, float(min_interval))
        with self._lock:
            now_m = monotonic()
            target = max(self._last_call + interval, self._cooldown_until)
            wait = max(0.0, target - now_m)
            if wait > 0:
                sleep(wait)
            self._last_call = monotonic()
            return wait

    def notify_rate_limited(self, cooldown_seconds: float = 30.0) -> None:
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, monotonic() + max(0.0, float(cooldown_seconds)))

    def reset(self) -> None:
        with self._lock:
            self._last_call = 0.0
            self._cooldown_until = 0.0


GLOBAL_115_RATE_LIMITER = U115RateLimiter(min_interval_seconds=1.2)


class MPStorageAdapter:
    """复用 MoviePilot 原生 U115Pan / StorageChain 的真实 115 存储适配层。"""

    is_real_storage = True

    def __init__(self, storage_id: str, client=None, *, min_interval_seconds: float = 1.2):
        self.storage_id = str(storage_id or "").strip()
        if not self.storage_id:
            raise ValueError("未配置 115 存储实例 ID (u115_storage)")
        self._client = client
        self._min_interval = max(0.0, float(min_interval_seconds))
        self._last_call = 0.0
        self._dir_cache: dict[str, object] = {}
        self._src_dir_cache: dict[str, tuple[str | None, dict[str, object]]] = {}
        self._dst_dir_cache: dict[str, dict[str, object]] = {}
        self._resolved_item_cache: dict[str, object] = {}
        self._dst_prefetch_errors: dict[str, str] = {}

    def _pace(self) -> None:
        if self._min_interval <= 0:
            return
        GLOBAL_115_RATE_LIMITER.pace(self._min_interval)
        self._last_call = time()

    def _resolve_storage_id(self) -> str:
        """支持按存储 ID 或显示名称（如 PT115-Test）解析 MP 的精确 storage_id。"""
        try:
            from app.db.systemconfig_oper import SystemConfigOper
            from app.schemas.types import SystemConfigKey

            storages = SystemConfigOper().get(SystemConfigKey.Storages) or []
            for item in storages:
                if not isinstance(item, dict) or item.get("type") != "u115":
                    continue
                if item.get("id") == self.storage_id or item.get("name") == self.storage_id:
                    return str(item.get("id") or self.storage_id)
        except Exception:
            pass
        return self.storage_id

    def _get_client(self, probe_path: str = ""):
        if self._client is not None:
            return self._client
        from app.modules.filemanager.storages.u115 import U115Pan

        resolved_id = self._resolve_storage_id()
        client = U115Pan.get_existing_instance(resolved_id)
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
            from app.chain.storage import StorageChain

            StorageChain().get_file_item_strict(resolved_id, Path(probe_path))
            client = U115Pan.get_existing_instance(resolved_id)
        if client is None:
            raise RuntimeError(f"未找到已初始化的 115 客户端实例: {self.storage_id}")
        self.storage_id = resolved_id
        self._client = client
        return client

    def _lookup_by_file_id(self, client, src: str, file_id: str, pickcode: str = ""):
        """通过 115 OpenAPI GET /open/folder/get_info?file_id=... 定位源文件。
        严格区分「确认不存在」与「查询失败/限流」：
        - 接口抛异常或返回 None（非有效响应字典）时必须抛出异常，绝不静默返回 None 误判 source_missing；
        - 仅当接口返回明确不存在的有效字典响应（如 code=20004/430004 或无 file_id）时才返回 None。
        """
        clean_fid = str(file_id or "").strip()
        if not clean_fid.isdigit():
            return None
        request_api = getattr(client, "_request_api", None)
        if not callable(request_api):
            return None
        self._pace()
        resp = request_api(
            "GET",
            "/open/folder/get_info",
            params={"file_id": int(clean_fid)},
            no_error_log=True,
            accepted_codes=(0, 20004, 430004),
        )
        if resp is None or not isinstance(resp, dict):
            raise RuntimeError(f"115 无法确认源文件状态（查询失败或限流）: file_id={clean_fid} ({src})")
        info = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        if not isinstance(info, dict) or not info.get("file_id"):
            # 明确的业务不存在响应（如 20004/430004 或空 data）
            return None
        parent_cid = None
        paths = info.get("paths")
        if isinstance(paths, list) and paths:
            last_dir = paths[-1]
            if isinstance(last_dir, dict) and last_dir.get("file_id") is not None:
                parent_cid = str(last_dir["file_id"])
        if not parent_cid:
            for k in ("pid", "cid", "parent_id"):
                if info.get(k) is not None and str(info.get(k)).strip().isdigit():
                    parent_cid = str(info.get(k)).strip()
                    break
        from types import SimpleNamespace
        return SimpleNamespace(
            fileid=str(info["file_id"]),
            name=str(info.get("file_name") or PurePosixPath(src).name),
            pickcode=str(info.get("pick_code") or pickcode or ""),
            size=info.get("size_byte"),
            type="file" if str(info.get("file_category", "1")) == "1" else "dir",
            parent_cid=parent_cid,
        )

    def _resolve_source_item(self, client, src: str, *, file_id: str = "", pickcode: str = ""):
        """定位 115 源文件：
        - 打码路径（含 *）且有数字 file_id：直接按 file_id 严格查询（查询异常直接向上抛出，绝不回退路径误判不存在）；
        - 普通路径：优先命中同次执行内已解析缓存或同源目录批量列举缓存（0 额外请求），未命中再按路径严格查询，仅在确认不存在且有数字 file_id 时回退按 file_id 严格查询。
        """
        clean_fid = str(file_id or "").strip()
        if "*" in str(src or "") and clean_fid.isdigit():
            return self._lookup_by_file_id(client, src, clean_fid, pickcode=pickcode)
        cached_single = self._resolved_item_cache.get(src)
        if cached_single is not None and getattr(cached_single, "fileid", None):
            if not clean_fid.isdigit() or str(getattr(cached_single, "fileid", "")) == clean_fid:
                return cached_single
        src_posix = PurePosixPath(src)
        src_dir_str = str(src_posix.parent)
        src_dir_entry = self._src_dir_cache.get(src_dir_str)
        if src_dir_entry is not None:
            dir_fid, children_map = src_dir_entry
            hit = children_map.get(_norm_cloud_name(src_posix.name))
            if hit is not None and getattr(hit, "fileid", None):
                if not clean_fid.isdigit() or str(getattr(hit, "fileid", "")) == clean_fid:
                    if dir_fid and not getattr(hit, "parent_cid", None):
                        try:
                            setattr(hit, "parent_cid", dir_fid)
                        except Exception:
                            pass
                    _bounded_cache_set(self._resolved_item_cache, src, hit)
                    return hit
        self._pace()
        found = client.get_item_strict(Path(src))
        if found is not None and getattr(found, "fileid", None):
            _bounded_cache_set(self._resolved_item_cache, src, found)
            return found
        if clean_fid.isdigit():
            found_id = self._lookup_by_file_id(client, src, clean_fid, pickcode=pickcode)
            if found_id is not None:
                _bounded_cache_set(self._resolved_item_cache, src, found_id)
            return found_id
        return None

    def prefetch_src_dir(self, src_dir: str) -> bool:
        """按源季目录一次列举缓存全部子文件，消除同季多集重复查源与查 parent_cid（纯只读；任意异常静默降级回逐项旧路径）。"""
        clean_dir = str(src_dir or "").strip()
        if not clean_dir or clean_dir == "/" or "*" in clean_dir or clean_dir in self._src_dir_cache:
            return clean_dir in self._src_dir_cache
        try:
            client = self._get_client(probe_path=clean_dir)
            list_fn = getattr(client, "list", None)
            if not callable(list_fn):
                return False
            dir_item = self._dir_cache.get(clean_dir)
            if dir_item is None:
                self._pace()
                dir_item = client.get_item_strict(Path(clean_dir))
                if dir_item is not None and getattr(dir_item, "type", "") == "dir":
                    _bounded_cache_set(self._dir_cache, clean_dir, dir_item)
            if dir_item is None or not getattr(dir_item, "fileid", None):
                return False
            self._pace()
            children = list_fn(dir_item)
            if not isinstance(children, (list, tuple)):
                return False
            dir_fid = str(getattr(dir_item, "fileid", "") or "")
            cmap: dict[str, object] = {}
            for child in children:
                cname = _norm_cloud_name(str(getattr(child, "name", "") or ""))
                if cname and getattr(child, "fileid", None):
                    cmap[cname] = child
            _bounded_cache_set(self._src_dir_cache, clean_dir, (dir_fid or None, cmap))
            return True
        except Exception:
            return False

    def prefetch_dst_dir(
        self,
        dst_dir: str,
        *,
        retries: int = 2,
        retry_delay: float = 1.0,
        sleep_fn=sleep,
    ) -> bool:
        """按目标季目录确保目录存在并一次列举缓存已有文件（含 NFC+大小写折叠）。
        对已存在目录列举失败时退避重试 2 次；仍失败时记录失败原因并阻断该季盲目移动，避免同名碰撞漏检。
        """
        clean_dir = str(dst_dir or "").strip()
        if not clean_dir or clean_dir == "/":
            return False
        if clean_dir in self._dst_dir_cache:
            self._dst_prefetch_errors.pop(clean_dir, None)
            return True
        if clean_dir in self._dst_prefetch_errors:
            return False
        try:
            dest_item = self.ensure_dir(clean_dir)
            # 若 ensure_dir 刚新建该叶子目录，已直接写入空缓存，无需额外 list
            if clean_dir in self._dst_dir_cache:
                self._dst_prefetch_errors.pop(clean_dir, None)
                return True
            client = self._get_client(probe_path=clean_dir)
            list_fn = getattr(client, "list", None)
            if not callable(list_fn) or dest_item is None:
                err_msg = "115 客户端缺少目录列举能力或目标目录句柄为空"
                _bounded_cache_set(self._dst_prefetch_errors, clean_dir, err_msg)
                return False
            attempts = max(1, 1 + int(retries))
            last_err = ""
            for attempt in range(attempts):
                if attempt > 0 and retry_delay > 0:
                    sleep_fn(retry_delay * attempt)
                try:
                    self._pace()
                    children = list_fn(dest_item)
                    if not isinstance(children, (list, tuple)):
                        last_err = f"list 返回非列表类型: {type(children).__name__}"
                        continue
                    cmap: dict[str, object] = {}
                    for child in children:
                        cname = _norm_cloud_name(str(getattr(child, "name", "") or ""))
                        if cname and getattr(child, "fileid", None):
                            cmap[cname] = child
                    _bounded_cache_set(self._dst_dir_cache, clean_dir, cmap)
                    self._dst_prefetch_errors.pop(clean_dir, None)
                    return True
                except Exception as exc:
                    last_err = str(exc) or exc.__class__.__name__
            _bounded_cache_set(self._dst_prefetch_errors, clean_dir, last_err or "目录列举失败")
            _log_mp(
                "warning",
                "PT115 目标目录列举失败（共尝试 %d 次），暂缓该季移动以避免同名碰撞漏检: dir=%s err=%s",
                attempts,
                clean_dir,
                last_err,
            )
            return False
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            _bounded_cache_set(self._dst_prefetch_errors, clean_dir, err_msg)
            _log_mp(
                "warning",
                "PT115 目标目录准备/列举异常，暂缓该季移动以避免同名碰撞漏检: dir=%s err=%s",
                clean_dir,
                err_msg,
            )
            return False

    def exists_target(self, target_path: str) -> bool:
        """目标路径存在性检查：命中已预取的目标目录缓存（NFC+大小写折叠）时 0 次 115 请求。"""
        dst_norm = normalize_lower_ext(target_path)
        dst_posix = PurePosixPath(dst_norm)
        parent_str = str(dst_posix.parent)
        if parent_str in self._dst_dir_cache:
            return _norm_cloud_name(dst_posix.name) in self._dst_dir_cache[parent_str]
        return self.exists(target_path)

    def exists(self, path: str, *, file_id: str = "", pickcode: str = "") -> bool:
        if path == "/":
            return True
        probe_hint = "" if "*" in str(path or "") else path
        client = self._get_client(probe_path=probe_hint)
        return self._resolve_source_item(client, path, file_id=file_id, pickcode=pickcode) is not None

    def ensure_dir(self, dir_path: str):
        client = self._get_client(probe_path=dir_path)
        target = PurePosixPath(dir_path)
        target_str = str(target)
        if target_str == "/":
            from app.schemas import FileItem
            return FileItem(storage=self.storage_id, fileid="0", path="/", name="/", type="dir")
        if target_str in self._dir_cache:
            return self._dir_cache[target_str]

        # 自底向上查找最近的已存在祖先目录，避免从根目录重复查询触发 115 限流。
        missing: list[PurePosixPath] = []
        cur = target
        base_item = None
        while str(cur) != "/":
            cur_str = str(cur)
            if cur_str in self._dir_cache:
                base_item = self._dir_cache[cur_str]
                break
            self._pace()
            found = client.get_item_strict(Path(cur_str))
            if found is not None and getattr(found, "type", "") == "dir":
                self._dir_cache[cur_str] = found
                base_item = found
                break
            missing.append(cur)
            cur = cur.parent

        if base_item is None:
            from app.schemas import FileItem
            base_item = FileItem(storage=self.storage_id, fileid="0", path="/", name="/", type="dir")

        cur_item = base_item
        for folder in reversed(missing):
            self._pace()
            created = client.create_folder(cur_item, folder.name)
            if created is None:
                raise RuntimeError(f"创建 115 目录失败: {folder}")
            folder_str = str(folder)
            _bounded_cache_set(self._dir_cache, folder_str, created)
            # 刚新建的目录必为空，直接写入空目标缓存避免紧接着多发一次 list
            _bounded_cache_set(self._dst_dir_cache, folder_str, {})
            self._dst_prefetch_errors.pop(folder_str, None)
            cur_item = created
        return cur_item

    def _rename_file_with_detail(
        self,
        client,
        source,
        new_name: str,
        *,
        retries: int = 1,
        retry_delay: float = 1.5,
        sleep_fn=sleep,
    ) -> tuple[bool, str, bool]:
        """执行 115 单文件改名并保留真实 115 错误码与 message；失败先做 1 次短间隔重试以区分瞬时抖动与确定性拒绝。
        返回 (ok, detail, is_name_conflict)。
        """
        request_api = getattr(client, "_request_api", None)
        rename_fn = getattr(client, "rename", None)
        use_raw_api = (
            callable(request_api)
            and _supports_accepted_codes(request_api)
            and getattr(source, "fileid", None) is not None
            and str(getattr(source, "fileid", "")).isdigit()
        )
        attempts = max(1, 1 + int(retries))
        last_detail = ""
        last_conflict = False
        for attempt in range(attempts):
            if attempt > 0 and retry_delay > 0:
                sleep_fn(retry_delay)
            self._pace()
            try:
                if use_raw_api:
                    resp = request_api(
                        "POST",
                        "/open/ufile/update",
                        retry_limit=0,
                        accepted_codes=_ACCEPT_ALL_ERROR_CODES,
                        data={"file_id": int(source.fileid), "file_name": new_name},
                    )
                    if isinstance(resp, dict) and resp.get("state"):
                        return True, "", False
                    code, msg, detail = _format_115_error(resp, fallback="接口返回空（可能网络超时或风控冷却）")
                    last_detail = detail
                    last_conflict = _is_115_name_conflict(code, msg)
                    _notify_if_115_rate_limited(code, msg)
                else:
                    if not callable(rename_fn):
                        return False, "115 客户端不支持 rename", False
                    ret = rename_fn(source, new_name)
                    if isinstance(ret, dict):
                        if ret.get("state"):
                            return True, "", False
                        code, msg, detail = _format_115_error(ret)
                        last_detail = detail
                        last_conflict = _is_115_name_conflict(code, msg)
                    elif ret:
                        return True, "", False
                    else:
                        ext_err = str(getattr(client, "last_rename_error", "") or "").strip()
                        last_detail = ext_err or "rename 返回 False（宿主未透出错误码）"
                        last_conflict = _is_115_name_conflict(None, last_detail)
            except Exception as exc:
                last_detail = f"{exc.__class__.__name__}: {exc}"
                last_conflict = _is_115_name_conflict(None, last_detail)
            if attempt + 1 < attempts:
                _log_mp(
                    "warning",
                    "PT115 重命名第 %d/%d 次失败，准备重试: file_id=%s target=%s detail=%s",
                    attempt + 1,
                    attempts,
                    getattr(source, "fileid", ""),
                    new_name,
                    last_detail,
                )
        _log_mp(
            "warning",
            "PT115 重命名最终失败（共尝试 %d 次）: file_id=%s target=%s conflict=%s detail=%s",
            attempts,
            getattr(source, "fileid", ""),
            new_name,
            last_conflict,
            last_detail,
        )
        return False, last_detail, last_conflict

    def _compensate_move_with_retry(
        self,
        client,
        source,
        orig_name: str,
        orig_parent_cid,
        *,
        renamed: bool,
        move_retries: int = 2,
        retry_delay: float = 1.5,
        sleep_fn=sleep,
    ) -> str:
        """失败补偿：先恢复原名（最多 2 次），再移回原父目录（1 次初始 + 2 次退避重试），并记录真实 115 失败信息。"""
        notes: list[str] = []
        request_api = getattr(client, "_request_api", None)
        rename_fn = getattr(client, "rename", None)
        if renamed and orig_name and (callable(rename_fn) or _supports_accepted_codes(request_api)):
            ok_rev, rev_detail, _ = self._rename_file_with_detail(
                client, source, orig_name, retries=1, retry_delay=min(1.0, retry_delay), sleep_fn=sleep_fn,
            )
            if ok_rev:
                notes.append("rename_reverted")
            else:
                notes.append(f"rename_revert_failed({rev_detail})")
        if orig_parent_cid and callable(request_api):
            use_accept_all = _supports_accepted_codes(request_api)
            attempts = max(1, 1 + int(move_retries))
            moved_back_ok = False
            last_back_detail = ""
            for attempt in range(attempts):
                if attempt > 0 and retry_delay > 0:
                    sleep_fn(retry_delay * attempt)
                try:
                    self._pace()
                    req_kwargs = {
                        "retry_limit": 0,
                        "data": {"file_ids": int(source.fileid), "to_cid": int(orig_parent_cid)},
                    }
                    if use_accept_all:
                        req_kwargs["accepted_codes"] = _ACCEPT_ALL_ERROR_CODES
                    back = request_api("POST", "/open/ufile/move", **req_kwargs)
                    if isinstance(back, dict) and back.get("state"):
                        moved_back_ok = True
                        break
                    _c, _m, last_back_detail = _format_115_error(back)
                    _notify_if_115_rate_limited(_c, _m)
                except Exception as exc:
                    last_back_detail = f"{exc.__class__.__name__}: {exc}"
                if attempt + 1 < attempts:
                    _log_mp(
                        "warning",
                        "PT115 补偿移回第 %d/%d 次失败，准备退避重试: file_id=%s to_cid=%s detail=%s",
                        attempt + 1,
                        attempts,
                        getattr(source, "fileid", ""),
                        orig_parent_cid,
                        last_back_detail,
                    )
            if moved_back_ok:
                notes.append("moved_back")
            else:
                _log_mp(
                    "error",
                    "PT115 补偿移回最终失败（共尝试 %d 次）: file_id=%s to_cid=%s detail=%s",
                    attempts,
                    getattr(source, "fileid", ""),
                    orig_parent_cid,
                    last_back_detail,
                )
                notes.append(f"move_back_failed({last_back_detail})" if last_back_detail else "move_back_failed")
        else:
            notes.append("orig_parent_cid_unknown")
        return ",".join(notes)

    def _verify_moved_target(
        self,
        client,
        dest_dir,
        dst_posix: PurePosixPath,
        expected_fileid: str,
        *,
        retries: int = 3,
        retry_delay: float = 1.5,
        sleep_fn=sleep,
    ):
        """核验 115 移动重命名后的目标身份：支持 NFC+大小写折叠匹配，对瞬时 StorageQueryError/接口异常先退避重试再判定失败。"""
        expected_id = str(expected_fileid or "")
        expected_name_norm = _norm_cloud_name(dst_posix.name)
        attempts = max(1, int(retries))
        last_err = ""
        for attempt in range(attempts):
            if attempt > 0 and retry_delay > 0:
                sleep_fn(retry_delay)
            try:
                self._pace()
                moved = client.get_item_strict(Path(str(dst_posix)))
                if moved is not None and str(getattr(moved, "fileid", "")) == expected_id:
                    return moved
            except Exception as exc:
                last_err = f"{exc.__class__.__name__}: {exc}"
                _log_mp(
                    "warning",
                    "PT115 移动后单文件核验第 %d/%d 次异常，尝试目录列举/退避重试: target=%s err=%s",
                    attempt + 1,
                    attempts,
                    str(dst_posix),
                    last_err,
                )
            list_fn = getattr(client, "list", None)
            if callable(list_fn) and dest_dir is not None:
                try:
                    children = list_fn(dest_dir) or []
                except Exception as list_exc:
                    last_err = f"{list_exc.__class__.__name__}: {list_exc}"
                    children = []
                for child in children:
                    if (
                        str(getattr(child, "fileid", "")) == expected_id
                        and _norm_cloud_name(str(getattr(child, "name", ""))) == expected_name_norm
                    ):
                        return child
        if last_err:
            _log_mp(
                "warning",
                "PT115 移动后单文件核验全部 %d 次失败: target=%s expected_fileid=%s last_err=%s",
                attempts,
                str(dst_posix),
                expected_id,
                last_err,
            )
        return None

    def move_and_rename(
        self,
        src: str,
        dst: str,
        *,
        file_id: str = "",
        pickcode: str = "",
        skip_target_check: bool = False,
        defer_verify: bool = False,
    ) -> dict:
        probe_hint = "" if "*" in str(src or "") else src
        client = self._get_client(probe_path=probe_hint)
        source = self._resolve_source_item(client, src, file_id=file_id, pickcode=pickcode)
        if source is None or not getattr(source, "fileid", None):
            raise FileNotFoundError(f"115 源文件不存在: {src}")
        dst_norm = normalize_lower_ext(dst)
        dst_posix = PurePosixPath(dst_norm)
        dst_parent_str = str(dst_posix.parent)
        dest_dir = self.ensure_dir(dst_parent_str)
        dest_cid = getattr(dest_dir, "fileid", None)

        request_api = getattr(client, "_request_api", None)
        rename_fn = getattr(client, "rename", None)
        deferred_meta = None
        if callable(request_api) and callable(rename_fn) and dest_cid:
            # 拆步限速调用 U115Pan，避免 U115Pan.move_item 内部连续 6 次无间隔请求触发 115 非 VIP 账号 QPS 风控。
            orig_name = str(getattr(source, "name", "") or PurePosixPath(src).name)
            orig_parent_cid = getattr(source, "parent_cid", None)
            src_parent_str = str(PurePosixPath(src).parent)
            if not orig_parent_cid and src_parent_str in self._src_dir_cache:
                orig_parent_cid = self._src_dir_cache[src_parent_str][0]
            if not orig_parent_cid and "*" not in str(src or ""):
                orig_parent_item = self._dir_cache.get(src_parent_str)
                if orig_parent_item is None:
                    try:
                        self._pace()
                        orig_parent_item = client.get_item_strict(Path(src_parent_str))
                        if orig_parent_item is not None and getattr(orig_parent_item, "type", "") == "dir":
                            self._dir_cache[src_parent_str] = orig_parent_item
                    except Exception:
                        orig_parent_item = None
                orig_parent_cid = getattr(orig_parent_item, "fileid", None) if orig_parent_item is not None else None
            intermediate_path = f"{dst_parent_str.rstrip('/')}/{orig_name}"

            if not skip_target_check:
                if dst_parent_str in self._dst_dir_cache:
                    if _norm_cloud_name(dst_posix.name) in self._dst_dir_cache[dst_parent_str]:
                        raise FileExistsError(f"115 目标文件已存在: {dst_norm}")
                else:
                    self._pace()
                    if client.get_item_strict(Path(dst_norm)) is not None:
                        raise FileExistsError(f"115 目标文件已存在: {dst_norm}")
            self._pace()
            move_kwargs = {
                "retry_limit": 0,
                "data": {"file_ids": int(source.fileid), "to_cid": int(dest_cid)},
            }
            if _supports_accepted_codes(request_api):
                move_kwargs["accepted_codes"] = _ACCEPT_ALL_ERROR_CODES
            resp = request_api("POST", "/open/ufile/move", **move_kwargs)
            if not isinstance(resp, dict) or not resp.get("state"):
                _c, _m, m_detail = _format_115_error(resp)
                _notify_if_115_rate_limited(_c, _m)
                _log_mp("warning", "PT115 单文件移动失败: src=%s dst=%s detail=%s", src, dst_norm, m_detail)
                raise RuntimeError(f"115 移动失败: {src} -> {dst_norm} ({m_detail})")

            def _compensate_move(renamed: bool) -> str:
                return self._compensate_move_with_retry(
                    client, source, orig_name, orig_parent_cid, renamed=renamed,
                )

            renamed = False
            if orig_name != dst_posix.name:
                ok_rename, ren_detail, is_conflict = self._rename_file_with_detail(client, source, dst_posix.name)
                if not ok_rename:
                    comp = _compensate_move(False)
                    if is_conflict:
                        raise NameConflictBlockedError(
                            f"115 移动后重命名命中同名冲突（已移回大包留待核查）: {src} -> {dst_norm} "
                            f"(detail={ren_detail}, intermediate={intermediate_path}, compensate={comp})"
                        )
                    raise RuntimeError(
                        f"115 移动后重命名失败: {src} -> {dst_norm} "
                        f"(detail={ren_detail}, intermediate={intermediate_path}, compensate={comp})"
                    )
                renamed = True

            # 清理源缓存，防止同批次内残留已移走的旧条目
            self._resolved_item_cache.pop(src, None)
            if src_parent_str in self._src_dir_cache:
                self._src_dir_cache[src_parent_str][1].pop(_norm_cloud_name(PurePosixPath(src).name), None)

            if defer_verify:
                moved = source
                deferred_meta = {
                    "dest_dir": dest_dir,
                    "dst_posix": dst_posix,
                    "dst_norm": dst_norm,
                    "expected_fileid": str(source.fileid),
                    "compensate": lambda: _compensate_move(renamed),
                    "intermediate_path": intermediate_path,
                }
                if dst_parent_str in self._dst_dir_cache:
                    self._dst_dir_cache[dst_parent_str][_norm_cloud_name(dst_posix.name)] = source
            else:
                moved = self._verify_moved_target(client, dest_dir, dst_posix, str(source.fileid))
                if moved is None:
                    comp = _compensate_move(renamed)
                    raise RuntimeError(
                        f"115 移动目标身份核验失败: {dst_norm} (intermediate={intermediate_path}, compensate={comp})"
                    )
                if dst_parent_str in self._dst_dir_cache:
                    self._dst_dir_cache[dst_parent_str][_norm_cloud_name(dst_posix.name)] = moved
        else:
            self._pace()
            moved = client.move_item(source, Path(dst_parent_str), dst_posix.name)
            if moved is None:
                raise RuntimeError(f"115 移动重命名失败: {src} -> {dst_norm}")
            self._resolved_item_cache.pop(src, None)
            src_parent_str = str(PurePosixPath(src).parent)
            if src_parent_str in self._src_dir_cache:
                self._src_dir_cache[src_parent_str][1].pop(_norm_cloud_name(PurePosixPath(src).name), None)
            if dst_parent_str in self._dst_dir_cache:
                self._dst_dir_cache[dst_parent_str][_norm_cloud_name(dst_posix.name)] = moved

        result = {
            "path": dst_norm,
            "fileid": str(getattr(moved, "fileid", "") or getattr(source, "fileid", "")),
            "pickcode": str(getattr(moved, "pickcode", "") or getattr(source, "pickcode", "")),
            "size": int(getattr(moved, "size", 0) or getattr(source, "size", 0) or 0),
        }
        if deferred_meta is not None:
            result["_deferred_verify"] = deferred_meta
        return result

    def verify_moved_batch(
        self,
        dst_dir: str,
        pending_metas: list[dict],
        *,
        list_retries: int = 2,
        retry_delay: float = 1.0,
        sleep_fn=sleep,
    ) -> dict[str, tuple[object | None, str]]:
        """按目标季目录 1 次 list 批量核验全部已移动项（异常时先退避重试 2 次）；仍异常或未命中均自动降级为逐项 _verify_moved_target 重试核验，绝不丢失收尾。"""
        if not pending_metas:
            return {}
        client = self._get_client(probe_path=dst_dir)
        dest_dir_item = pending_metas[0].get("dest_dir") or self._dir_cache.get(dst_dir)
        list_fn = getattr(client, "list", None)
        by_id_and_name: dict[tuple[str, str], object] = {}
        if callable(list_fn) and dest_dir_item is not None:
            attempts = max(1, 1 + int(list_retries))
            last_list_err = ""
            for attempt in range(attempts):
                if attempt > 0 and retry_delay > 0:
                    sleep_fn(retry_delay * attempt)
                try:
                    self._pace()
                    children = list_fn(dest_dir_item)
                    if isinstance(children, (list, tuple)):
                        fresh_map: dict[str, object] = {}
                        for child in children:
                            cid = str(getattr(child, "fileid", "") or "")
                            cname = _norm_cloud_name(str(getattr(child, "name", "") or ""))
                            if cid and cname:
                                by_id_and_name[(cid, cname)] = child
                                fresh_map[cname] = child
                        _bounded_cache_set(self._dst_dir_cache, dst_dir, fresh_map)
                        last_list_err = ""
                        break
                except Exception as exc:
                    last_list_err = f"{exc.__class__.__name__}: {exc}"
                    by_id_and_name = {}
            if last_list_err:
                _log_mp(
                    "warning",
                    "PT115 批量核验目录 list 全部 %d 次异常，降级逐项重试核验: dir=%s err=%s",
                    attempts,
                    dst_dir,
                    last_list_err,
                )

        results: dict[str, tuple[object | None, str]] = {}
        for meta in pending_metas:
            fid = str(meta.get("expected_fileid") or "")
            dst_posix = meta["dst_posix"]
            dst_norm = str(meta.get("dst_norm") or str(dst_posix))
            dst_name_norm = _norm_cloud_name(dst_posix.name)
            hit = by_id_and_name.get((fid, dst_name_norm))
            if hit is not None:
                results[fid] = (hit, "")
                continue
            # 115 最终一致性偶发延迟或批量 list 异常：回退单文件重试核验（内部自带异常捕获与退避重试）
            fallback_hit = None
            verify_exc_msg = ""
            try:
                fallback_hit = self._verify_moved_target(client, dest_dir_item, dst_posix, fid)
            except Exception as exc:
                verify_exc_msg = f"（单文件核验异常: {exc}）"
            if fallback_hit is not None:
                if dst_dir in self._dst_dir_cache:
                    self._dst_dir_cache[dst_dir][dst_name_norm] = fallback_hit
                results[fid] = (fallback_hit, "")
            else:
                comp = ""
                comp_fn = meta.get("compensate")
                if callable(comp_fn):
                    try:
                        comp = str(comp_fn() or "")
                    except Exception:
                        comp = "compensate_failed"
                err = (
                    f"115 移动目标身份核验失败: {dst_norm}{verify_exc_msg} "
                    f"(intermediate={meta.get('intermediate_path') or ''}, compensate={comp})"
                )
                _log_mp("warning", "PT115 %s", err)
                results[fid] = (None, err)
        return results

    def batch_move_to_dir(
        self,
        entries: list[dict],
        dst_dir: str,
        *,
        chunk_size: int = 50,
    ) -> dict:
        """方案 B：按同目标季目录批量调用 POST /open/ufile/move（逗号分隔 file_ids，单批 <= 50）。
        - 目标文件名碰撞预检（含 Unicode NFC 与大小写折叠）：目标目录已存在同名目标文件或同批目标重名时直接标 blocked 留在大包，绝不先移入再改名失败整季回滚；
        - 源文件名碰撞保护：同批 orig_name 重复或与目标目录已有文件重名的项拆出走单文件旧路径；
        - 失败或异常降级：批移返回 False 或抛异常时，先查目标目录识别可能已部分移入的项，其余全部退回单文件旧路径，绝不丢失半成功项。
        """
        if not entries:
            return {"moved": [], "fallback": [], "blocked": [], "batch_calls": 0}
        client = self._get_client(probe_path=dst_dir)
        request_api = getattr(client, "_request_api", None)
        rename_fn = getattr(client, "rename", None)
        if not callable(request_api) or not callable(rename_fn):
            return {"moved": [], "fallback": list(entries), "blocked": [], "batch_calls": 0}

        try:
            dest_dir = self.ensure_dir(dst_dir)
            dest_cid = getattr(dest_dir, "fileid", None)
        except Exception:
            return {"moved": [], "fallback": list(entries), "blocked": [], "batch_calls": 0}
        if not dest_cid or not str(dest_cid).isdigit():
            return {"moved": [], "fallback": list(entries), "blocked": [], "batch_calls": 0}

        existing_dst_names = set((self._dst_dir_cache.get(dst_dir) or {}).keys())
        seen_orig_names: set[str] = set()
        seen_dst_names: set[str] = set()
        eligible: list[dict] = []
        fallback: list[dict] = []
        blocked: list[tuple[dict, str]] = []

        for entry in entries:
            src = str(entry.get("source_path") or "")
            dst_norm = normalize_lower_ext(str(entry.get("target_path") or ""))
            dst_posix = PurePosixPath(dst_norm)
            dst_name_norm = _norm_cloud_name(dst_posix.name)

            # A.1 目标文件名碰撞预检（NFC + 大小写折叠）：命中即拦截留在大包，避免移入后整季改名失败回滚
            if dst_name_norm in existing_dst_names:
                reason = f"115 目标目录已存在同名目标文件（已拦截留在大包，避免移入后改名失败回滚）: {dst_norm}"
                _log_mp("warning", "PT115 批移前目标碰撞拦截: src=%s dst=%s", src, dst_norm)
                blocked.append((entry, reason))
                continue
            if dst_name_norm in seen_dst_names:
                reason = f"同批次目标文件名重复碰撞（已拦截留在大包，避免移入后改名失败回滚）: {dst_norm}"
                _log_mp("warning", "PT115 批移前同批重名拦截: src=%s dst=%s", src, dst_norm)
                blocked.append((entry, reason))
                continue

            try:
                source = self._resolve_source_item(
                    client,
                    src,
                    file_id=str(entry.get("source_file_id") or ""),
                    pickcode=str(entry.get("source_pickcode") or ""),
                )
            except Exception:
                fallback.append(entry)
                continue
            if source is None or not getattr(source, "fileid", None) or not str(source.fileid).isdigit():
                fallback.append(entry)
                continue
            orig_name = str(getattr(source, "name", "") or PurePosixPath(src).name)
            orig_norm = _norm_cloud_name(orig_name)
            # 源文件名碰撞保护：同批重名或与目标目录现有文件重名时拆出走单文件移动
            if orig_norm in seen_orig_names or orig_norm in existing_dst_names:
                fallback.append(entry)
                continue
            seen_orig_names.add(orig_norm)
            seen_dst_names.add(dst_name_norm)
            src_parent_str = str(PurePosixPath(src).parent)
            orig_parent_cid = getattr(source, "parent_cid", None)
            if not orig_parent_cid and src_parent_str in self._src_dir_cache:
                orig_parent_cid = self._src_dir_cache[src_parent_str][0]
            if not orig_parent_cid and "*" not in src:
                orig_parent_item = self._dir_cache.get(src_parent_str)
                if orig_parent_item is None:
                    try:
                        self._pace()
                        orig_parent_item = client.get_item_strict(Path(src_parent_str))
                        if orig_parent_item is not None and getattr(orig_parent_item, "type", "") == "dir":
                            _bounded_cache_set(self._dir_cache, src_parent_str, orig_parent_item)
                    except Exception:
                        orig_parent_item = None
                orig_parent_cid = getattr(orig_parent_item, "fileid", None) if orig_parent_item is not None else None
            eligible.append({
                "entry": entry,
                "source": source,
                "orig_name": orig_name,
                "orig_parent_cid": orig_parent_cid,
                "src_parent_str": src_parent_str,
                "dst_norm": dst_norm,
                "dst_posix": dst_posix,
                "dest_dir": dest_dir,
            })

        if len(eligible) < 2:
            fallback.extend(x["entry"] for x in eligible)
            return {"moved": [], "fallback": fallback, "blocked": blocked, "batch_calls": 0}

        moved_ok: list[dict] = []
        batch_calls = 0
        safe_chunk = max(2, min(100, int(chunk_size or 50)))

        for i in range(0, len(eligible), safe_chunk):
            chunk = eligible[i:i + safe_chunk]
            if len(chunk) < 2:
                fallback.extend(x["entry"] for x in chunk)
                continue
            fids_str = ",".join(str(int(x["source"].fileid)) for x in chunk)
            batch_ok = False
            try:
                self._pace()
                batch_calls += 1
                move_kwargs = {
                    "retry_limit": 0,
                    "data": {"file_ids": fids_str, "to_cid": int(dest_cid)},
                }
                if _supports_accepted_codes(request_api):
                    move_kwargs["accepted_codes"] = _ACCEPT_ALL_ERROR_CODES
                resp = request_api("POST", "/open/ufile/move", **move_kwargs)
                batch_ok = bool(isinstance(resp, dict) and resp.get("state"))
                if not batch_ok:
                    _c, _m, bm_detail = _format_115_error(resp)
                    _notify_if_115_rate_limited(_c, _m)
                    _log_mp("warning", "PT115 批量移动返回失败，核查目标目录并降级单文件: dst_dir=%s count=%d detail=%s", dst_dir, len(chunk), bm_detail)
            except Exception as exc:
                _log_mp("warning", "PT115 批量移动异常，核查目标目录并降级单文件: dst_dir=%s count=%d err=%s", dst_dir, len(chunk), exc)
                batch_ok = False

            if batch_ok:
                for x in chunk:
                    src = str(x["entry"].get("source_path") or "")
                    self._resolved_item_cache.pop(src, None)
                    if x["src_parent_str"] in self._src_dir_cache:
                        self._src_dir_cache[x["src_parent_str"]][1].pop(_norm_cloud_name(PurePosixPath(src).name), None)
                    moved_ok.append(x)
                continue

            # 批量移动返回 False 或抛异常：先查目标目录识别可能已部分移入的文件，其余降级单文件旧路径
            present_in_dst: set[str] = set()
            list_fn = getattr(client, "list", None)
            if callable(list_fn):
                try:
                    self._pace()
                    children = list_fn(dest_dir)
                    if isinstance(children, (list, tuple)):
                        fresh_map: dict[str, object] = {}
                        for child in children:
                            cid = str(getattr(child, "fileid", "") or "")
                            cname = _norm_cloud_name(str(getattr(child, "name", "") or ""))
                            if cid:
                                present_in_dst.add(cid)
                            if cid and cname:
                                fresh_map[cname] = child
                        _bounded_cache_set(self._dst_dir_cache, dst_dir, fresh_map)
                except Exception:
                    present_in_dst = set()
            for x in chunk:
                fid = str(x["source"].fileid)
                src = str(x["entry"].get("source_path") or "")
                if fid in present_in_dst:
                    self._resolved_item_cache.pop(src, None)
                    if x["src_parent_str"] in self._src_dir_cache:
                        self._src_dir_cache[x["src_parent_str"]][1].pop(_norm_cloud_name(PurePosixPath(src).name), None)
                    moved_ok.append(x)
                else:
                    self._resolved_item_cache.pop(src, None)
                    fallback.append(x["entry"])

        return {"moved": moved_ok, "fallback": fallback, "blocked": blocked, "batch_calls": batch_calls}

    def rename_after_batch_move(self, moved_ctx: dict) -> tuple[dict | None, str]:
        """对批量移动后的单条执行重命名（仅 orig_name != target_name 时发请求）；
        先短间隔重试 1 次，仍失败记录真实 115 错误码并带 2 次退避重试补偿移回原父目录；重名冲突在 moved_ctx 中标记为 blocked。
        """
        source = moved_ctx["source"]
        orig_name = moved_ctx["orig_name"]
        orig_parent_cid = moved_ctx["orig_parent_cid"]
        dst_norm = moved_ctx["dst_norm"]
        dst_posix = moved_ctx["dst_posix"]
        dest_dir = moved_ctx["dest_dir"]
        dst_parent_str = str(dst_posix.parent)
        src = str(moved_ctx["entry"].get("source_path") or "")
        intermediate_path = f"{dst_parent_str.rstrip('/')}/{orig_name}"

        client = self._get_client(probe_path=dst_parent_str)

        def _compensate_move(renamed: bool) -> str:
            return self._compensate_move_with_retry(
                client, source, orig_name, orig_parent_cid, renamed=renamed,
            )

        renamed = False
        moved_ctx["_rename_conflict_blocked"] = False
        if orig_name != dst_posix.name:
            ok_rename, ren_detail, is_conflict = self._rename_file_with_detail(client, source, dst_posix.name)
            if not ok_rename:
                comp = _compensate_move(False)
                if is_conflict:
                    moved_ctx["_rename_conflict_blocked"] = True
                    return (
                        None,
                        f"115 批量移动后重命名命中同名冲突（已移回大包留待核查）: {src} -> {dst_norm} "
                        f"(detail={ren_detail}, intermediate={intermediate_path}, compensate={comp})",
                    )
                return (
                    None,
                    f"115 批量移动后重命名失败: {src} -> {dst_norm} "
                    f"(detail={ren_detail}, intermediate={intermediate_path}, compensate={comp})",
                )
            renamed = True

        if dst_parent_str in self._dst_dir_cache:
            self._dst_dir_cache[dst_parent_str][_norm_cloud_name(dst_posix.name)] = source

        return {
            "path": dst_norm,
            "fileid": str(getattr(source, "fileid", "")),
            "pickcode": str(getattr(source, "pickcode", "") or moved_ctx["entry"].get("source_pickcode") or ""),
            "size": int(getattr(source, "size", 0) or 0),
            "_deferred_verify": {
                "dest_dir": dest_dir,
                "dst_posix": dst_posix,
                "dst_norm": dst_norm,
                "expected_fileid": str(source.fileid),
                "compensate": lambda: _compensate_move(renamed),
                "intermediate_path": intermediate_path,
            },
        }, ""

    def move_back_unrenamed_batch(self, moved_ctxs: list[dict]) -> None:
        """取消时将已批移但尚未重命名的文件按原父目录批量归位（恢复到源路径，便于续跑）。"""
        if not moved_ctxs:
            return
        by_parent: dict[str, list[dict]] = {}
        for ctx in moved_ctxs:
            pcid = str(ctx.get("orig_parent_cid") or "").strip()
            if pcid.isdigit():
                by_parent.setdefault(pcid, []).append(ctx)
        if not by_parent:
            return
        client = self._get_client(probe_path=str(moved_ctxs[0]["dst_posix"].parent))
        request_api = getattr(client, "_request_api", None)
        if not callable(request_api):
            return
        for pcid, group in by_parent.items():
            fids_str = ",".join(str(int(c["source"].fileid)) for c in group)
            try:
                self._pace()
                resp = request_api(
                    "POST",
                    "/open/ufile/move",
                    retry_limit=0,
                    data={"file_ids": fids_str if len(group) > 1 else int(group[0]["source"].fileid), "to_cid": int(pcid)},
                )
                if isinstance(resp, dict) and resp.get("state"):
                    continue
            except Exception:
                pass
            for c in group:
                try:
                    self._pace()
                    request_api(
                        "POST",
                        "/open/ufile/move",
                        retry_limit=0,
                        data={"file_ids": int(c["source"].fileid), "to_cid": int(pcid)},
                    )
                except Exception:
                    pass

    def list_files_recursive(
        self,
        root_path: str,
        *,
        max_dirs: int = 200,
        delay_seconds: float = 1.5,
        retries: int = 2,
    ) -> list[dict]:
        """只读递归列举指定 115 目录下的所有文件（内置温和限速与风控感知，保留 fileid/pickcode/sha1/size）。"""
        client = self._get_client(probe_path=root_path)
        root_item = client.get_item_strict(Path(root_path))
        if root_item is None:
            return []
        files: list[dict] = []
        queue = [root_item]
        visited = 0
        while queue and visited < max_dirs:
            cur = queue.pop(0)
            if visited > 0 and delay_seconds > 0:
                sleep(delay_seconds)
            visited += 1
            children = None
            last_err = None
            for attempt in range(max(1, int(retries))):
                try:
                    children = client.list(cur) or []
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    # 若宿主客户端已进入风控冷却则立即停止重试，避免放大限流。
                    limit_until = getattr(client, "_limit_until", 0) or 0
                    if limit_until > time():
                        break
                    sleep(2.0 * (attempt + 1))
            if last_err is not None:
                raise last_err
            for child in children:
                kind = getattr(child, "type", "file")
                child_path = str(getattr(child, "path", "") or "").rstrip("/")
                if kind == "dir":
                    queue.append(child)
                else:
                    files.append({
                        "id": str(getattr(child, "fileid", "") or ""),
                        "provider_id": str(getattr(child, "fileid", "") or ""),
                        "kind": "file",
                        "path": child_path,
                        "name": str(getattr(child, "name", "") or PurePosixPath(child_path).name),
                        "size": int(getattr(child, "size", 0) or 0),
                        "sha1": str(getattr(child, "sha1", "") or "").lower(),
                        "pickcode": str(getattr(child, "pickcode", "") or ""),
                    })
        return files


def _ensure_tables(db) -> None:
    ensure_ledger_schema(db)
    for ddl in _EXEC_DDL:
        db.execute(ddl)
    existing_step_cols = {
        row[1] for row in db.execute("PRAGMA table_info(core_execution_steps)").fetchall()
    }
    for col_name, col_def in _EXEC_STEP_EXTRA_COLUMNS:
        if col_name not in existing_step_cols:
            db.execute(f"ALTER TABLE core_execution_steps ADD COLUMN {col_name} {col_def}")


def _is_sqlite_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "locked" in text or "busy" in text
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


def _write_with_lock_retry(store, fn, *, max_attempts: int = 5, base_delay: float = 0.1):
    """对瞬时 SQLite 写锁竞争自动退避重试，避免偶发 database is locked 导致已移动文件无谓回滚。"""
    last_exc: BaseException | None = None
    for attempt in range(max(1, int(max_attempts))):
        try:
            with store.write() as db:
                return fn(db)
        except Exception as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= max_attempts - 1:
                raise
            last_exc = exc
            sleep(base_delay * (2 ** attempt))
    if last_exc is not None:
        raise last_exc


def _restore_ledger_row(db, work_key: str, old_ledger_json: str, *, schema_ensured: bool = False) -> None:
    if not schema_ensured:
        ensure_ledger_schema(db)
    if old_ledger_json:
        old = json.loads(old_ledger_json)
        db.execute(
            """
            INSERT INTO core_library_ledger(
                work_key, media_type, tmdb_id, title, year, season, episode,
                object_id, provider_id, pickcode, sha1, size, cloud_path,
                rule_group, priority_rank, priority_label, pri_order,
                strm_path, strm_status, top_category, category, poster_url, original_name, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(work_key) DO UPDATE SET
                title=excluded.title, year=excluded.year,
                object_id=excluded.object_id, provider_id=excluded.provider_id,
                pickcode=excluded.pickcode, sha1=excluded.sha1, size=excluded.size,
                cloud_path=excluded.cloud_path, rule_group=excluded.rule_group,
                priority_rank=excluded.priority_rank, priority_label=excluded.priority_label,
                pri_order=excluded.pri_order, strm_path=excluded.strm_path,
                strm_status=excluded.strm_status, top_category=excluded.top_category,
                category=excluded.category, poster_url=excluded.poster_url,
                original_name=excluded.original_name, updated_at=excluded.updated_at
            """,
            (
                old["work_key"], old["media_type"], old["tmdb_id"], old["title"],
                old.get("year"), old.get("season"), old.get("episode"),
                old["object_id"], old["provider_id"], old.get("pickcode", ""), old.get("sha1", ""),
                int(old.get("size", 0)), old["cloud_path"], old.get("rule_group", ""),
                int(old.get("priority_rank", 999)), old.get("priority_label", "未命中"),
                int(old.get("pri_order", 0)), old.get("strm_path", ""),
                old.get("strm_status", "missing"), old.get("top_category", ""),
                old.get("category", ""), old.get("poster_url", ""), old.get("original_name", ""),
                int(old.get("updated_at", 0)),
            ),
        )
    else:
        db.execute("DELETE FROM core_library_ledger WHERE work_key=?", (work_key,))
    invalidate_library_ledger_cache()


def _build_scrape_group_key(strm_path: str, payload: dict) -> str:
    """按作品/季生成后台刮削合并键：同部剧集同季合并为 1 次刮削，电影按作品独立刮削。"""
    mtype = str(payload.get("media_type") or "movie").strip().lower()
    tmdb_id = str(payload.get("tmdb_id") or "").strip()
    season = payload.get("season")
    if mtype == "tv" and tmdb_id and season is not None:
        try:
            return f"tv:{tmdb_id}:S{int(season):02d}"
        except (TypeError, ValueError):
            pass
    if tmdb_id:
        return f"{mtype}:{tmdb_id}:{strm_path}"
    return f"path:{strm_path}"


class AsyncScrapeQueue:
    """后台异步增量刮削队列（按作品/季合并去重 + 失败自动重试 + 插件停止干净退出，绝不阻塞执行主循环）。"""

    def __init__(
        self,
        *,
        write_store_factory=None,
        max_attempts: int = 2,
        retry_delay: float = 0.5,
        dedupe_ttl_seconds: float = 600.0,
    ) -> None:
        self._write_store_factory = write_store_factory
        self._max_attempts = max(1, int(max_attempts))
        self._retry_delay = max(0.0, float(retry_delay))
        self._dedupe_ttl = max(0.0, float(dedupe_ttl_seconds))
        self._lock = Lock()
        self._stop_event = Event()
        self._has_work = Event()
        self._idle_event = Event()
        self._idle_event.set()
        self._pending_order: list[str] = []
        self._pending_by_key: dict[str, dict] = {}
        self._inflight_key: str = ""
        self._inflight_step_ids: list[int] = []
        self._completed_at: dict[str, float] = {}
        self._failed_at: dict[str, tuple[float, str]] = {}
        self._worker: Thread | None = None
        self._stats = {"enqueued": 0, "merged": 0, "succeeded": 0, "failed": 0, "retries": 0}

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = Thread(target=self._run_loop, name="pt115-async-scrape", daemon=True)
        self._worker.start()

    def enqueue(
        self,
        adapter,
        strm_path: str,
        payload: dict,
        *,
        step_id: int | None = None,
    ) -> str:
        """非阻塞入队；同作品/季仍在队列、处理中或近期已刮削完成时直接合并去重。"""
        if not strm_path:
            return "skipped"
        gkey = _build_scrape_group_key(strm_path, payload)
        now_mono = monotonic()
        already_done_step_id: int | None = None
        already_failed_info: tuple[int, str] | None = None
        outcome = "queued"
        with self._lock:
            if self._stop_event.is_set() and (self._worker is not None and not self._worker.is_alive()):
                self._stop_event.clear()
            done_ts = self._completed_at.get(gkey)
            fail_entry = self._failed_at.get(gkey)
            if done_ts is not None and (now_mono - done_ts) <= self._dedupe_ttl:
                self._stats["merged"] += 1
                outcome = "merged_completed"
                already_done_step_id = step_id
            elif fail_entry is not None and (now_mono - fail_entry[0]) <= self._dedupe_ttl:
                self._stats["merged"] += 1
                outcome = "merged_failed"
                if step_id is not None:
                    already_failed_info = (int(step_id), fail_entry[1])
            elif gkey == self._inflight_key:
                if step_id is not None:
                    self._inflight_step_ids.append(int(step_id))
                self._stats["merged"] += 1
                outcome = "merged_inflight"
            elif gkey in self._pending_by_key:
                if step_id is not None:
                    self._pending_by_key[gkey]["step_ids"].append(int(step_id))
                self._stats["merged"] += 1
                outcome = "merged_pending"
            else:
                self._pending_by_key[gkey] = {
                    "key": gkey,
                    "adapter": adapter,
                    "strm_path": strm_path,
                    "payload": dict(payload),
                    "step_ids": [int(step_id)] if step_id is not None else [],
                }
                self._pending_order.append(gkey)
                self._stats["enqueued"] += 1
                self._idle_event.clear()
                self._ensure_worker_locked()
                self._has_work.set()

        if already_done_step_id is not None:
            self._persist_step_scrape_result([int(already_done_step_id)], scraped=True, error_msg="")
        elif already_failed_info is not None:
            self._persist_step_scrape_result([already_failed_info[0]], scraped=False, error_msg=already_failed_info[1])
        return outcome

    def _persist_step_scrape_result(self, step_ids: list[int], *, scraped: bool, error_msg: str) -> None:
        if not step_ids or not callable(self._write_store_factory):
            return
        try:
            with self._write_store_factory() as store:
                now_ts = int(time() * 1000)
                if scraped:
                    def _mark_ok(db) -> None:
                        ph = ",".join("?" for _ in step_ids)
                        db.execute(
                            f"UPDATE core_execution_steps SET scraped=1, updated_at=? WHERE id IN ({ph})",
                            (now_ts, *step_ids),
                        )
                    _write_with_lock_retry(store, _mark_ok)
                else:
                    msg = f"后台刮削失败已降级保留STRM（可稍后在资源库补刮削）: {error_msg}"
                    def _mark_fail(db) -> None:
                        ph = ",".join("?" for _ in step_ids)
                        db.execute(
                            f"UPDATE core_execution_steps SET error=?, updated_at=? WHERE id IN ({ph}) AND status='done' AND error=''",
                            (msg, now_ts, *step_ids),
                        )
                    _write_with_lock_retry(store, _mark_fail)
        except Exception:
            pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            item = None
            with self._lock:
                if self._pending_order:
                    gkey = self._pending_order.pop(0)
                    item = self._pending_by_key.pop(gkey, None)
                    if item is not None:
                        self._inflight_key = gkey
                        self._inflight_step_ids = list(item["step_ids"])
                else:
                    self._inflight_key = ""
                    self._inflight_step_ids = []
                    self._has_work.clear()
                    self._idle_event.set()
            if item is None:
                self._has_work.wait(timeout=0.5)
                continue

            scraped_ok = False
            last_err = ""
            adapter = item["adapter"]
            for attempt in range(self._max_attempts):
                if self._stop_event.is_set():
                    break
                if attempt > 0:
                    with self._lock:
                        self._stats["retries"] += 1
                    if self._retry_delay > 0:
                        self._stop_event.wait(timeout=self._retry_delay)
                        if self._stop_event.is_set():
                            break
                try:
                    res = adapter.scrape_strm(item["strm_path"], item["payload"])
                    if (res or {}).get("scraped", False):
                        scraped_ok = True
                        last_err = ""
                        break
                    last_err = str((res or {}).get("error") or "unknown")
                except Exception as exc:
                    last_err = str(exc)

            with self._lock:
                all_step_ids = list(dict.fromkeys(self._inflight_step_ids))
                self._inflight_key = ""
                self._inflight_step_ids = []
                if scraped_ok:
                    self._completed_at[item["key"]] = monotonic()
                    self._failed_at.pop(item["key"], None)
                    self._stats["succeeded"] += 1
                elif not self._stop_event.is_set():
                    self._failed_at[item["key"]] = (monotonic(), last_err or "unknown")
                    self._stats["failed"] += 1
                    _log_mp(
                        "warning",
                        "PT115 后台刮削失败（已尝试 %d 次，可稍后通过定点重扫或补齐STRM重试）: key=%s path=%s err=%s",
                        self._max_attempts,
                        item["key"],
                        item["strm_path"],
                        last_err or "unknown",
                    )

            if scraped_ok or (not self._stop_event.is_set() and last_err):
                self._persist_step_scrape_result(all_step_ids, scraped=scraped_ok, error_msg=last_err)

            with self._lock:
                if not self._pending_order and not self._inflight_key:
                    self._idle_event.set()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                **self._stats,
                "pending": len(self._pending_order) + (1 if self._inflight_key else 0),
            }

    def wait_idle(self, timeout: float = 5.0) -> bool:
        return self._idle_event.wait(timeout=timeout)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._has_work.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        with self._lock:
            self._pending_order.clear()
            self._pending_by_key.clear()
            self._inflight_key = ""
            self._inflight_step_ids = []
            self._idle_event.set()


def execute_core_tasks(
    store,
    tasks: list[dict],
    config: CoreLoopConfig,
    adapter: MPNativeAdapter,
    *,
    storage=None,
    dry_run: bool = True,
    now: int | None = None,
    on_progress=None,
    cancel_event=None,
    pre_exec_probe: bool = False,
    pre_exec_probe_fn=None,
    scrape_queue: AsyncScrapeQueue | None = None,
) -> dict:
    """执行已选中的 ADD/UPGRADE 任务，支持 Dry-Run 模拟与显式开启后的真实 115 执行闭环。"""
    if not dry_run and not config.real_115_write_enabled:
        raise PermissionError("real_115_write_disabled")
    if storage is None:
        if dry_run:
            initial = {}
            for task in tasks:
                if task.get("source_path"):
                    initial[task["source_path"]] = {"path": task["source_path"], "pickcode": task.get("pickcode", "")}
                existing = task.get("existing") or {}
                if existing.get("cloud_path"):
                    initial[existing["cloud_path"]] = {"path": existing["cloud_path"], "pickcode": existing.get("pickcode", "")}
            storage = SandboxCloudStorage(initial)
        else:
            storage = MPStorageAdapter(config.u115_storage)

    is_real = bool(getattr(storage, "is_real_storage", False)) and not dry_run
    real_writes = 0
    stamp = int(time() * 1000) if now is None else int(now)
    run_id = f"run-{stamp}-{uuid4().hex[:6]}"
    batch_t0 = monotonic()
    timing_acc = {
        "batch_init_s": 0.0,
        "pre_probe_s": 0.0,
        "move_s": 0.0,
        "rename_s": 0.0,
        "verify_s": 0.0,
        "db_write_s": 0.0,
        "strm_io_s": 0.0,
    }
    def _insert_run(db) -> None:
        _ensure_tables(db)
        ensure_ledger_schema(db)
        db.execute(
            """
            INSERT INTO core_execution_runs(
                run_id, mode, status, total_steps, done_steps, failed_steps,
                rolled_back_steps, real_115_writes, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (run_id, "live" if is_real else "dry_run", "running", len(tasks), 0, 0, 0, 0, stamp, stamp),
        )

    _t_db = monotonic()
    _write_with_lock_retry(store, _insert_run)
    timing_acc["db_write_s"] += monotonic() - _t_db

    done_count = failed_count = rolled_count = blocked_count = 0
    skipped_exists_count = skipped_missing_count = 0
    step_results: list[dict] = []

    def _storage_exists(path_str: str, *, file_id: str = "", pickcode: str = "") -> bool:
        if isinstance(storage, (MPStorageAdapter, SandboxCloudStorage)):
            return bool(storage.exists(path_str, file_id=file_id, pickcode=pickcode))
        return bool(storage.exists(path_str))

    def _storage_exists_target(path_str: str) -> bool:
        if isinstance(storage, MPStorageAdapter):
            return bool(storage.exists_target(path_str))
        return _storage_exists(path_str)

    def _storage_move(
        src_str: str,
        dst_str: str,
        *,
        file_id: str = "",
        pickcode: str = "",
        skip_target_check: bool = False,
        defer_verify: bool = False,
    ) -> dict:
        if isinstance(storage, MPStorageAdapter):
            return storage.move_and_rename(
                src_str,
                dst_str,
                file_id=file_id,
                pickcode=pickcode,
                skip_target_check=skip_target_check,
                defer_verify=defer_verify,
            )
        if isinstance(storage, SandboxCloudStorage):
            return storage.move_and_rename(src_str, dst_str, file_id=file_id, pickcode=pickcode)
        return storage.move_and_rename(src_str, dst_str)

    # 方案 A（纯只读/去重优化，不改写接口）：统计同源/同目标季目录的 ADD 任务数，用于按季一次 list 批查与批核验
    src_dir_counts: dict[str, int] = {}
    dst_dir_counts: dict[str, int] = {}
    dst_dir_remaining: dict[str, int] = {}
    can_batch_read = isinstance(storage, MPStorageAdapter) and not dry_run
    if can_batch_read:
        for t in tasks:
            if str(t.get("decision") or "") != "ADD" or t.get("force_execute") is True:
                continue
            sp = str(t.get("source_path") or "")
            tp = normalize_lower_ext(str(((t.get("target") or t.get("manual_target") or {}).get("target_path")) or ""))
            if sp and "*" not in sp:
                sd = str(PurePosixPath(sp).parent)
                if sd and sd != "/":
                    src_dir_counts[sd] = src_dir_counts.get(sd, 0) + 1
            if tp:
                dd = str(PurePosixPath(tp).parent)
                if dd and dd != "/":
                    dst_dir_counts[dd] = dst_dir_counts.get(dd, 0) + 1
                    dst_dir_remaining[dd] = dst_dir_remaining.get(dd, 0) + 1

    pending_verify_by_dir: dict[str, list[dict]] = {}
    pending_move_by_dir: dict[str, list[dict]] = {}

    def _finalize_post_move(
        rec: dict,
        *,
        verified_item=None,
        verify_error: str = "",
        blocked_reason: str = "",
        block_kind: str = "",
        demote_keep_code: str = "",
    ) -> None:
        nonlocal done_count, failed_count, rolled_count, blocked_count
        idx_i = rec["idx"]
        task_i = rec["task"]
        work_key_i = rec["work_key"]
        decision_i = rec["decision"]
        source_path_i = rec["source_path"]
        target_path_i = rec["target_path"]
        staging_path_i = rec["staging_path"]
        old_cloud_path_i = rec["old_cloud_path"]
        old_ledger_json_i = rec["old_ledger_json"]
        old_strm_path_i = rec["old_strm_path"]
        old_strm_content_i = rec["old_strm_content"]
        intent_step_id_i = rec["intent_step_id"]
        staged_old_i = rec["staged_old"]
        moved_meta_i = rec["moved_meta"]

        wrote_strm_i = False
        removed_old_strm_i = False
        strm_path_i = ""
        scraped_i = False
        error_msg_i = ""
        new_ledger_entry_i = None
        async_scrape_req: tuple[str, dict] | None = None
        need_restore_old_ledger = False

        if blocked_reason:
            step_status_i = "blocked"
            error_msg_i = blocked_reason
            blocked_count += 1
            failed_count += 1
        elif verify_error:
            step_status_i = "rolled_back"
            error_msg_i = verify_error
            failed_count += 1
            rolled_count += 1
        else:
            try:
                effective_pickcode = str(
                    getattr(verified_item, "pickcode", "")
                    or (moved_meta_i or {}).get("pickcode")
                    or task_i.get("pickcode")
                    or ""
                )
                # 3. 计算本地 .strm 路径
                strm_path_i = compute_local_strm_path(target_path_i, config.u115_library_roots, config.local_strm_root)
                if dry_run:
                    if config.local_strm_root and config.strm_helper_origin and effective_pickcode:
                        build_p115_strm_url(
                            config.strm_helper_origin,
                            effective_pickcode,
                            PurePosixPath(target_path_i).name,
                            url_format=config.strm_url_format,
                        )
                    scraped_i = False
                    wrote_strm_i = False
                else:
                    if config.local_strm_root and config.strm_helper_origin:
                        strm_url = build_p115_strm_url(
                            config.strm_helper_origin,
                            effective_pickcode,
                            PurePosixPath(target_path_i).name,
                            url_format=config.strm_url_format,
                        )
                        _t_strm = monotonic()
                        write_local_strm(strm_path_i, config.local_strm_root, strm_url)
                        timing_acc["strm_io_s"] += monotonic() - _t_strm
                        wrote_strm_i = True
                    if (
                        decision_i == "UPGRADE"
                        and old_strm_path_i
                        and config.local_strm_root
                        and (not strm_path_i or Path(old_strm_path_i).resolve() != Path(strm_path_i).resolve())
                    ):
                        _t_strm = monotonic()
                        cleanup_old_version_strm_and_nfo(
                            old_strm_path_i,
                            config.local_strm_root,
                            keep_dir=str(Path(strm_path_i).parent) if strm_path_i else "",
                        )
                        timing_acc["strm_io_s"] += monotonic() - _t_strm
                        removed_old_strm_i = True

                    # 4. 触发 MP 原生二次刮削：
                    # - 生产批量执行传入 scrape_queue 时入后台异步队列（按作品/季合并去重，不阻塞入库主循环）；
                    # - 未传 scrape_queue 时保留原有同步刮削与降级逻辑以兼容直接调用。
                    scrape_payload = {
                        "media_type": task_i.get("media_type"),
                        "tmdb_id": task_i.get("tmdb_id"),
                        "title": task_i.get("title"),
                        "year": task_i.get("year"),
                        "season": task_i.get("season"),
                        "episode": task_i.get("episode"),
                        "poster_url": str(
                            task_i.get("poster_url")
                            or (task_i.get("existing") or {}).get("poster_url")
                            or ""
                        ),
                    }
                    if scrape_queue is not None:
                        async_scrape_req = (strm_path_i, scrape_payload)
                        scraped_i = False
                    else:
                        scrape_err = ""
                        scraped_i = False
                        for _attempt in range(2):
                            try:
                                scrape_res = adapter.scrape_strm(strm_path_i, scrape_payload)
                                if (scrape_res or {}).get("scraped", False):
                                    scraped_i = True
                                    scrape_err = ""
                                    break
                                scrape_err = str((scrape_res or {}).get("error") or "unknown")
                            except Exception as s_exc:
                                scrape_err = str(s_exc)
                        if not scraped_i:
                            error_msg_i = f"刮削失败已降级保留STRM（可稍后在资源库补刮削）: {scrape_err}"

                # 5. 准备 115 资源库账本记录（与下方 steps + runs 合并为单次原子写事务）
                if not dry_run:
                    prio = task_i.get("priority") or {}
                    top_cat, sub_cat = infer_directory_categories(
                        target_path_i, config.u115_library_roots, title=str(task_i.get("title") or ""),
                    )
                    new_ledger_entry_i = {
                        "work_key": work_key_i,
                        "media_type": str(task_i.get("media_type") or "movie"),
                        "tmdb_id": str(task_i.get("tmdb_id") or ""),
                        "title": str(task_i.get("title") or PurePosixPath(target_path_i).stem),
                        "year": task_i.get("year"),
                        "season": task_i.get("season"),
                        "episode": task_i.get("episode"),
                        "object_id": str(task_i.get("object_id") or ""),
                        "provider_id": str(task_i.get("provider_id") or task_i.get("object_id") or ""),
                        "pickcode": str(effective_pickcode or task_i.get("pickcode") or ""),
                        "sha1": str(task_i.get("sha1") or "").lower(),
                        "size": int(task_i.get("size") or 0),
                        "cloud_path": target_path_i,
                        "rule_group": str(prio.get("rule_group") or config.priority_rule_group),
                        "priority_rank": int(prio.get("rank") or 999),
                        "priority_label": str(prio.get("label") or "未命中"),
                        "pri_order": int(prio.get("pri_order") or 0),
                        "strm_path": strm_path_i,
                        "strm_status": "present" if wrote_strm_i else "missing",
                        "top_category": top_cat,
                        "category": sub_cat or str(task_i.get("category") or ""),
                        "poster_url": str(task_i.get("poster_url") or ""),
                        "original_name": PurePosixPath(source_path_i).name,
                        "updated_at": stamp,
                    }
                step_status_i = "done"
                done_count += 1
            except Exception as exc:
                error_msg_i = str(exc)
                if wrote_strm_i and strm_path_i:
                    cleanup_local_strm_artifacts(strm_path_i, config.local_strm_root)
                if (removed_old_strm_i or (wrote_strm_i and old_strm_path_i and strm_path_i and Path(old_strm_path_i).resolve() == Path(strm_path_i).resolve())) and old_strm_path_i and old_strm_content_i and config.local_strm_root:
                    write_local_strm(old_strm_path_i, config.local_strm_root, old_strm_content_i)
                if _storage_exists(target_path_i):
                    _storage_move(target_path_i, source_path_i)
                if staged_old_i and staging_path_i and _storage_exists(staging_path_i):
                    _storage_move(staging_path_i, old_cloud_path_i)
                if not dry_run:
                    need_restore_old_ledger = True
                step_status_i = "rolled_back"
                failed_count += 1
                rolled_count += 1

        new_ledger_json_i = json.dumps(new_ledger_entry_i, ensure_ascii=False) if new_ledger_entry_i and step_status_i == "done" else ""

        def _update_ledger_step_and_run_i(db) -> None:
            now_ts = int(time() * 1000)
            if not dry_run:
                if step_status_i == "done" and new_ledger_json_i:
                    _restore_ledger_row(db, work_key_i, new_ledger_json_i, schema_ensured=True)
                elif need_restore_old_ledger:
                    _restore_ledger_row(db, work_key_i, old_ledger_json_i, schema_ensured=True)
            db.execute(
                """
                UPDATE core_execution_steps
                SET status=?, strm_path=?, scraped=?, error=?,
                    new_ledger_json=?, old_strm_path=?, old_strm_content=?, updated_at=?
                WHERE id=?
                """,
                (
                    step_status_i, strm_path_i, int(scraped_i), error_msg_i,
                    new_ledger_json_i, old_strm_path_i, old_strm_content_i, now_ts,
                    intent_step_id_i,
                ),
            )
            db.execute(
                """
                UPDATE core_execution_runs
                SET done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=?
                WHERE run_id=?
                """,
                (done_count, failed_count, rolled_count, real_writes, now_ts, run_id),
            )

        _t_db = monotonic()
        _write_with_lock_retry(store, _update_ledger_step_and_run_i)
        timing_acc["db_write_s"] += monotonic() - _t_db
        if scrape_queue is not None and step_status_i == "done" and async_scrape_req is not None:
            scrape_queue.enqueue(
                adapter,
                async_scrape_req[0],
                async_scrape_req[1],
                step_id=intent_step_id_i,
            )
        step_entry = {
            "step_order": idx_i,
            "object_id": str(task_i.get("object_id") or ""),
            "work_key": work_key_i,
            "decision": decision_i,
            "status": step_status_i,
            "source_path": source_path_i,
            "target_path": target_path_i,
            "staging_path": staging_path_i,
            "strm_path": strm_path_i,
            "scraped": scraped_i,
            "error": error_msg_i,
        }
        if block_kind:
            step_entry["block_kind"] = block_kind
        if demote_keep_code:
            step_entry["demote_keep_code"] = demote_keep_code
        step_results.append(step_entry)
        if on_progress is not None:
            on_progress({
                "processed_files": idx_i,
                "total_files": len(tasks),
                "recognized": done_count,
                "unrecognized": failed_count,
                "current_path": target_path_i,
                "message": f"正在执行批次 {run_id} ({idx_i}/{len(tasks)})：完成 {done_count} / 失败 {failed_count}",
            })

    def _flush_pending_verify_dir(dst_dir: str) -> None:
        pending_recs = pending_verify_by_dir.pop(dst_dir, None)
        if not pending_recs:
            return
        if not isinstance(storage, MPStorageAdapter):
            for rec in pending_recs:
                _finalize_post_move(rec)
            return
        metas = [rec["moved_meta"]["_deferred_verify"] for rec in pending_recs]
        _t_ver = monotonic()
        try:
            verified_map = storage.verify_moved_batch(dst_dir, metas)
        except Exception as batch_exc:
            timing_acc["verify_s"] += monotonic() - _t_ver
            # 极端兜底：即使 verify_moved_batch 外层异常，也必须逐项补偿并收尾，绝不丢弃任何已移动记录
            for rec in pending_recs:
                meta = rec["moved_meta"]["_deferred_verify"]
                comp = ""
                comp_fn = meta.get("compensate")
                if callable(comp_fn):
                    try:
                        comp = str(comp_fn() or "")
                    except Exception:
                        comp = "compensate_failed"
                _finalize_post_move(
                    rec,
                    verify_error=f"115 批量核验异常: {batch_exc} (compensate={comp})",
                )
            return
        timing_acc["verify_s"] += monotonic() - _t_ver
        for rec in pending_recs:
            fid = str(rec["moved_meta"]["_deferred_verify"].get("expected_fileid") or "")
            hit_item, v_err = verified_map.get(fid, (None, f"115 移动目标身份核验缺失: {rec['target_path']}"))
            _finalize_post_move(rec, verified_item=hit_item, verify_error=v_err)

    def _run_single_move_fallback(entry: dict) -> None:
        """批量移动降级/拆出项的单文件旧路径执行（含完整异常处理与收尾）。"""
        nonlocal done_count, failed_count, rolled_count, blocked_count, real_writes, skipped_exists_count, skipped_missing_count
        idx_i = entry["idx"]
        task_i = entry["task"]
        work_key_i = entry["work_key"]
        decision_i = entry["decision"]
        source_path_i = entry["source_path"]
        target_path_i = entry["target_path"]
        intent_step_id_i = entry["intent_step_id"]
        old_ledger_json_i = entry["old_ledger_json"]
        source_fid_i = entry["source_file_id"]
        source_pc_i = entry["source_pickcode"]

        try:
            _t_mv = monotonic()
            moved_meta_i = _storage_move(
                source_path_i,
                target_path_i,
                file_id=source_fid_i,
                pickcode=source_pc_i,
                skip_target_check=False,
                defer_verify=False,
            )
            timing_acc["move_s"] += monotonic() - _t_mv
            if is_real:
                real_writes += 1
            _t_db = monotonic()
            _write_with_lock_retry(
                store,
                lambda db: db.execute(
                    "UPDATE core_execution_steps SET status='moved', updated_at=? WHERE id=?",
                    (int(time() * 1000), intent_step_id_i),
                ),
            )
            timing_acc["db_write_s"] += monotonic() - _t_db
            _finalize_post_move({**entry, "moved_meta": moved_meta_i})
            return
        except NameConflictBlockedError as exc:
            st_i = "blocked"
            err_i = str(exc)
            blocked_count += 1
            failed_count += 1
        except FileExistsError as exc:
            st_i = "skipped_exists"
            err_i = f"115 目标文件已存在（视为已入库跳过）: {exc}"
            skipped_exists_count += 1
            done_count += 1
        except FileNotFoundError as exc:
            st_i = "source_missing"
            err_i = f"115 源文件不存在（已自动剔除出待处理）: {exc}"
            skipped_missing_count += 1
        except Exception as exc:
            st_i = "rolled_back"
            err_i = str(exc)
            failed_count += 1
            rolled_count += 1
            if not dry_run:
                _t_db = monotonic()
                _write_with_lock_retry(
                    store,
                    lambda db: _restore_ledger_row(db, work_key_i, old_ledger_json_i, schema_ensured=True),
                )
                timing_acc["db_write_s"] += monotonic() - _t_db

        def _upd_fb(db) -> None:
            now_ts = int(time() * 1000)
            db.execute(
                "UPDATE core_execution_steps SET status=?, error=?, updated_at=? WHERE id=?",
                (st_i, err_i, now_ts, intent_step_id_i),
            )
            db.execute(
                "UPDATE core_execution_runs SET done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=? WHERE run_id=?",
                (done_count, failed_count, rolled_count, real_writes, now_ts, run_id),
            )

        _t_db = monotonic()
        _write_with_lock_retry(store, _upd_fb)
        timing_acc["db_write_s"] += monotonic() - _t_db
        fb_entry = {
            "step_order": idx_i,
            "object_id": str(task_i.get("object_id") or ""),
            "work_key": work_key_i,
            "decision": decision_i,
            "status": st_i,
            "source_path": source_path_i,
            "target_path": target_path_i,
            "staging_path": "",
            "strm_path": "",
            "scraped": False,
            "error": err_i,
        }
        if st_i == "blocked":
            fb_entry["block_kind"] = "name_conflict"
            fb_entry["demote_keep_code"] = "not_better_than_library"
        step_results.append(fb_entry)
        if on_progress is not None:
            on_progress({
                "processed_files": idx_i,
                "total_files": len(tasks),
                "recognized": done_count,
                "unrecognized": failed_count,
                "current_path": target_path_i,
                "message": f"正在执行批次 {run_id} ({idx_i}/{len(tasks)})：完成 {done_count} / 失败 {failed_count}",
            })

    def _mark_unmoved_cancelled(entries: list[dict], *, reason: str = "任务已取消（未移动）") -> None:
        """取消时将尚未移动的攒批步骤批量标记为 cancelled，不发任何 115 移动请求，续跑可重新拉起。"""
        if not entries:
            return
        now_ts = int(time() * 1000)
        ids_and_reasons = [(reason, now_ts, ent["intent_step_id"]) for ent in entries]
        _t_db = monotonic()
        _write_with_lock_retry(
            store,
            lambda db: db.executemany(
                "UPDATE core_execution_steps SET status='cancelled', error=?, updated_at=? WHERE id=?",
                ids_and_reasons,
            ),
        )
        timing_acc["db_write_s"] += monotonic() - _t_db
        for ent in entries:
            step_results.append({
                "step_order": ent["idx"],
                "object_id": str(ent["task"].get("object_id") or ""),
                "work_key": ent["work_key"],
                "decision": ent["decision"],
                "status": "cancelled",
                "source_path": ent["source_path"],
                "target_path": ent["target_path"],
                "staging_path": "",
                "strm_path": "",
                "scraped": False,
                "error": reason,
            })

    def _flush_pending_move_dir(dst_dir: str) -> None:
        nonlocal real_writes, blocked_count, failed_count
        move_entries = pending_move_by_dir.pop(dst_dir, None)
        if not move_entries:
            return
        # 取消守卫：已取消则绝不发起任何新移动，直接标记未移动项 cancelled
        if cancel_event is not None and cancel_event.is_set():
            _mark_unmoved_cancelled(move_entries)
            return
        if not isinstance(storage, MPStorageAdapter) or len(move_entries) < 2:
            for ent in move_entries:
                if cancel_event is not None and cancel_event.is_set():
                    _mark_unmoved_cancelled([ent])
                    continue
                _run_single_move_fallback(ent)
            return

        _t_mv = monotonic()
        bm = storage.batch_move_to_dir(move_entries, dst_dir, chunk_size=50)
        timing_acc["move_s"] += monotonic() - _t_mv
        if is_real:
            real_writes += int(bm.get("batch_calls") or 0)

        # A.1 目标文件名碰撞预检拦截项：零移动直接标 blocked 留在大包（属确定性冲突，同步时清掉待处理）
        blocked_list = list(bm.get("blocked") or [])
        if blocked_list:
            now_ts = int(time() * 1000)
            blk_rows = []
            for blk_ent, blk_reason in blocked_list:
                blocked_count += 1
                failed_count += 1
                blk_rows.append((blk_reason, now_ts, blk_ent["intent_step_id"]))
                demote_kc = (
                    "duplicate_in_package"
                    if "同批次目标文件名重复碰撞" in str(blk_reason or "")
                    else "not_better_than_library"
                )
                step_results.append({
                    "step_order": blk_ent["idx"],
                    "object_id": str(blk_ent["task"].get("object_id") or ""),
                    "work_key": blk_ent["work_key"],
                    "decision": blk_ent["decision"],
                    "status": "blocked",
                    "block_kind": "name_conflict",
                    "demote_keep_code": demote_kc,
                    "source_path": blk_ent["source_path"],
                    "target_path": blk_ent["target_path"],
                    "staging_path": "",
                    "strm_path": "",
                    "scraped": False,
                    "error": blk_reason,
                })
            def _mark_blocked_batch(db) -> None:
                db.executemany(
                    "UPDATE core_execution_steps SET status='blocked', error=?, updated_at=? WHERE id=?",
                    blk_rows,
                )
                db.execute(
                    "UPDATE core_execution_runs SET done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=? WHERE run_id=?",
                    (done_count, failed_count, rolled_count, real_writes, now_ts, run_id),
                )
            _t_db = monotonic()
            _write_with_lock_retry(store, _mark_blocked_batch)
            timing_acc["db_write_s"] += monotonic() - _t_db

        moved_list = list(bm.get("moved") or [])
        # 批移成功后一次事务批量标记所有已移动步骤为 status='moved'，消除每集 1 次独立写事务
        if moved_list:
            now_ts = int(time() * 1000)
            moved_rows = [(now_ts, m["entry"]["intent_step_id"]) for m in moved_list]
            _t_db = monotonic()
            _write_with_lock_retry(
                store,
                lambda db: db.executemany(
                    "UPDATE core_execution_steps SET status='moved', updated_at=? WHERE id=?",
                    moved_rows,
                ),
            )
            timing_acc["db_write_s"] += monotonic() - _t_db

        unrenamed_on_cancel: list[dict] = []
        for idx_m, moved_ctx in enumerate(moved_list):
            if cancel_event is not None and cancel_event.is_set():
                unrenamed_on_cancel = moved_list[idx_m:]
                break
            ent = moved_ctx["entry"]
            _t_ren = monotonic()
            moved_meta, ren_err = storage.rename_after_batch_move(moved_ctx)
            timing_acc["rename_s"] += monotonic() - _t_ren
            if ren_err or moved_meta is None:
                if moved_ctx.get("_rename_conflict_blocked"):
                    _finalize_post_move(
                        {**ent, "moved_meta": None},
                        blocked_reason=ren_err or f"115 批量移动后重命名命中同名冲突: {ent['target_path']}",
                        block_kind="name_conflict",
                        demote_keep_code="not_better_than_library",
                    )
                else:
                    _finalize_post_move(
                        {**ent, "moved_meta": None},
                        verify_error=ren_err or f"115 批量移动后重命名失败: {ent['target_path']}",
                    )
            else:
                pending_verify_by_dir.setdefault(dst_dir, []).append({**ent, "moved_meta": moved_meta})

        # 季末 1 次 list 批量核验：已移动且已改名项必须正常核验收尾（含 STRM 与台账）
        _flush_pending_verify_dir(dst_dir)

        # 若在 rename 循环中途触发取消：尚未改名的已批移项批量归位原目录并标 cancelled，不继续改名
        if unrenamed_on_cancel:
            storage.move_back_unrenamed_batch(unrenamed_on_cancel)
            _mark_unmoved_cancelled(
                [c["entry"] for c in unrenamed_on_cancel],
                reason="任务已取消（已归位原目录）",
            )

        # 同名拆出项或批量移动失败降级项走单文件旧路径（若已取消则不再移动）
        fb_list = list(bm.get("fallback") or [])
        for idx_fb, fb_ent in enumerate(fb_list):
            if cancel_event is not None and cancel_event.is_set():
                _mark_unmoved_cancelled(fb_list[idx_fb:])
                break
            _run_single_move_fallback(fb_ent)

    pre_probe_ledger_map = None
    pre_probe_exclusions = None
    prefetched_probe_cache = None
    batch_work_keys = [str(t.get("work_key") or "").strip() for t in tasks if isinstance(t, dict) and str(t.get("work_key") or "").strip()]
    should_pre_probe = bool(
        pre_exec_probe
        and not dry_run
        and (is_real or pre_exec_probe_fn is not None)
    )
    _init_t0 = monotonic()
    if not dry_run and batch_work_keys:
        # 每批一次性按本批 work_key 预取台账（供探测门与 old_ledger_json 复用，消除每集重复只读查询）
        pre_probe_ledger_map = _load_ledger_map_for_works(store, batch_work_keys)
    if should_pre_probe:
        pre_probe_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
    if not dry_run and pre_exec_probe and callable(_LOAD_CACHED_PROBES_BATCH_HOOK):
        # 每批 1 次 SQLite IN 查询批量预取 core_probe_cache，消除每集 2 次冷开连接查缓存
        prefetched_probe_cache = _LOAD_CACHED_PROBES_BATCH_HOOK(store, tasks)
    timing_acc["batch_init_s"] += monotonic() - _init_t0
    _hook_accepts_prefetch = False
    if callable(_PRE_EXEC_PROBE_HOOK):
        try:
            _hook_accepts_prefetch = "prefetched_probe_cache" in inspect.signature(_PRE_EXEC_PROBE_HOOK).parameters
        except (TypeError, ValueError):
            _hook_accepts_prefetch = False

    try:
        for idx, task in enumerate(tasks, 1):
            if cancel_event is not None and cancel_event.is_set():
                break
            raw_decision = str(task.get("decision") or "")
            force_execute = task.get("force_execute") is True
            existing = task.get("existing") or {}
            if raw_decision in ("ADD", "UPGRADE"):
                decision = raw_decision
            elif raw_decision == "KEEP_IN_PACKAGE" and force_execute:
                decision = "UPGRADE" if existing.get("cloud_path") else "ADD"
            else:
                raise ValueError(f"仅允许执行 ADD 或 UPGRADE 任务（或显式勾选强行迁移），收到: {raw_decision}")
            work_key = str(task.get("work_key") or "")
            source_path = str(task.get("source_path") or "")
            target_info = task.get("target") or task.get("manual_target") or {}
            target_path = str(target_info.get("target_path") or "")
            if force_execute and work_key and source_path and task.get("media_type") in ("movie", "tv"):
                lib_root = _pick_library_root(str(task.get("media_type")), config.u115_library_roots)
                needs_unified = not target_path
                if target_path and lib_root:
                    try:
                        rel_parts = PurePosixPath(target_path).relative_to(PurePosixPath(lib_root)).parts
                        # 例如 /影视资源/电影/片名/片名.mkv 仅 3 层（缺二级分类如 /华语电影）时强制走统一计算补全
                        if len(rel_parts) <= 3:
                            needs_unified = True
                    except ValueError:
                        pass
                if needs_unified:
                    with store.read() as db:
                        existing_paths = [
                            str(r[0]) for r in db.execute("SELECT cloud_path FROM core_library_ledger").fetchall() if r[0]
                        ]
                    rec_stub = {
                        "media_type": task.get("media_type"),
                        "tmdb_id": str(task.get("tmdb_id") or ""),
                        "title": str(task.get("title") or PurePosixPath(source_path).stem),
                        "year": task.get("year"),
                        "season": task.get("season"),
                        "episode": task.get("episode"),
                        "category": str(task.get("category") or ""),
                    }
                    recomputed = adapter.recommend_target(
                        source_path,
                        rec_stub,
                        library_root=lib_root,
                        existing_paths=existing_paths,
                        probe_info=task.get("probe_info"),
                    )
                    if recomputed and recomputed.get("target_path"):
                        target_info = recomputed
                        target_path = str(recomputed["target_path"])
            target_path = normalize_lower_ext(target_path)
            if not work_key or not source_path or not target_path:
                raise ValueError("执行任务缺少 work_key、source_path 或 target_path")

            # 执行前强制探测门：真实执行非强迁 ADD/UPGRADE 项前校验真实分辨率/编码/DV Profile，
            # 与规则判定不一致（如名称未写 DV 实为纯 P5、假 4K）时拦截留在大包，不影响其他项继续执行。
            if not dry_run and not force_execute and pre_exec_probe and callable(_PRE_EXEC_PROBE_HOOK):
                _pp_t0 = monotonic()
                if prefetched_probe_cache is not None and callable(_LOOKUP_PREFETCHED_PROBE_HOOK):
                    cached_p = _LOOKUP_PREFETCHED_PROBE_HOOK(
                        prefetched_probe_cache,
                        sha1=str(task.get("sha1") or ""),
                        pickcode=str(task.get("pickcode") or ""),
                        source_path=source_path,
                    )
                else:
                    cached_p = (
                        _GET_CACHED_PROBE_HOOK(
                            store,
                            sha1=str(task.get("sha1") or ""),
                            pickcode=str(task.get("pickcode") or ""),
                            source_path=source_path,
                        )
                        if callable(_GET_CACHED_PROBE_HOOK)
                        else None
                    )
                if should_pre_probe or cached_p is not None:
                    if pre_probe_ledger_map is None:
                        pre_probe_ledger_map = _load_ledger_map_for_works(store, batch_work_keys)
                    if pre_probe_exclusions is None:
                        pre_probe_exclusions = detect_rule_group_exclusions(adapter, config.priority_rule_group)
                    try:
                        hook_kwargs = {
                            "probe_fn": pre_exec_probe_fn,
                            "ledger_by_work": pre_probe_ledger_map,
                            "rule_exclusions": pre_probe_exclusions,
                            "cancel_event": cancel_event,
                        }
                        if _hook_accepts_prefetch and prefetched_probe_cache is not None:
                            hook_kwargs["prefetched_probe_cache"] = prefetched_probe_cache
                        gate_ok, gate_reason, updated_task = _PRE_EXEC_PROBE_HOOK(
                            store,
                            task,
                            config,
                            adapter,
                            **hook_kwargs,
                        )
                    except RuntimeError as exc:
                        timing_acc["pre_probe_s"] += monotonic() - _pp_t0
                        if callable(_IS_RATE_LIMIT_HOOK) and _IS_RATE_LIMIT_HOOK(str(exc)):
                            # 探测触发 115 限流熔断：立即停止本批后续项，避免放大风控
                            break
                        gate_ok, gate_reason, updated_task = False, f"执行前探测异常：{exc}", None
                    else:
                        timing_acc["pre_probe_s"] += monotonic() - _pp_t0
                    if not gate_ok:
                        blocked_count += 1
                        failed_count += 1
                        def _insert_blocked_step(db) -> None:
                            now_ts = int(time() * 1000)
                            db.execute(
                                """
                                INSERT INTO core_execution_steps(
                                    run_id, step_order, object_id, work_key, decision, status,
                                    source_path, target_path, staging_path, old_cloud_path,
                                    strm_path, scraped, error, old_ledger_json, new_ledger_json,
                                    old_strm_path, old_strm_content, updated_at
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                """,
                                (
                                    run_id, idx, str(task.get("object_id") or ""), work_key, decision, "blocked",
                                    source_path, target_path, "", "",
                                    "", 0, gate_reason, "", "", "", "", now_ts,
                                ),
                            )
                            db.execute(
                                """
                                UPDATE core_execution_runs
                                SET done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=?
                                WHERE run_id=?
                                """,
                                (done_count, failed_count, rolled_count, real_writes, now_ts, run_id),
                            )
                        _write_with_lock_retry(store, _insert_blocked_step)
                        is_deterministic_gate = isinstance(updated_task, dict) or ("执行前探测门拦截" in str(gate_reason or ""))
                        gate_block_kind = "probe_gate" if is_deterministic_gate else "transient_defer"
                        gate_demote_kc = ""
                        if is_deterministic_gate:
                            raw_kc = str((updated_task or {}).get("keep_reason_code") or "").strip() if isinstance(updated_task, dict) else ""
                            gate_demote_kc = (
                                raw_kc
                                if raw_kc in ("missing_unmatched", "duplicate_in_package", "unrecognized_or_excluded", "not_better_than_library")
                                else classify_deterministic_blocked_keep_code({
                                    "status": "blocked",
                                    "block_kind": "probe_gate",
                                    "error": gate_reason,
                                })
                            )
                        gate_step_entry = {
                            "step_order": idx,
                            "object_id": str(task.get("object_id") or ""),
                            "work_key": work_key,
                            "decision": decision,
                            "status": "blocked",
                            "block_kind": gate_block_kind,
                            "source_path": source_path,
                            "target_path": target_path,
                            "staging_path": "",
                            "strm_path": "",
                            "scraped": False,
                            "error": gate_reason,
                        }
                        if gate_demote_kc:
                            gate_step_entry["demote_keep_code"] = gate_demote_kc
                        step_results.append(gate_step_entry)
                        if on_progress is not None:
                            on_progress({
                                "processed_files": idx,
                                "total_files": len(tasks),
                                "recognized": done_count,
                                "unrecognized": failed_count,
                                "current_path": source_path,
                                "message": f"探测门已拦截 {PurePosixPath(source_path).name}：{gate_reason}",
                            })
                        continue
                    if isinstance(updated_task, dict) and updated_task.get("probe_info"):
                        task = {**task, "probe_info": updated_task["probe_info"]}
            old_cloud_path = str(existing.get("cloud_path") or "") if decision == "UPGRADE" else ""
            staging_root = (config.u115_staging_root or "/PT115洗版暂存").rstrip("/")
            staging_path = ""

            if pre_probe_ledger_map is not None:
                old_row = pre_probe_ledger_map.get(work_key)
                old_ledger_json = json.dumps(old_row, ensure_ascii=False) if old_row else ""
            else:
                with store.read() as db:
                    old_row = db.execute("SELECT * FROM core_library_ledger WHERE work_key=?", (work_key,)).fetchone()
                old_ledger_json = json.dumps(dict(old_row), ensure_ascii=False) if old_row else ""

            staged_old = False
            moved_new = False
            wrote_strm = False
            removed_old_strm = False
            strm_path = ""
            old_strm_path = ""
            old_strm_content = ""
            scraped = False
            error_msg = ""
            new_ledger_entry = None

            # 0. 洗版真实执行前备份旧版 .strm 内容（在写入意图日志时即持久化，防止移动后崩溃丢失备份）
            if not dry_run and decision == "UPGRADE" and old_cloud_path and config.local_strm_root:
                old_strm_path = compute_local_strm_path(
                    old_cloud_path, config.u115_library_roots, config.local_strm_root,
                )
                if old_strm_path and Path(old_strm_path).is_file():
                    old_strm_content = Path(old_strm_path).read_text(encoding="utf-8")

            # 预写意图日志（intent log）：移动前落盘，崩溃重启后可识别中断任务与旧 STRM 备份
            def _insert_intent(db):
                cur = db.execute(
                    """
                    INSERT INTO core_execution_steps(
                        run_id, step_order, object_id, work_key, decision, status,
                        source_path, target_path, staging_path, old_cloud_path,
                        strm_path, scraped, error, old_ledger_json, new_ledger_json,
                        old_strm_path, old_strm_content, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        run_id, idx, str(task.get("object_id") or ""), work_key, decision, "pending_move",
                        source_path, target_path, "", old_cloud_path,
                        "", 0, "", old_ledger_json, "", old_strm_path, old_strm_content, stamp,
                    ),
                )
                return cur.lastrowid

            _t_db = monotonic()
            intent_step_id = _write_with_lock_retry(store, _insert_intent)
            timing_acc["db_write_s"] += monotonic() - _t_db
            # 暂存路径按步骤 ID 分目录，防止同批次同名文件洗版碰撞
            if decision == "UPGRADE" and old_cloud_path:
                staging_path = f"{staging_root}/{run_id}/step_{intent_step_id}/{PurePosixPath(old_cloud_path).name}"
                _t_db = monotonic()
                _write_with_lock_retry(
                    store,
                    lambda db: db.execute(
                        "UPDATE core_execution_steps SET staging_path=? WHERE id=?",
                        (staging_path, intent_step_id),
                    ),
                )
                timing_acc["db_write_s"] += monotonic() - _t_db

            step_block_kind = ""
            step_demote_kc = ""
            try:
                source_file_id = str(task.get("provider_id") or task.get("object_id") or "").strip()
                source_pickcode = str(task.get("pickcode") or "").strip()
                src_dir_str = str(PurePosixPath(source_path).parent) if source_path else ""
                dst_dir_str = str(PurePosixPath(target_path).parent) if target_path else ""
                use_season_batch = bool(
                    can_batch_read
                    and decision == "ADD"
                    and not force_execute
                    and dst_dir_counts.get(dst_dir_str, 0) >= 2
                )
                dst_prefetch_err = ""
                if can_batch_read and decision == "ADD" and not force_execute:
                    _t_mv = monotonic()
                    if src_dir_counts.get(src_dir_str, 0) >= 2:
                        storage.prefetch_src_dir(src_dir_str)
                    if dst_dir_counts.get(dst_dir_str, 0) >= 2:
                        if not storage.prefetch_dst_dir(dst_dir_str):
                            dst_prefetch_err = str(getattr(storage, "_dst_prefetch_errors", {}).get(dst_dir_str) or "")
                    timing_acc["move_s"] += monotonic() - _t_mv

                # A.2 已存在目标目录列举重试后仍失败：暂缓该季移动并标 blocked（保留在待处理，下次执行自动再试）
                if use_season_batch and dst_prefetch_err:
                    step_status = "blocked"
                    step_block_kind = "transient_defer"
                    error_msg = f"115 目标目录列举失败（已重试），暂缓移动以避免同名碰撞漏检: {dst_dir_str} ({dst_prefetch_err})"
                    blocked_count += 1
                    failed_count += 1
                # 0a. 目标文件已存在预判（单文件 ADD 场景；季批 ADD 统一交 batch_move_to_dir 做 NFC+大小写目标碰撞预检并标 blocked）
                elif decision == "ADD" and not use_season_batch and _storage_exists_target(target_path):
                    step_status = "skipped_exists"
                    error_msg = f"115 目标文件已存在（视为已入库跳过）: {target_path}"
                    skipped_exists_count += 1
                    done_count += 1
                # 0b. 源文件存在性预检（打码路径自动按 file_id 定位；同源目录命中批量列举缓存时 0 次 115 请求）
                elif not _storage_exists(source_path, file_id=source_file_id, pickcode=source_pickcode):
                    step_status = "source_missing"
                    error_msg = f"115 源文件不存在（已自动剔除出待处理）: {source_path}"
                    skipped_missing_count += 1
                else:
                    # 1. 洗版时先将旧文件移入按步骤隔离的暂存区，绝不硬删
                    if decision == "UPGRADE" and old_cloud_path:
                        old_fid = str(existing.get("provider_id") or existing.get("object_id") or "").strip()
                        old_pc = str(existing.get("pickcode") or "").strip()
                        _storage_move(old_cloud_path, staging_path, file_id=old_fid, pickcode=old_pc)
                        staged_old = True
                        if is_real:
                            real_writes += 1

                    # 2. 方案 B：同目标季目录的多集 ADD 任务攒批后一次 POST /open/ufile/move（逗号分隔 file_ids）+ 逐集改名 + 季末 1 次 list 核验
                    if use_season_batch and "*" not in source_path:
                        pending_move_by_dir.setdefault(dst_dir_str, []).append({
                            "idx": idx,
                            "task": task,
                            "work_key": work_key,
                            "decision": decision,
                            "source_path": source_path,
                            "target_path": target_path,
                            "staging_path": "",
                            "old_cloud_path": "",
                            "old_ledger_json": old_ledger_json,
                            "old_strm_path": "",
                            "old_strm_content": "",
                            "intent_step_id": intent_step_id,
                            "staged_old": False,
                            "source_file_id": source_file_id,
                            "source_pickcode": source_pickcode,
                        })
                        if dst_dir_str in dst_dir_remaining:
                            dst_dir_remaining[dst_dir_str] = max(0, dst_dir_remaining[dst_dir_str] - 1)
                            if dst_dir_remaining[dst_dir_str] == 0:
                                _flush_pending_move_dir(dst_dir_str)
                        continue

                    # 单文件 / UPGRADE / 强迁 / 打码路径：走单文件 move_and_rename
                    try:
                        moved_meta = _storage_move(
                            source_path,
                            target_path,
                            file_id=source_file_id,
                            pickcode=source_pickcode,
                            skip_target_check=(decision == "ADD" and isinstance(storage, MPStorageAdapter)),
                            defer_verify=use_season_batch,
                        )
                    except FileNotFoundError as src_exc:
                        if staged_old and staging_path and _storage_exists(staging_path):
                            _storage_move(staging_path, old_cloud_path)
                        step_status = "source_missing"
                        error_msg = f"115 源文件不存在（已自动剔除出待处理）: {src_exc}"
                        skipped_missing_count += 1
                        moved_meta = None
                    if moved_meta is not None:
                        moved_new = True
                        if is_real:
                            real_writes += 1
                        # 持久化云端移动回执，后续 STRM/刮削失败可精准回滚或重试
                        _write_with_lock_retry(
                            store,
                            lambda db: db.execute(
                                "UPDATE core_execution_steps SET status='moved', updated_at=? WHERE id=?",
                                (int(time() * 1000), intent_step_id),
                            ),
                        )
                        rec_payload = {
                            "idx": idx,
                            "task": task,
                            "work_key": work_key,
                            "decision": decision,
                            "source_path": source_path,
                            "target_path": target_path,
                            "staging_path": staging_path,
                            "old_cloud_path": old_cloud_path,
                            "old_ledger_json": old_ledger_json,
                            "old_strm_path": old_strm_path,
                            "old_strm_content": old_strm_content,
                            "intent_step_id": intent_step_id,
                            "staged_old": staged_old,
                            "moved_meta": moved_meta,
                        }
                        if use_season_batch and isinstance(moved_meta.get("_deferred_verify"), dict):
                            pending_verify_by_dir.setdefault(dst_dir_str, []).append(rec_payload)
                            if dst_dir_str in dst_dir_remaining:
                                dst_dir_remaining[dst_dir_str] = max(0, dst_dir_remaining[dst_dir_str] - 1)
                                if dst_dir_remaining[dst_dir_str] == 0:
                                    _flush_pending_verify_dir(dst_dir_str)
                            continue
                        _finalize_post_move(rec_payload)
                        if dst_dir_str in dst_dir_remaining and decision == "ADD" and not force_execute:
                            dst_dir_remaining[dst_dir_str] = max(0, dst_dir_remaining[dst_dir_str] - 1)
                            if dst_dir_remaining[dst_dir_str] == 0:
                                _flush_pending_verify_dir(dst_dir_str)
                        continue
            except NameConflictBlockedError as exc:
                if staged_old and staging_path and _storage_exists(staging_path):
                    _storage_move(staging_path, old_cloud_path)
                step_status = "blocked"
                step_block_kind = "name_conflict"
                step_demote_kc = "not_better_than_library"
                error_msg = str(exc)
                blocked_count += 1
                failed_count += 1
            except FileExistsError as exc:
                # 竞态下目标文件已存在：若洗版已暂存旧文件则先归位，不回滚新文件、不计失败，标记为已入库跳过
                if staged_old and staging_path and _storage_exists(staging_path):
                    _storage_move(staging_path, old_cloud_path)
                step_status = "skipped_exists"
                error_msg = f"115 目标文件已存在（视为已入库跳过）: {exc}"
                skipped_exists_count += 1
                done_count += 1
            except Exception as exc:
                error_msg = str(exc)
                # 任一步骤失败立即逆序回滚本步骤，确保不留脏文件、刮削残留或脏账本
                if wrote_strm and strm_path:
                    cleanup_local_strm_artifacts(strm_path, config.local_strm_root)
                if (removed_old_strm or (wrote_strm and old_strm_path and strm_path and Path(old_strm_path).resolve() == Path(strm_path).resolve())) and old_strm_path and old_strm_content and config.local_strm_root:
                    write_local_strm(old_strm_path, config.local_strm_root, old_strm_content)
                if moved_new and _storage_exists(target_path):
                    _storage_move(target_path, source_path)
                if staged_old and staging_path and _storage_exists(staging_path):
                    _storage_move(staging_path, old_cloud_path)
                if not dry_run:
                    _write_with_lock_retry(
                        store,
                        lambda db: _restore_ledger_row(db, work_key, old_ledger_json),
                    )
                step_status = "rolled_back"
                failed_count += 1
                rolled_count += 1

            new_ledger_json = json.dumps(new_ledger_entry, ensure_ascii=False) if new_ledger_entry and step_status == "done" else ""

            def _update_step_and_run(db) -> None:
                now_ts = int(time() * 1000)
                db.execute(
                    """
                    UPDATE core_execution_steps
                    SET status=?, strm_path=?, scraped=?, error=?,
                        new_ledger_json=?, old_strm_path=?, old_strm_content=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        step_status, strm_path, int(scraped), error_msg,
                        new_ledger_json, old_strm_path, old_strm_content, now_ts,
                        intent_step_id,
                    ),
                )
                db.execute(
                    """
                    UPDATE core_execution_runs
                    SET done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=?
                    WHERE run_id=?
                    """,
                    (done_count, failed_count, rolled_count, real_writes, now_ts, run_id),
                )

            _write_with_lock_retry(store, _update_step_and_run)
            cur_step_res = {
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
            }
            if step_block_kind:
                cur_step_res["block_kind"] = step_block_kind
            if step_demote_kc:
                cur_step_res["demote_keep_code"] = step_demote_kc
            step_results.append(cur_step_res)
            if dst_dir_str in dst_dir_remaining and decision == "ADD" and not force_execute:
                dst_dir_remaining[dst_dir_str] = max(0, dst_dir_remaining[dst_dir_str] - 1)
                if dst_dir_remaining[dst_dir_str] == 0:
                    _flush_pending_move_dir(dst_dir_str)
                    _flush_pending_verify_dir(dst_dir_str)
            if on_progress is not None:
                on_progress({
                    "processed_files": idx,
                    "total_files": len(tasks),
                    "recognized": done_count,
                    "unrecognized": failed_count,
                    "current_path": target_path,
                    "message": f"正在执行批次 {run_id} ({idx}/{len(tasks)})：完成 {done_count} / 失败 {failed_count}",
                })
    finally:
        is_cancelled = bool(cancel_event is not None and cancel_event.is_set())
        for rem_dir in list(pending_move_by_dir.keys()):
            if is_cancelled:
                _mark_unmoved_cancelled(pending_move_by_dir.pop(rem_dir, []))
            else:
                _flush_pending_move_dir(rem_dir)
        # 已移动项无论是否取消都必须完成核验、STRM 与台账收尾
        for rem_dir in list(pending_verify_by_dir.keys()):
            _flush_pending_verify_dir(rem_dir)
        handled_ok = done_count + skipped_missing_count
        run_status = "completed" if (failed_count == 0 and handled_ok == len(tasks)) else ("partial" if handled_ok > 0 else "rolled_back")
        _write_with_lock_retry(
            store,
            lambda db: db.execute(
                """
                UPDATE core_execution_runs
                SET status=?, done_steps=?, failed_steps=?, rolled_back_steps=?, real_115_writes=?, updated_at=?
                WHERE run_id=?
                """,
                (run_status, done_count, failed_count, rolled_count, real_writes, int(time() * 1000), run_id),
            ),
        )
        batch_total_s = max(0.0, monotonic() - batch_t0)
        scrape_pending = int((scrape_queue.stats() or {}).get("pending") or 0) if scrape_queue is not None else 0
        timing_summary = {
            "total_s": round(batch_total_s, 3),
            "batch_init_s": round(timing_acc["batch_init_s"], 3),
            "pre_probe_s": round(timing_acc["pre_probe_s"], 3),
            "move_s": round(timing_acc["move_s"], 3),
            "rename_s": round(timing_acc["rename_s"], 3),
            "verify_s": round(timing_acc["verify_s"], 3),
            "db_write_s": round(timing_acc["db_write_s"], 3),
            "strm_io_s": round(timing_acc["strm_io_s"], 3),
            "scrape_pending": scrape_pending,
            "other_s": round(max(0.0, batch_total_s - timing_acc["batch_init_s"] - timing_acc["pre_probe_s"]), 3),
        }
        _log_mp(
            "info",
            "PT115 批次执行完成 run_id=%s mode=%s items=%d done=%d blocked=%d rolled_back=%d "
            "total=%.2fs init=%.2fs pre_probe=%.2fs move=%.2fs rename=%.2fs verify=%.2fs db=%.2fs strm=%.2fs scrape_pending=%d",
            run_id,
            "live" if is_real else "dry_run",
            len(tasks),
            done_count,
            blocked_count,
            rolled_count,
            timing_summary["total_s"],
            timing_summary["batch_init_s"],
            timing_summary["pre_probe_s"],
            timing_summary["move_s"],
            timing_summary["rename_s"],
            timing_summary["verify_s"],
            timing_summary["db_write_s"],
            timing_summary["strm_io_s"],
            scrape_pending,
        )
    return {
        "run_id": run_id,
        "mode": "live" if is_real else "dry_run",
        "status": run_status,
        "real_115_writes": real_writes,
        "timing": timing_summary,
        "counts": {
            "total": len(tasks),
            "done": done_count,
            "failed": failed_count,
            "rolled_back": rolled_count,
            "blocked": blocked_count,
            "skipped_exists": skipped_exists_count,
            "source_missing": skipped_missing_count,
        },
        "steps": step_results,
    }


def list_interrupted_execution_steps(store) -> list[dict]:
    """列出因崩溃或重启遗留的 pending_move 意图日志步骤，便于人工排查或补偿恢复。"""
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_steps'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            """
            SELECT s.id, s.run_id, s.step_order, s.work_key, s.decision, s.status,
                   s.source_path, s.target_path, s.staging_path, s.old_cloud_path, s.updated_at,
                   r.mode AS run_mode, r.status AS run_status
            FROM core_execution_steps s
            LEFT JOIN core_execution_runs r ON r.run_id = s.run_id
            WHERE s.status = 'pending_move'
            ORDER BY s.updated_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def rollback_execution_run(
    store,
    run_id: str,
    *,
    storage=None,
    config: CoreLoopConfig | None = None,
    now: int | None = None,
    cancel_event=None,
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

    if storage is None and run["mode"] == "live" and config is not None and config.u115_storage:
        storage = MPStorageAdapter(config.u115_storage)

    is_real = bool(getattr(storage, "is_real_storage", False))
    if run["mode"] == "live" and is_real and config is not None and not bool(getattr(config, "real_115_write_enabled", False)):
        raise PermissionError("当前未开启真实 115 执行开关（real_115_write_enabled=False），已阻断真实云端回滚")

    def _target_identity_state(cloud_path: str, expected_oid: str) -> tuple[bool, bool, str]:
        """返回 (exists, identity_ok, actual_oid)。目标不存在返回 (False, False, '')；对象 ID 冲突返回 (True, False, actual)。"""
        if storage is None:
            return True, True, ""
        meta = None
        if hasattr(storage, "get_item") and callable(storage.get_item):
            try:
                meta = storage.get_item(cloud_path)
            except Exception:
                meta = None
        elif isinstance(getattr(storage, "files", None), dict):
            meta = storage.files.get(cloud_path)
        if meta is not None:
            if isinstance(meta, dict):
                actual_oid = str(meta.get("object_id") or meta.get("file_id") or meta.get("fileid") or "").strip()
            else:
                actual_oid = str(getattr(meta, "object_id", "") or getattr(meta, "file_id", "") or getattr(meta, "fileid", "") or "").strip()
            if expected_oid and actual_oid and actual_oid != expected_oid:
                return True, False, actual_oid
            return True, True, actual_oid
        exists = bool(storage.exists(cloud_path))
        return exists, exists, ""

    local_strm_root = config.local_strm_root if config is not None else ""
    real_writes = 0
    reverted: list[str] = []
    unlocked_object_ids: list[str] = []
    skipped_conflicts: list[dict] = []
    cleaned_local: list[str] = []
    cancelled = False
    for step in steps:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        expected_oid = str(step.get("object_id") or "").strip()
        target_path = str(step.get("target_path") or "").strip()
        if storage is not None and target_path:
            t_exists, t_id_ok, actual_oid = _target_identity_state(target_path, expected_oid)
            if not t_exists:
                # T13：云端目标缺失时保留本地 STRM，不把步骤标为 rolled_back
                skipped_conflicts.append({
                    "step_id": step["id"],
                    "work_key": step["work_key"],
                    "reason": f"云端目标不存在({target_path})，已保留本地 STRM 跳过回滚",
                })
                continue
            if not t_id_ok:
                # T14：目标路径已被不同对象占用时禁止移动与删除本地 STRM
                skipped_conflicts.append({
                    "step_id": step["id"],
                    "work_key": step["work_key"],
                    "reason": f"目标路径已被不同对象占用(预期 {expected_oid}，实际 {actual_oid})，已禁止移动并保留本地 STRM",
                })
                continue
            storage.move_and_rename(target_path, step["source_path"])
            if is_real:
                real_writes += 1
            if step["staging_path"] and step["old_cloud_path"] and storage.exists(step["staging_path"]):
                storage.move_and_rename(step["staging_path"], step["old_cloud_path"])
                if is_real:
                    real_writes += 1
        if run["mode"] == "live" and step["strm_path"]:
            cleaned_local.extend(cleanup_local_strm_artifacts(step["strm_path"], local_strm_root))
        if (
            run["mode"] == "live"
            and step.get("old_strm_path")
            and step.get("old_strm_content")
            and local_strm_root
        ):
            write_local_strm(step["old_strm_path"], local_strm_root, step["old_strm_content"])
        with store.write() as db:
            if run["mode"] == "live":
                _restore_ledger_row(db, step["work_key"], step["old_ledger_json"])
            db.execute(
                "UPDATE core_execution_steps SET status='rolled_back', updated_at=? WHERE id=?",
                (stamp, step["id"]),
            )
        reverted.append(step["work_key"])
        if expected_oid:
            unlocked_object_ids.append(expected_oid)

    remaining_done = len(steps) - len(reverted)
    if not steps:
        final_run_status = str(run["status"] or "rolled_back")
    elif cancelled:
        final_run_status = "cancelled" if len(reverted) == 0 else "partial_rolled_back"
    elif skipped_conflicts and remaining_done > 0:
        final_run_status = "failed" if len(reverted) == 0 else "partial_rolled_back"
    else:
        final_run_status = "rolled_back"

    if steps and (reverted or cancelled or skipped_conflicts):
        with store.write() as db:
            db.execute(
                """
                UPDATE core_execution_runs
                SET status=?, done_steps=?, rolled_back_steps=rolled_back_steps+?, updated_at=?
                WHERE run_id=?
                """,
                (final_run_status, remaining_done, len(reverted), stamp, run_id),
            )

    # 仅解除真正完成回滚的步骤锁定，避免取消或冲突跳过的步骤被误解锁
    if reverted:
        latest_screen = get_latest_done_job(store, kind="package_screen")
        if latest_screen and isinstance(latest_screen.get("result"), dict):
            synced = enrich_screening_with_executions(store, latest_screen["result"])
            if synced is not None:
                update_job_result(store, latest_screen["job_id"], synced)

    return {
        "run_id": run_id,
        "status": final_run_status,
        "reverted_work_keys": reverted,
        "unlocked_object_ids": unlocked_object_ids,
        "skipped_conflicts": skipped_conflicts,
        "cancelled": cancelled,
        "cleaned_local_paths": cleaned_local,
        "real_115_writes": real_writes,
    }


def list_live_executed_map(store) -> tuple[dict[str, dict], dict[str, dict]]:
    """查询全部已完成且未回滚的真实执行步骤，用于大包筛选状态回写与防重复执行。"""
    by_object: dict[str, dict] = {}
    by_source: dict[str, dict] = {}
    with store.read() as db:
        has_runs = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_runs'"
        ).fetchone()
        has_steps = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_steps'"
        ).fetchone()
        if not has_runs or not has_steps:
            return by_object, by_source
        rows = db.execute(
            """
            SELECT s.object_id, s.source_path, s.target_path, s.strm_path,
                   s.work_key, s.decision, s.updated_at, r.run_id
            FROM core_execution_steps s
            JOIN core_execution_runs r ON r.run_id = s.run_id
            WHERE r.mode = 'live' AND s.status IN ('done', 'skipped_exists')
            ORDER BY s.updated_at DESC, s.id DESC
            """
        ).fetchall()
    for row in rows:
        info = {
            "run_id": row["run_id"],
            "target_path": row["target_path"] or "",
            "strm_path": row["strm_path"] or "",
            "work_key": row["work_key"] or "",
            "executed_at": row["updated_at"],
        }
        oid = str(row["object_id"] or "")
        src = str(row["source_path"] or "")
        if oid and oid not in by_object:
            by_object[oid] = info
        if src and src not in by_source:
            by_source[src] = info
    return by_object, by_source


def list_live_source_missing_map(store) -> tuple[dict[str, str], dict[str, str]]:
    """查询真实执行中确认 115 源文件不存在的记录，用于自动剔除待处理列表防止反复失败。"""
    by_object: dict[str, str] = {}
    by_source: dict[str, str] = {}
    with store.read() as db:
        has_runs = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_runs'"
        ).fetchone()
        has_steps = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_steps'"
        ).fetchone()
        if not has_runs or not has_steps:
            return by_object, by_source
        rows = db.execute(
            """
            SELECT s.object_id, s.source_path, s.error
            FROM core_execution_steps s
            JOIN core_execution_runs r ON r.run_id = s.run_id
            WHERE r.mode = 'live' AND s.status = 'source_missing'
            ORDER BY s.updated_at DESC, s.id DESC
            """
        ).fetchall()
    for row in rows:
        err = str(row["error"] or "115 源文件不存在（已自动剔除出待处理）")
        oid = str(row["object_id"] or "")
        src = str(row["source_path"] or "")
        if oid and oid not in by_object:
            by_object[oid] = err
        if src and src not in by_source:
            by_source[src] = err
    return by_object, by_source


def list_live_deterministic_blocked_map(store) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    """查询真实执行中确定性拦截 blocked 步骤（重名冲突 + 执行前探测门确定性拦截），
    按 object_id / source_path 返回 (keep_code, error)。
    暂缓类 blocked（如 prefetch_dst 失败、探测请求异常）不在此列，保留在待处理供重试。
    """
    by_object: dict[str, tuple[str, str]] = {}
    by_source: dict[str, tuple[str, str]] = {}
    with store.read() as db:
        has_runs = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_runs'").fetchone()
        has_steps = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_steps'").fetchone()
        if not has_runs or not has_steps:
            return by_object, by_source
        rows = db.execute(
            """
            SELECT s.object_id, s.source_path, s.status, s.error
            FROM core_execution_steps s
            JOIN core_execution_runs r ON r.run_id = s.run_id
            WHERE r.mode = 'live' AND s.status = 'blocked'
            ORDER BY s.updated_at ASC, s.id ASC
            """
        ).fetchall()
    for r in rows:
        kc = classify_deterministic_blocked_keep_code(dict(r))
        if not kc:
            continue
        oid = str(r["object_id"] or "").strip()
        src = str(r["source_path"] or "").strip()
        err = str(r["error"] or "执行门禁确定性拦截（已留在大包）")
        if oid:
            by_object[oid] = (kc, err)
        if src:
            by_source[src] = (kc, err)
    return by_object, by_source


# 保持旧函数名向后兼容
list_live_conflict_blocked_map = list_live_deterministic_blocked_map


def reconcile_blocked_steps_in_latest_screening(store, *, job_id: str = "") -> dict:
    """存量对账（纯本地零 115 请求、幂等）：将持久化 core_execution_steps 中的确定性拦截记录
    （探测门拦截 + 重名冲突拦截）同步降级到最近已完成的大包筛选结果，清出假待处理，绝不误伤暂缓类或已执行项。
    """
    latest = (
        get_job(store, job_id, include_items=False)
        if job_id
        else get_latest_done_job(store, kind="package_screen", include_items=False)
    )
    if not latest or not isinstance(latest.get("result"), dict):
        return {"reconciled": False, "demoted_count": 0, "real_115_writes": 0}
    jid = str(latest["job_id"])
    exec_by_obj, exec_by_src = list_live_executed_map(store)
    blk_by_obj, blk_by_src = list_live_deterministic_blocked_map(store)
    if not blk_by_obj and not blk_by_src:
        return {"reconciled": False, "demoted_count": 0, "real_115_writes": 0}

    # 构造仅包含未曾成功执行过的确定性拦截步骤清单（同时校验 object_id 与 source_path）
    oid_to_src: dict[str, str] = {}
    with store.read() as db:
        has_steps = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_execution_steps'").fetchone()
        if has_steps:
            for r in db.execute(
                """
                SELECT s.object_id, s.source_path
                FROM core_execution_steps s
                JOIN core_execution_runs r ON r.run_id = s.run_id
                WHERE r.mode = 'live' AND s.status = 'blocked'
                """
            ).fetchall():
                ro = str(r["object_id"] or "").strip()
                rs = str(r["source_path"] or "").strip()
                if ro and rs:
                    oid_to_src[ro] = rs

    steps_to_sync: list[dict] = []
    for oid, (kc, err) in blk_by_obj.items():
        src = oid_to_src.get(oid, "")
        if oid in exec_by_obj or (src and src in exec_by_src):
            continue
        steps_to_sync.append({
            "object_id": oid,
            "status": "blocked",
            "block_kind": "probe_gate" if "执行前探测门拦截" in err else "name_conflict",
            "demote_keep_code": kc,
            "error": err,
        })

    if not steps_to_sync:
        return {"reconciled": False, "demoted_count": 0, "real_115_writes": 0}

    res_meta = latest["result"]
    if res_meta.get("items_materialized"):
        with store.read() as db:
            has_tbl = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_screen_items'"
            ).fetchone()
            before_pending = 0
            if has_tbl:
                before_pending = int(
                    db.execute(
                        "SELECT COUNT(*) FROM core_screen_items WHERE job_id=? AND executed=0 AND decision IN ('ADD','UPGRADE')",
                        (jid,),
                    ).fetchone()[0]
                )
        synced = mark_screen_items_executed_incremental(store, steps_to_sync, job_id=jid)
        if synced:
            with store.read() as db:
                after_pending = int(
                    db.execute(
                        "SELECT COUNT(*) FROM core_screen_items WHERE job_id=? AND executed=0 AND decision IN ('ADD','UPGRADE')",
                        (jid,),
                    ).fetchone()[0]
                )
            demoted = max(0, before_pending - after_pending)
            if demoted > 0:
                _log_mp(
                    "info",
                    "PT115 存量确定性拦截对账完成: job_id=%s 清出待处理 %d 项（剩余待处理 %d 项）",
                    jid,
                    demoted,
                    after_pending,
                )
            return {"reconciled": demoted > 0, "demoted_count": demoted, "real_115_writes": 0}

    # 非物化旧筛选结果回退：走 enrich_screening_with_executions 全量对账
    full_job = get_job(store, jid, include_items=True)
    if not full_job or not isinstance(full_job.get("result"), dict):
        return {"reconciled": False, "demoted_count": 0, "real_115_writes": 0}
    orig_items = full_job["result"].get("items") or []
    before_pending = sum(
        1 for it in orig_items
        if not it.get("executed") and str(it.get("decision") or "") in ("ADD", "UPGRADE")
    )
    enriched = enrich_screening_with_executions(store, full_job["result"])
    if enriched is None:
        return {"reconciled": False, "demoted_count": 0, "real_115_writes": 0}
    after_pending = sum(
        1 for it in (enriched.get("items") or [])
        if not it.get("executed") and str(it.get("decision") or "") in ("ADD", "UPGRADE")
    )
    demoted = max(0, before_pending - after_pending)
    if demoted > 0:
        update_job_result(store, jid, enriched)
        _log_mp(
            "info",
            "PT115 存量确定性拦截对账完成（非物化回退）: job_id=%s 清出待处理 %d 项",
            jid,
            demoted,
        )
    return {"reconciled": demoted > 0, "demoted_count": demoted, "real_115_writes": 0}


def enrich_screening_with_executions(store, result: dict | None) -> dict | None:
    """将已完成且未回滚的真实执行记录、已确认源缺失记录、确定性拦截记录（重名冲突+探测门）与当前资源库账本动态同步到大包筛选结果上。"""
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        return result
    by_object, by_source = list_live_executed_map(store)
    miss_by_object, miss_by_source = list_live_source_missing_map(store)
    conflict_by_object, conflict_by_source = list_live_deterministic_blocked_map(store)
    ledger_by_work, _ = _load_ledger_maps(store)
    executed_count = 0
    add_pending = 0
    upgrade_pending = 0
    keep_count = 0
    keep_sub = {
        "missing_unmatched": 0,
        "duplicate_in_package": 0,
        "unrecognized_or_excluded": 0,
        "not_better_than_library": 0,
    }
    new_items: list[dict] = []
    for raw in result["items"]:
        item = dict(raw)
        wk = str(item.get("work_key") or "").strip()
        current_lib = ledger_by_work.get(wk) if wk else None
        if current_lib is not None:
            item["existing"] = current_lib
        elif item.get("decision") == "ADD":
            item["existing"] = None
        if item.get("decision") == "KEEP_IN_PACKAGE":
            code = normalize_keep_reason_code(item)
            if current_lib is not None and code == "missing_unmatched":
                code = "not_better_than_library"
                item["reason"] = (
                    f"库内已有该作品（现库：{current_lib.get('priority_label') or '未命中'}），"
                    "本文件未命中优先级规则组，留在原大包（可手动勾选强行洗版）"
                )
            item["keep_reason_code"] = code
            if "manual_eligible" not in item or item.get("manual_eligible") is None:
                item["manual_eligible"] = bool(
                    item.get("work_key") and code != "unrecognized_or_excluded"
                )
            elif code in ("missing_unmatched", "not_better_than_library") and item.get("work_key"):
                item["manual_eligible"] = True
        oid = str(item.get("object_id") or "")
        src = str(item.get("source_path") or "")
        exec_info = by_object.get(oid) or by_source.get(src)
        if exec_info is not None:
            item["executed"] = True
            item["executed_run_id"] = exec_info["run_id"]
            item["executed_target_path"] = exec_info["target_path"]
            item["executed_strm_path"] = exec_info["strm_path"]
            item["executed_at"] = exec_info["executed_at"]
            executed_count += 1
        else:
            item["executed"] = False
            item.pop("executed_run_id", None)
            item.pop("executed_target_path", None)
            item.pop("executed_strm_path", None)
            item.pop("executed_at", None)
            miss_reason = miss_by_object.get(oid) or miss_by_source.get(src)
            conflict_info = conflict_by_object.get(oid) or conflict_by_source.get(src)
            if miss_reason and item.get("decision") in ("ADD", "UPGRADE"):
                item["decision"] = "KEEP_IN_PACKAGE"
                item["decision_label"] = "留在原大包"
                item["keep_reason_code"] = "unrecognized_or_excluded"
                item["manual_eligible"] = False
                item["target"] = None
                item["staging_path"] = ""
                item["reason"] = miss_reason
            elif conflict_info and item.get("decision") in ("ADD", "UPGRADE"):
                c_kc, c_reason = conflict_info
                item["decision"] = "KEEP_IN_PACKAGE"
                item["decision_label"] = "留在原大包"
                item["keep_reason_code"] = c_kc
                item["manual_eligible"] = False
                item["target"] = None
                item["staging_path"] = ""
                item["reason"] = c_reason
                if c_kc == "missing_unmatched":
                    item["probed"] = True
                    item["probe_verified"] = True
            dec = item.get("decision")
            if dec == "ADD":
                add_pending += 1
            elif dec == "UPGRADE":
                upgrade_pending += 1
            else:
                keep_count += 1
                code = item.get("keep_reason_code") or "not_better_than_library"
                if code in keep_sub:
                    keep_sub[code] += 1
        new_items.append(item)
    summary = dict(result.get("summary") or {})
    summary.update(compute_screening_summary(new_items))
    return {**result, "summary": summary, "items": new_items}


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
            steps = [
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
            run["steps"] = steps
            if steps:
                actual_done = sum(1 for s in steps if s["status"] == "done")
                actual_rolled = sum(1 for s in steps if s["status"] == "rolled_back")
                actual_failed = sum(1 for s in steps if s["status"] == "failed" or (s["status"] == "rolled_back" and s["error"]))
                run["done_steps"] = actual_done
                run["rolled_back_steps"] = max(int(run.get("rolled_back_steps") or 0), actual_rolled)
                run["failed_steps"] = max(int(run.get("failed_steps") or 0), actual_failed)
                if run["status"] == "running" and len(steps) >= int(run.get("total_steps") or len(steps)):
                    if actual_failed == 0 and actual_done == len(steps):
                        run["status"] = "completed"
                    elif actual_done > 0:
                        run["status"] = "partial"
                    else:
                        run["status"] = "rolled_back"
    return runs
