"""受管理员权限保护的安装发现与只读诊断。"""

from pathlib import Path, PurePosixPath
import os
import re
import stat

from .config import Settings, absolute_path
from .qb import QbReader
from .upload import _directory


ASSISTANT_LOG = re.compile(r"p115strmhelper(?:[-_][a-z0-9_-]+)?\.log", re.I)


def readable_log(path: PurePosixPath) -> bool:
    try:
        with _directory(path.parent) as folder:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            try:
                return stat.S_ISREG(os.fstat(fd).st_mode)
            finally:
                os.close(fd)
    except OSError:
        return False


def discover_logs(root: Path) -> list[str]:
    path = PurePosixPath(root) / "plugins"
    try:
        with _directory(path) as folder:
            matches = sorted(name for name in os.listdir(folder) if ASSISTANT_LOG.fullmatch(name))[:32]
    except OSError:
        return []
    return [str(path / name) for name in matches if readable_log(path / name)]


def discover() -> dict:
    downloaders = []
    mappings = set()
    assistant = None
    logs = []
    try:
        from app.sdk.services import DownloaderHelper

        for name, config in sorted(DownloaderHelper().get_configs().items()):
            if config.type != "qbittorrent":
                continue
            downloaders.append(name)
            for storage_path, download_path in config.path_mapping or ():
                try:
                    # MoviePilot stores mappings in send direction. qB observations use the return direction.
                    source = absolute_path(download_path)
                    target = absolute_path(storage_path.removeprefix("local:"))
                    mappings.add(f"{source} => {target}")
                except (TypeError, ValueError):
                    continue
    except Exception:
        downloaders, mappings = [], set()
    try:
        from app.sdk.plugin import PluginManager

        assistant = any(
            "p115strmhelper" in {(plugin.id or "").casefold(), (plugin.source_plugin_id or "").casefold()}
            for plugin in PluginManager().get_installed_plugins()
        )
    except Exception:
        pass
    try:
        from app.sdk.config import settings

        logs = discover_logs(settings.LOG_PATH)
    except (ImportError, OSError, AttributeError):
        pass
    return {"downloaders": downloaders, "path_suggestions": sorted(mappings),
            "assistant_installed": assistant, "logs": logs}


def source_config(settings: Settings) -> dict:
    return {"mp_history": settings.enabled and settings.history_enabled and bool(settings.downloaders),
            "qb": settings.enabled and settings.qb_enabled and bool(settings.downloaders),
            "upload": settings.enabled and settings.upload_enabled and bool(settings.upload_logs)}


def test_downloader(name: str) -> bool:
    # Numeric version metadata is requested; no torrent list or preference sync.
    try:
        return bool(QbReader(name).client.app_version())
    except Exception:
        return False
