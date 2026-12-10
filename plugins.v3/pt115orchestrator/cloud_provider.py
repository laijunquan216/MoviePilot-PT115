"""MoviePilot 3.3.2 的已核对只读存储入口。"""

import hashlib
import json
from pathlib import Path
import sqlite3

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
                items = tuple(sorted((
                    Item(identifier(row.fileid), row.parent_fileid, row.type, row.path,
                         bounded_int(row.size), self._timestamp(row.modify_time), pickcode=row.pickcode)
                    for row in rows
                ), key=lambda item: (item.provider_id, item.path)))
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

    @staticmethod
    def _timestamp(value: object) -> int | None:
        if type(value) in (int, float) and 0 <= value < 2**53:
            return bounded_int(int(value * 1000))
        return None
