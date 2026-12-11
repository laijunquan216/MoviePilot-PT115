"""只跑本地 SQLite，模拟 64 个目录与 32,000 个文件的两次完整遍历。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter

from support import load_plugin


plugin, _ = load_plugin()
scan = plugin.cloud_scan
index = plugin.cloud_index
DIRECTORIES = 64
FILES_PER_DIRECTORY = 500


def reader(job):
    directory = int(job["provider_id"])
    offset = int(job["cursor"] or "0")
    count = FILES_PER_DIRECTORY if directory else DIRECTORIES
    end = min(offset + scan.PAGE_SIZE, count)
    if directory:
        items = tuple(index.Item(str(100_000 + directory * FILES_PER_DIRECTORY + i), str(directory),
                                 "file", f"{job['path']}/{i}.mkv", 1024 + i, 1, f"{i:040x}",
                                 None, "host_u115_open_list")
                      for i in range(offset, end))
    else:
        items = tuple(index.Item(str(i + 1), "0", "dir", f"/fixture/{i+1}", None, 1)
                      for i in range(offset, end))
    terminal = end == count
    return scan.Page(items, None if terminal else str(end), None, count, False, "99",
                     scan.NativeReceipt(offset, scan.PAGE_SIZE, count, terminal),
                     3 + int(offset == 0) + int(bool(items) and terminal) + int(terminal and offset > 0))


def main():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "scale.sqlite3"
        store = plugin.Store(path)
        store.start()
        stopped = Event()
        with store.write() as db:
            index.register_roots(db, (index.Root("fixture", "0", "/fixture", "library"),), native=True)
        for sweep in (1, 2):
            start = perf_counter()
            with store.write() as db:
                job = scan.enqueue(db, 2, None, "rescan", sweep * 1000)
            blocks = 0
            while scan.scan_once(store, reader, sweep * 1000 + blocks, stopped):
                blocks += 1
            with store.read() as db:
                result = dict(db.execute("SELECT coverage_level,native_requests FROM cloud_scans WHERE id=?",
                                         (job,)).fetchone())
                assert result["coverage_level"] == sweep + 1
                assert db.execute("SELECT count(*) FROM cloud_objects WHERE kind='file'").fetchone()[0] == 32000
            print(json.dumps({**result, "sweep": sweep, "directories": DIRECTORIES + 1,
                              "files": DIRECTORIES * FILES_PER_DIRECTORY, "pages": blocks,
                              "seconds": round(perf_counter()-start, 3), "db_bytes": path.stat().st_size,
                              "wal_bytes": Path(str(path)+"-wal").stat().st_size if Path(str(path)+"-wal").exists() else 0}))
        store.stop()


if __name__ == "__main__":
    main()
