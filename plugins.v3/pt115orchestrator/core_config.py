"""V0.6 核心闭环通用配置模型（零硬编码，支持动态读取 MP 优先级规则组）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import PurePosixPath
from time import time

from .cloud_verify import parse_origin
from .config import absolute_path

VALID_STRM_FORMATS = ("pickcode", "pickname")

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
