"""V0.6 核心闭环通用配置模型（零硬编码，支持动态读取 MP 优先级规则组）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path, PurePosixPath
import re
from time import time

from .cloud_verify import parse_origin
from .config import absolute_path

VALID_STRM_FORMATS = ("pickcode", "pickname")
DEFAULT_STAGING_ROOT = "/PT115洗版暂存"

_LOCAL_ROOT_EXCLUDES = frozenset({
    "proc", "sys", "dev", "run", "boot", "bin", "sbin",
    "lib", "lib32", "lib64", "libx32", "etc", "usr", "var",
    "tmp", "root", "lost+found", "snap", "srv", "opt",
})

_P115_HELPER_IDS = ("P115StrmHelper", "p115strmhelper", "P115STRMHELPER", "p115_strm_helper")

_SETTINGS_DDL = """
CREATE TABLE IF NOT EXISTS core_loop_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    payload TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)
"""


def _norm_str(raw: object, field_name: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{field_name}必须是文本字符串")
    return raw.strip()


def _norm_bool(raw: object, field_name: str) -> bool:
    if raw is None:
        return False
    if type(raw) is bool:
        return raw
    if type(raw) is int and raw in (0, 1):
        return bool(raw)
    raise ValueError(f"{field_name}必须是布尔值")


def _norm_paths(raw: object, field_name: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if raw is None:
        raw = []
    if isinstance(raw, str):
        items = [line.strip() for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if item is None:
                continue
            if not isinstance(item, str):
                raise ValueError(f"{field_name}中的每一项都必须是路径文本")
            text = item.strip()
            if text:
                items.append(text)
    else:
        raise ValueError(f"{field_name}必须是路径列表或按行分隔的路径文本")
    if not items and not allow_empty:
        raise ValueError(f"{field_name}不能为空")
    normalized_list: list[str] = []
    for item in items:
        try:
            normalized_list.append(str(absolute_path(item)))
        except ValueError as exc:
            raise ValueError(f"{field_name}包含无效路径 {item!r}：{exc}") from exc
    normalized = tuple(dict.fromkeys(normalized_list))
    if len(normalized) > 32:
        raise ValueError(f"{field_name}最多配置 32 个目录")
    return normalized


def _paths_overlap(left: str, right: str) -> bool:
    lp, rp = PurePosixPath(left), PurePosixPath(right)
    return lp.is_relative_to(rp) or rp.is_relative_to(lp)


@dataclass(frozen=True)
class CoreLoopConfig:
    u115_storage: str = ""
    u115_library_roots: tuple[str, ...] = ()
    u115_package_roots: tuple[str, ...] = ()
    local_strm_root: str = ""
    u115_staging_root: str = DEFAULT_STAGING_ROOT
    priority_rule_group: str = ""
    strm_helper_origin: str = ""
    strm_url_format: str = "pickcode"
    real_115_write_enabled: bool = False
    auto_probe_after_screen: bool = False

    @classmethod
    def load(cls, raw: dict | None) -> "CoreLoopConfig":
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("核心闭环配置必须是对象")
        data = raw or {}
        storage = _norm_str(data.get("u115_storage"), "115 存储实例 ID")
        if len(storage) > 128:
            raise ValueError("115 存储实例 ID 过长（最多 128 字符）")
        lib_roots = _norm_paths(data.get("u115_library_roots"), "115 资源库根目录", allow_empty=True)
        pkg_roots = _norm_paths(data.get("u115_package_roots"), "待扫描 115 资源大包目录", allow_empty=True)
        local_strm = _norm_str(data.get("local_strm_root"), "本地 STRM 输出根目录")
        if local_strm:
            try:
                local_strm = str(absolute_path(local_strm))
            except ValueError as exc:
                raise ValueError(f"本地 STRM 输出根目录无效：{exc}") from exc
        staging = _norm_str(data.get("u115_staging_root"), "洗版旧文件暂存目录") or DEFAULT_STAGING_ROOT
        try:
            staging = str(absolute_path(staging))
        except ValueError as exc:
            raise ValueError(f"洗版旧文件暂存目录无效：{exc}") from exc

        # 严禁资源库、大包目录与洗版暂存区互相重叠，防止误操作或死循环扫描。
        for lib in lib_roots:
            for pkg in pkg_roots:
                if _paths_overlap(lib, pkg):
                    raise ValueError("115 资源库根目录与待扫描大包目录不能重叠")
            if staging and _paths_overlap(lib, staging):
                raise ValueError("115 资源库根目录与洗版暂存目录不能重叠")
        for pkg in pkg_roots:
            if staging and _paths_overlap(pkg, staging):
                raise ValueError("待扫描大包目录与洗版暂存目录不能重叠")

        rule_group = _norm_str(data.get("priority_rule_group"), "MoviePilot 优先级规则组")
        if len(rule_group) > 128:
            raise ValueError("MoviePilot 优先级规则组名称过长（最多 128 字符）")
        origin_raw = _norm_str(data.get("strm_helper_origin"), "MoviePilot 访问地址")
        try:
            origin = parse_origin(origin_raw)
        except ValueError as exc:
            raise ValueError(f"MoviePilot 访问地址无效：{exc}") from exc
        fmt = _norm_str(data.get("strm_url_format"), "STRM 链接格式") or "pickcode"
        if fmt not in VALID_STRM_FORMATS:
            raise ValueError("STRM 链接格式必须为 pickcode 或 pickname")
        real_write = _norm_bool(data.get("real_115_write_enabled", False), "启用真实 115 执行开关")
        auto_probe = _norm_bool(data.get("auto_probe_after_screen", False), "扫描后自动安全探测开关")
        return cls(
            u115_storage=storage,
            u115_library_roots=lib_roots,
            u115_package_roots=pkg_roots,
            local_strm_root=local_strm,
            u115_staging_root=staging,
            priority_rule_group=rule_group,
            strm_helper_origin=origin,
            strm_url_format=fmt,
            real_115_write_enabled=real_write,
            auto_probe_after_screen=auto_probe,
        )

    def to_dict(self) -> dict:
        data = asdict(self)
        data["u115_library_roots"] = list(self.u115_library_roots)
        data["u115_package_roots"] = list(self.u115_package_roots)
        return data


def load_core_config(store) -> CoreLoopConfig:
    with store.read() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_loop_settings'"
        ).fetchone()
        if not exists:
            return CoreLoopConfig()
        row = db.execute("SELECT payload FROM core_loop_settings WHERE id=1").fetchone()
    if row is None:
        return CoreLoopConfig()
    return CoreLoopConfig.load(json.loads(row[0]))


def save_core_config(store, raw: dict, *, now: int | None = None) -> CoreLoopConfig:
    config = CoreLoopConfig.load(raw)
    stamp = int(time() * 1000) if now is None else int(now)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, sort_keys=True)
    with store.write() as db:
        db.execute(_SETTINGS_DDL)
        db.execute(
            """
            INSERT INTO core_loop_settings(id, payload, updated_at) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at
            """,
            (payload, stamp),
        )
    return config


def _normalize_local_browse_path(raw: object) -> str:
    if raw is None:
        return "/"
    if not isinstance(raw, str):
        raise ValueError("本地目录路径必须是文本")
    text = raw.strip()
    if not text or text in ("/", "//"):
        return "/"
    return str(absolute_path(text))


def detect_mp_local_media_dirs() -> list[str]:
    """读取 MoviePilot 已配置的本地媒体目录（用于本地目录浏览器在根目录置顶）。"""
    candidates: list[str] = []
    try:
        from app.application.directory import DirectoryHelper

        for conf in DirectoryHelper().get_dirs() or []:
            storage = str(getattr(conf, "storage", "") or "local").strip().lower()
            lib_storage = str(getattr(conf, "library_storage", "") or "").strip().lower()
            dl_path = str(getattr(conf, "download_path", "") or "").strip()
            lib_path = str(getattr(conf, "library_path", "") or "").strip()
            if dl_path and storage in ("", "local"):
                candidates.append(dl_path)
            if lib_path and lib_storage in ("", "local"):
                candidates.append(lib_path)
    except Exception:
        pass
    normalized: list[str] = []
    for raw in candidates:
        try:
            clean = str(absolute_path(raw))
        except ValueError:
            continue
        if clean not in normalized:
            normalized.append(clean)
    return normalized


def browse_local_directories(
    path: str = "/",
    *,
    limit: int = 200,
    pinned_dirs: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """安全只读浏览 NAS 本地目录树（允许从 / 起步，过滤系统虚拟目录并置顶 MP 本地媒体目录）。"""
    normalized = _normalize_local_browse_path(path)
    target = Path(normalized)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"本地目录不存在: {normalized}")
    parent = str(target.parent) if normalized != "/" else "/"
    items: list[dict[str, object]] = []
    seen_paths: set[str] = set()

    if normalized == "/":
        pinned_source = list(pinned_dirs) if pinned_dirs is not None else detect_mp_local_media_dirs()
        for raw_pin in pinned_source:
            if len(items) >= limit:
                break
            try:
                pin_norm = str(absolute_path(str(raw_pin)))
            except ValueError:
                continue
            pin_path = Path(pin_norm)
            try:
                if pin_norm not in seen_paths and pin_path.exists() and pin_path.is_dir():
                    seen_paths.add(pin_norm)
                    items.append({
                        "name": f"{pin_path.name or pin_norm}（MP媒体目录）",
                        "path": pin_norm,
                        "pinned": True,
                    })
            except OSError:
                continue

    try:
        entries = sorted(target.iterdir(), key=lambda entry: entry.name.lower())
    except PermissionError as exc:
        raise PermissionError(f"无权访问本地目录: {normalized}") from exc

    for entry in entries:
        if len(items) >= limit:
            break
        if normalized == "/" and (entry.name in _LOCAL_ROOT_EXCLUDES or entry.name.startswith(".")):
            continue
        try:
            if entry.is_dir():
                entry_path = str(entry)
                if entry_path in seen_paths:
                    continue
                seen_paths.add(entry_path)
                items.append({"name": entry.name, "path": entry_path})
        except OSError:
            continue
    return {
        "directory": {"path": normalized, "parent": parent},
        "items": items,
    }


def detect_mp_origin() -> str:
    """探测当前 MoviePilot 实例地址作为默认访问地址。"""
    try:
        from app.core.config import settings

        domain = str(getattr(settings, "MP_DOMAIN", "") or "").strip()
        if domain:
            return parse_origin(domain)
        port = int(getattr(settings, "NGINX_PORT", 0) or getattr(settings, "PORT", 3000) or 3000)
        return f"http://127.0.0.1:{port}"
    except Exception:
        return ""


def _is_p115_helper_plugin_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    compact = re.sub(r"[^a-z0-9]", "", value.strip().lower())
    return compact == "p115strmhelper" or compact.startswith("p115strmhelper")


def _parse_p115_path_lines(raw: object) -> tuple[list[str], list[str]]:
    """解析 P115StrmHelper 路径映射（支持 本地目录#网盘目录[#0] 文本或列表结构）。"""
    local_paths: list[str] = []
    cloud_paths: list[str] = []
    lines: list[object] = []
    if isinstance(raw, str):
        lines = raw.splitlines()
    elif isinstance(raw, (list, tuple)):
        lines = list(raw)
    else:
        return local_paths, cloud_paths

    for entry in lines:
        if isinstance(entry, dict):
            loc = entry.get("local_path") or entry.get("local") or entry.get("strm_path")
            cld = entry.get("pan_path") or entry.get("cloud_path") or entry.get("remote_path") or entry.get("u115_path")
            if isinstance(loc, str) and isinstance(cld, str) and loc.strip() and cld.strip():
                try:
                    local_paths.append(str(absolute_path(loc.strip())))
                    cloud_paths.append(str(absolute_path(cld.strip())))
                except ValueError:
                    continue
            continue
        if not isinstance(entry, str):
            continue
        text = entry.strip()
        if not text or "#" not in text:
            continue
        parts = [part.strip() for part in text.split("#")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            continue
        try:
            local_p = str(absolute_path(parts[0]))
            cloud_p = str(absolute_path(parts[1]))
        except ValueError:
            continue
        local_paths.append(local_p)
        cloud_paths.append(cloud_p)
    return local_paths, cloud_paths


def extract_p115_helper_config(raw: dict | None) -> dict:
    """仅从 P115StrmHelper 配置中提取非敏感路径与格式字段，严禁读取任何 Cookie/Token。"""
    if not isinstance(raw, dict) or not raw:
        return {"found": False, "imported": {}, "message": "未检测到已配置的 P115StrmHelper 插件"}

    local_candidates: list[str] = []
    cloud_candidates: list[str] = []
    for key in (
        "full_sync_strm_paths",
        "increment_sync_strm_paths",
        "monitor_life_paths",
        "transfer_monitor_paths",
    ):
        locals_, clouds_ = _parse_p115_path_lines(raw.get(key))
        local_candidates.extend(locals_)
        cloud_candidates.extend(clouds_)

    u115_library_roots = list(dict.fromkeys(cloud_candidates))[:32]
    local_strm_root = ""
    unique_locals = list(dict.fromkeys(local_candidates))
    if len(unique_locals) == 1:
        local_strm_root = unique_locals[0]
    elif len(unique_locals) > 1:
        # 多个子目录映射到同一根时，取公共父目录（避免退化为根目录 "/"）。
        parts_list = [PurePosixPath(p).parts for p in unique_locals]
        common: list[str] = []
        for idx in range(min(len(p) for p in parts_list)):
            seg = parts_list[0][idx]
            if all(p[idx] == seg for p in parts_list):
                common.append(seg)
            else:
                break
        if len(common) >= 2:
            local_strm_root = str(PurePosixPath(*common))
        else:
            local_strm_root = unique_locals[0]

    origin = ""
    raw_addr = str(raw.get("moviepilot_address") or "").strip()
    if raw_addr:
        try:
            origin = parse_origin(raw_addr)
        except ValueError:
            origin = ""

    raw_fmt = str(raw.get("strm_url_format") or "").strip()
    strm_url_format = "pickname" if raw_fmt == "pickname" else "pickcode"

    imported = {
        "u115_library_roots": u115_library_roots,
        "local_strm_root": local_strm_root,
        "strm_helper_origin": origin,
        "strm_url_format": strm_url_format,
    }
    return {
        "found": True,
        "imported": imported,
        "message": f"已从 P115StrmHelper 导入 {len(u115_library_roots)} 个 115 资源库目录及 STRM 配置（未读取任何 Cookie/Token）",
    }


def _find_p115_helper_raw_config() -> dict | None:
    """按 MP V3 实例表 -> MP V3 插件管理器 -> MP V2/兼容系统配置表顺序查找 P115StrmHelper 配置。"""
    # 1. MP V3 插件实例表（PluginInstanceOper，不经 SystemConfigOper 字符串键）
    try:
        from app.db.oper.plugininstance import PluginInstanceOper

        oper = PluginInstanceOper()
        rows = oper.list_all() or []
        matched: list[tuple[int, dict]] = []
        for row in rows:
            inst_id = getattr(row, "instance_id", None)
            src_id = getattr(row, "source_plugin_id", None)
            if not (_is_p115_helper_plugin_id(inst_id) or _is_p115_helper_plugin_id(src_id)):
                continue
            cfg = getattr(row, "config_data", None)
            if not isinstance(cfg, dict) or not cfg:
                if isinstance(inst_id, str) and hasattr(oper, "get_config_data"):
                    cfg = oper.get_config_data(inst_id)
            if isinstance(cfg, dict) and cfg:
                priority = 0 if getattr(row, "is_enabled", False) else 1
                matched.append((priority, cfg))
        if matched:
            matched.sort(key=lambda pair: pair[0])
            return matched[0][1]
        for pid in _P115_HELPER_IDS:
            cfg = oper.get_config_data(pid)
            if isinstance(cfg, dict) and cfg:
                return cfg
    except Exception:
        pass

    # 2. MP V3 运行时 PluginManager
    try:
        from app.application.plugin.runtime import get_plugin_manager

        mgr = get_plugin_manager()
        if hasattr(mgr, "get_plugin_instances"):
            instances = mgr.get_plugin_instances() or {}
            for inst_id, inst in instances.items():
                src_id = getattr(inst, "source_plugin_id", None)
                if _is_p115_helper_plugin_id(inst_id) or _is_p115_helper_plugin_id(src_id):
                    cfg = mgr.get_plugin_config(inst_id)
                    if isinstance(cfg, dict) and cfg:
                        return cfg
        for pid in _P115_HELPER_IDS:
            cfg = mgr.get_plugin_config(pid)
            if isinstance(cfg, dict) and cfg:
                return cfg
    except Exception:
        pass

    # 3. MP V2 / 历史 SystemConfigOper（兼容 plugin.P115StrmHelper / plugin.p115strmhelper 等）
    try:
        from app.db.systemconfig_oper import SystemConfigOper

        oper = SystemConfigOper()
        for pid in _P115_HELPER_IDS:
            for key in (f"plugin.{pid}", pid):
                raw = oper.get(key)
                if isinstance(raw, dict) and raw:
                    return raw
        all_items = oper.all() if hasattr(oper, "all") else None
        if isinstance(all_items, dict):
            for key, raw in all_items.items():
                suffix = key[7:] if isinstance(key, str) and key.lower().startswith("plugin.") else key
                if _is_p115_helper_plugin_id(suffix) and isinstance(raw, dict) and raw:
                    return raw
    except Exception:
        pass

    return None


def read_p115_helper_config() -> dict:
    """从当前 MoviePilot 实例读取 P115StrmHelper 非敏感配置（兼容 V2/V3 及大小写）。"""
    return extract_p115_helper_config(_find_p115_helper_raw_config())
