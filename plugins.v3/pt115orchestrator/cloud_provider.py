"""MoviePilot 3.3.2 的已核对只读存储入口。"""

import hashlib
import json
from pathlib import Path
import sqlite3

from .config import absolute_path
from .cloud_index import Item, bounded_int, identifier
from .cloud_scan import CoverageError, PAGE_SIZE, Page


class MoviePilotReader:
    """整目录投影按本地快照切页。宿主接口缺少原生覆盖证明。"""

    def __init__(self):
        self._key = None
        self._items: tuple[Item, ...] = ()
        self._snapshot: str | None = None

    def __call__(self, job: sqlite3.Row) -> Page:
        from app.chain.storage import StorageChain
        from app.sdk.services import StorageHelper

        key = (job["scan_id"], job["provider_id"], job["path"])
        if key != self._key or job["cursor"] is None:
            conf = StorageHelper().get_storage(job["storage"])
            if conf is None or conf.id != job["storage"] or conf.type != "u115":
                raise CoverageError("storage_instance_unverified")
            try:
                chain = StorageChain()
                root = chain.get_file_item_strict(job["storage"], Path(job["root_path"]))
                directory = root if job["path"] == job["root_path"] else chain.get_file_item_strict(
                    job["storage"], Path(job["path"]),
                )
                if (root is None or root.type != "dir" or str(root.fileid) != job["root_provider_id"]
                        or directory is None or directory.type != "dir" or str(directory.fileid) != job["provider_id"]):
                    raise CoverageError("directory_identity_changed")
                rows = chain.list_files(directory, recursion=False)
                if rows is None:
                    raise RuntimeError("缺少目录列表")
            except CoverageError:
                raise
            except Exception as exc:
                raise RuntimeError("宿主存储查询失败") from exc
            if len(rows) > 100_000:
                raise CoverageError("directory_entry_limit")
            try:
                items = tuple(sorted((self.project(row, job["storage"]) for row in rows),
                                     key=lambda item: (item.provider_id, item.path)))
            except (TypeError, ValueError, AttributeError) as exc:
                raise CoverageError("invalid_provider_entry") from exc
            self._snapshot = hashlib.sha256(json.dumps([vars(item) for item in items], sort_keys=True).encode()).hexdigest()
            self._key, self._items = key, items
        try:
            offset = int(job["cursor"] or "0")
        except ValueError as exc:
            raise CoverageError("invalid_cursor") from exc
        if not 0 <= offset <= len(self._items):
            raise CoverageError("snapshot_changed")
        end = min(offset + PAGE_SIZE, len(self._items))
        return Page(self._items[offset:end], str(end) if end < len(self._items) else None,
                    self._snapshot, None, False)

    @classmethod
    def project(cls, row, storage: str) -> Item:
        if row.storage not in (storage, "u115"):
            raise ValueError("返回的对象不属于请求的存储实例")
        sha1 = getattr(row, "sha1", None) if "sha1" in getattr(type(row), "model_fields", {}) else None
        return Item(identifier(row.fileid), row.parent_fileid, row.type, row.path,
                    bounded_int(row.size), cls._timestamp(row.modify_time), sha1, row.pickcode,
                    "mp_u115_fileitem" if sha1 else None)

    @staticmethod
    def _timestamp(value: object) -> int | None:
        if type(value) in (int, float) and 0 <= value < 2**53:
            return bounded_int(int(value * 1000))
        return None


def configured_storages() -> list[dict]:
    from app.sdk.services import StorageHelper

    return [{"id": conf.id, "name": conf.name or conf.id, "account_identity": "unknown",
             "availability": "configured"} for conf in StorageHelper().get_storagies()
            if conf.id and conf.type == "u115"]


class BrowseUnavailable(RuntimeError):
    pass


def browse(storage: str, parent: str, offset: int) -> dict:
    from app.chain.storage import StorageChain
    from app.schemas.file import FileItem

    configured = configured_storages()
    by_id = {entry["id"]: entry["id"] for entry in configured if entry.get("id")}
    by_name = {entry.get("name"): entry["id"] for entry in configured if entry.get("id") and entry.get("name")}
    resolved_storage = by_id.get(storage) or by_name.get(storage)
    if not resolved_storage:
        raise ValueError("存储实例未匹配")
    path = "/" if parent in ("/", "//") else str(absolute_path(parent))
    chain = StorageChain()
    if path == "/":
        directory = FileItem(storage=resolved_storage, path="/", type="dir", fileid="0")
    else:
        try:
            directory = chain.get_file_item_strict(resolved_storage, Path(path))
        except Exception as exc:
            raise BrowseUnavailable("宿主目录详情读取失败") from exc
    if (directory is None or directory.type != "dir"
            or directory.storage not in (resolved_storage, "u115")
            or not directory.path or str(Path(directory.path)) != path):
        raise ValueError("目录身份不匹配")
    parent_id = identifier(directory.fileid)
    if (parent_id == "0") != (path == "/"):
        raise ValueError("目录 ID 不匹配")
    try:
        rows = chain.list_files(directory, recursion=False)
    except Exception as exc:
        raise BrowseUnavailable("宿主单层列表读取失败") from exc
    if not isinstance(rows, list) or len(rows) > 100_000:
        raise BrowseUnavailable("目录响应不可用或超出客户端容量")
    items = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for row in rows:
        if row.type != "dir":
            continue
        entry = MoviePilotReader.project(row, resolved_storage).normalized(parent_id, path)
        if entry.provider_id in ("0", parent_id) or row.parent_fileid is None:
            raise ValueError("子目录身份不匹配")
        if entry.provider_id in seen_ids or entry.path in seen_paths:
            raise ValueError("子目录标识或路径重复")
        seen_ids.add(entry.provider_id)
        seen_paths.add(entry.path)
        items.append(entry)
    items.sort(key=lambda row: row.path)
    return {"directory": {"id": parent_id, "path": path}, "items": [
        {"id": row.provider_id, "path": row.path} for row in items[offset:offset + PAGE_SIZE]
    ], "next_offset": offset + PAGE_SIZE if offset + PAGE_SIZE < len(items) else None,
            "coverage": "provider_coverage_unverified"}
