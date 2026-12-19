"""V0.6 核心闭环通用配置模型（零硬编码，支持动态读取 MP 优先级规则组）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path, PurePosixPath
from time import time

from .cloud_verify import parse_origin
from .config import absolute_path

VALID_STRM_FORMATS = ("pickcode", "pickname")
DEFAULT_STAGING_ROOT = "/PT115洗版暂存"

_SETTINGS_DDL = """
CREATE TABLE IF NOT EXISTS core_loop_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    payload TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)
"""


def _norm_paths(raw: object, field_name: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if raw is None:
        raw = []
    if isinstance(raw, str):
        items = [line.strip() for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise ValueError(f"{field_name} 必须是路径列表")
    if not items and not allow_empty:
        raise ValueError(f"{field_name} 不能为空")
    normalized = tuple(dict.fromkeys(str(absolute_path(item)) for item in items))
    if len(normalized) > 32:
        raise ValueError(f"{field_name} 最多配置 32 个目录")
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
    u115_staging_root: str = ""
    priority_rule_group: str = ""
    strm_helper_origin: str = ""
    strm_url_format: str = "pickcode"
    real_115_write_enabled: bool = False

    @classmethod
    def load(cls, raw: dict | None) -> "CoreLoopConfig":
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("核心闭环配置必须是对象")
        data = raw or {}
        storage = str(data.get("u115_storage") or "").strip()
        if len(storage) > 128:
            raise ValueError("115 存储实例 ID 过长")
        lib_roots = _norm_paths(data.get("u115_library_roots"), "115 资源库根目录", allow_empty=True)
        pkg_roots = _norm_paths(data.get("u115_package_roots"), "115 资源大包目录", allow_empty=True)
        local_strm = str(data.get("local_strm_root") or "").strip()
        if local_strm:
            local_strm = str(absolute_path(local_strm))
        staging = str(data.get("u115_staging_root") or "").strip()
        if staging:
            staging = str(absolute_path(staging))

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

        rule_group = str(data.get("priority_rule_group") or "").strip()
        if len(rule_group) > 128:
            raise ValueError("优先级规则组名称过长")
        origin = parse_origin(str(data.get("strm_helper_origin") or "").strip())
        fmt = str(data.get("strm_url_format") or "pickcode").strip()
        if fmt not in VALID_STRM_FORMATS:
            raise ValueError("STRM 链接格式必须为 pickcode 或 pickname")
        real_write = bool(data.get("real_115_write_enabled", False))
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


def browse_local_directories(path: str = "/", *, limit: int = 200) -> dict:
    """安全浏览 NAS 本地目录树（仅返回子目录列表，用于 STRM 输出根目录选择）。"""
    normalized = str(absolute_path(path or "/"))
    target = Path(normalized)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"本地目录不存在: {normalized}")
    parent = str(target.parent) if str(target) != "/" else "/"
    items: list[dict[str, str]] = []
    try:
        entries = sorted(target.iterdir(), key=lambda entry: entry.name.lower())
    except PermissionError as exc:
        raise PermissionError(f"无权访问本地目录: {normalized}") from exc
    for entry in entries:
        if len(items) >= limit:
            break
        try:
            if entry.is_dir():
                items.append({"name": entry.name, "path": str(entry)})
        except OSError:
            continue
    return {
        "directory": {"path": str(target), "parent": parent},
        "items": items,
    }


def detect_mp_origin() -> str:
    """探测当前 MoviePilot 实例地址作为 115网盘STRM助手 默认地址。"""
    try:
        from app.core.config import settings

        domain = str(getattr(settings, "MP_DOMAIN", "") or "").strip()
        if domain:
            return parse_origin(domain)
        port = int(getattr(settings, "NGINX_PORT", 0) or getattr(settings, "PORT", 3000) or 3000)
        return f"http://127.0.0.1:{port}"
    except Exception:
        return ""


def _parse_p115_path_lines(raw: object) -> tuple[list[str], list[str]]:
    """解析 P115StrmHelper 路径映射行（格式: 本地目录#网盘目录[#0]）。"""
    local_paths: list[str] = []
    cloud_paths: list[str] = []
    if not isinstance(raw, str):
        return local_paths, cloud_paths
    for line in raw.splitlines():
        text = line.strip()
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
    for key in ("full_sync_strm_paths", "increment_sync_strm_paths", "monitor_life_paths"):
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


def read_p115_helper_config() -> dict:
    """从当前 MoviePilot 实例读取 P115StrmHelper 非敏感配置。"""
    try:
        from app.db.systemconfig_oper import SystemConfigOper

        oper = SystemConfigOper()
        for key in ("plugin.P115StrmHelper", "plugin.p115strmhelper"):
            raw = oper.get(key)
            if isinstance(raw, dict) and raw:
                return extract_p115_helper_config(raw)
    except Exception:
        pass
    return extract_p115_helper_config(None)
