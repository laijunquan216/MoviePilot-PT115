"""用 Git 候选归档生成旧格式数据库，离线验证直升数据完整性。"""

import json
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Event

from support import ROOT, load_plugin


TAGS = {
    "v0.1.1-candidate": 4,
    "v0.1.2-candidate": 4,
    "v0.2.0-candidate": 5,
    "v0.2.1-candidate": 5,
    "v0.2.2-candidate": 5,
    "v0.2.3-candidate": 6,
    "v0.2.4-candidate": 7,
    "v0.2.5-candidate": 7,
}
STAMP = "【INFO】2026-12-10 09:00:00,000 [-] - "
NOW = 1796864410000
HASH = "a" * 40


def rows(db, tables):
    result = {}
    for table in tables:
        data = db.execute(f'SELECT * FROM "{table}"')
        if isinstance(tables, dict) and tables[table]:
            data = ({key: row[key] for key in tables[table][0]} for row in data)
        result[table] = sorted((dict(row) for row in data), key=lambda row: json.dumps(row, sort_keys=True))
    return result


def seed(directory, version):
    plugin, _ = load_plugin()
    store = plugin.Store(directory / "pt115.sqlite3")
    store.start()
    settings = plugin.Settings()
    log = directory / "p115strmhelper.log"
    log.write_text(STAMP + "【目录上传】/fixture/library/影片.mkv 上传到网盘 /fixture/115/影片.mkv 成功\n")
    qb = plugin.collector.poll_qb.__globals__
    with store.write() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
        for kind in ("download", "transfer"):
            plugin.moviepilot.record(db, kind, {
                "kind": kind, "history_id": 1, "observed_at": NOW - 20000,
                "occurred_at": NOW - 20000, "downloader": "fixture", "info_hash": HASH,
                "src": "/fixture/qb/影片.mkv", "dest": "/fixture/library/影片.mkv" if kind == "transfer" else None,
                "success": kind == "transfer",
            }, "event")
        qb["observe"](db, "fixture", HASH, {"state": "downloading", "downloaded": 5}, (
            qb["TorrentFile"]("id:0", "影片.mkv", "/fixture/qb/影片.mkv", 10, True, True),
        ), NOW - 15000)
        store.gap(db, "fixture", "synthetic_gap", NOW)
        if version >= 5:
            index = plugin.cloud_index
            index.register_roots(db, (index.Root("fixture", "42", "/fixture/115", "library"),))
            root = db.execute("SELECT * FROM cloud_roots").fetchone()
            index.observe(db, root, index.Item("57", "42", "file", "/fixture/115/影片.mkv", 10, 1), NOW)
    plugin.collector.scan(store, PurePosixPath(log), settings, NOW, Event())
    with store.read() as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
        saved = rows(db, tables)
        assert all(saved[key] for key in ("torrent_tasks", "task_files", "mp_observations", "pt_usage",
                                           "upload_events", "upload_attempts", "source_streams"))
        (directory / "snapshot.json").write_text(json.dumps(saved))
    store.stop()


def verify(directory, version):
    plugin, _ = load_plugin()
    store = plugin.Store(directory / "pt115.sqlite3")
    expected = json.loads((directory / "snapshot.json").read_text())
    store.start()
    with store.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(plugin.store.MIGRATIONS)
        assert rows(db, expected) == expected
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    if version in (4, 5, 6):
        backup = plugin.Store(directory / f"pt115.pre-v{version}.sqlite3")
        with backup.read() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == version
            assert rows(db, expected) == expected
    log = PurePosixPath(directory / "p115strmhelper.log")
    for _ in range(3):
        plugin.collector.scan(store, log, plugin.Settings(), NOW + 1000, Event())
    with store.read() as db:
        preserved = {key: value for key, value in expected.items() if key != "source_streams"}
        assert rows(db, preserved) == preserved
    store.stop()


def main():
    with TemporaryDirectory(prefix="pt115-upgrade-matrix-") as directory:
        root = Path(directory)
        for tag, version in TAGS.items():
            baseline = root / tag
            baseline.mkdir()
            archive = root / "source.tar"
            with archive.open("wb") as stream:
                subprocess.run(["git", "archive", tag], cwd=ROOT, stdout=stream, check=True)
            with tarfile.open(archive) as source:
                source.extractall(baseline, filter="data")
            # Run the seed script from outside this repository so the baseline support module wins.
            script = baseline / "tests" / "seed_upgrade_matrix.py"
            script.write_bytes(Path(__file__).read_bytes())
            subprocess.run([sys.executable, "-B", str(script), "seed", str(baseline), str(version)], check=True)
            verify(baseline, version)
            print(f"{tag}: V{version} → V7，旧表逐行一致，续读无重复")
        plugin, _ = load_plugin()
        store = plugin.Store(root / "fresh.sqlite3")
        store.start()
        with store.read() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == len(plugin.store.MIGRATIONS)
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert db.execute("SELECT count(*) FROM cloud_objects").fetchone()[0] == 0
        store.stop()
        print("全新 V7 安装通过")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        seed(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        main()
