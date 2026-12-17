"""管理员配置及路径范围。"""

from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _lines(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError(f"{label}必须是长度不超过 8192 的文本")
    lines = tuple(dict.fromkeys(line.strip() for line in value.splitlines() if line.strip()))
    if len(lines) > 64 or any(len(line) > 1024 or any(ord(c) < 32 for c in line) for line in lines):
        raise ValueError(f"{label}包含无效条目")
    return lines


def absolute_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.is_absolute() or path.root != "/" or ".." in path.parts or path == PurePosixPath("/"):
        raise ValueError("路径必须是根目录下的绝对路径，且不能包含上级目录引用")
    if any(ord(c) < 32 for c in value) or "\\" in value:
        raise ValueError("路径含无效字符")
    return path


def _integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 6:
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}必须是 {minimum} 至 {maximum} 的整数")
    return value


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    downloaders: tuple[str, ...] = ()
    history_days: int = 7
    poll_seconds: int = 60
    path_maps: tuple[tuple[PurePosixPath, PurePosixPath], ...] = ()
    upload_logs: tuple[PurePosixPath, ...] = ()
    history_enabled: bool = True
    qb_enabled: bool = True
    upload_enabled: bool = True
    log_timezone: str = "Asia/Shanghai"

    @property
    def active_logs(self) -> tuple[PurePosixPath, ...]:
        return self.upload_logs if self.enabled and self.upload_enabled else ()

    @classmethod
    def load(cls, raw: dict[str, Any] | None, default_timezone: str = "Asia/Shanghai",
             *, sealed_only: bool = False) -> "Settings":
        raw = {} if raw is None else raw
        if not isinstance(raw, dict):
            raise ValueError("插件配置必须是结构化对象")
        enabled = raw.get("enabled", False)
        if type(enabled) is not bool:
            raise ValueError("观察开关必须是布尔值")
        sources = (raw.get("history_enabled", raw.get("mp_history", True)),
                   raw.get("qb_enabled", True),
                   raw.get("upload_enabled", raw.get("logs_enabled", True)))
        if any(type(value) is not bool for value in sources):
            raise ValueError("数据源开关必须是布尔值")
        history_enabled, qb_enabled, upload_enabled = sources
        downloaders = _lines(raw.get("downloaders", ""), "下载器")
        logs = tuple(absolute_path(line) for line in _lines(raw.get("upload_logs", ""), "日志路径"))
        configured_logs = set(logs)
        logs = tuple(location for location in logs if not (
            re.fullmatch(r"\.[1-9][0-9]{0,2}", location.suffix)
            and location.with_suffix("") in configured_logs
        ))
        maps = {}
        for line in _lines(raw.get("path_maps", ""), "路径映射"):
            source, separator, target = line.partition(" => ")
            if not separator:
                raise ValueError("路径映射格式为 /来源 => /目标")
            source_path, target_path = absolute_path(source), absolute_path(target)
            if source_path in maps and maps[source_path] != target_path:
                raise ValueError("同一来源前缀的目标路径冲突")
            maps[source_path] = target_path
        timezone = raw.get("log_timezone", default_timezone)
        if not isinstance(timezone, str) or not timezone or len(timezone) > 80:
            raise ValueError("日志时区无效")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("日志时区无效") from None
        if enabled and not sealed_only and not (((history_enabled or qb_enabled) and downloaders) or (upload_enabled and logs)):
            raise ValueError("启用观察前至少指定一个下载器或日志文件")
        return cls(
            enabled, downloaders,
            _integer(raw.get("history_days", 7), "回补天数", 1, 90),
            _integer(raw.get("poll_seconds", 60), "轮询间隔", 15, 3600),
            tuple(sorted(maps.items(), key=lambda pair: -len(pair[0].parts))), logs, *sources, timezone,
        )

    def map_path(self, path: PurePosixPath) -> PurePosixPath:
        for source, target in self.path_maps:
            if path.is_relative_to(source):
                return target / path.relative_to(source)
        return path

    def model(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "history_enabled": self.history_enabled,
            "qb_enabled": self.qb_enabled,
            "upload_enabled": self.upload_enabled,
            "downloaders": "\n".join(self.downloaders),
            "history_days": self.history_days,
            "poll_seconds": self.poll_seconds,
            "log_timezone": self.log_timezone,
            "path_maps": "\n".join(f"{source} => {target}" for source, target in self.path_maps),
            "upload_logs": "\n".join(map(str, self.upload_logs)),
        }


FORM_FIELDS = (
    ("VSwitch", "enabled", "启用只读观察", {}),
    ("VSwitch", "history_enabled", "MoviePilot 历史", {}),
    ("VSwitch", "qb_enabled", "qBittorrent 采集", {}),
    ("VSwitch", "upload_enabled", "115 助手日志", {}),
    ("VTextarea", "downloaders", "观察的下载器实例名（每行一个）", {}),
    ("VTextField", "history_days", "历史回补天数", {"type": "number", "min": 1, "max": 90}),
    ("VTextField", "poll_seconds", "轮询间隔（秒）", {"type": "number", "min": 15, "max": 3600}),
    ("VTextarea", "path_maps", "路径映射（每行 /来源 => /目标）", {}),
    ("VTextField", "log_timezone", "日志时区（IANA）", {}),
    ("VTextarea", "upload_logs", "115 助手日志绝对路径（每行一个）", {}),
)
