"""仅供隔离验收使用。输入必须为已冻结的独立 SQLite 备份。"""

from contextlib import closing, contextmanager
from collections.abc import Iterator
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .store import MIGRATIONS


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _schema(db: sqlite3.Connection) -> list:
    return db.execute("""
        SELECT type, name, tbl_name, sql FROM sqlite_schema
        WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name
    """).fetchall()


def _table(db: sqlite3.Connection, name: str) -> dict:
    columns = db.execute(f'PRAGMA table_info("{name}")').fetchall()
    keys = [f'"{c[1]}"' for c in sorted(columns, key=lambda c: c[5]) if c[5]]
    if not keys:
        raise ValueError("缺少稳定主键")
    digest = sha256(_encode([name, columns]))
    count = 0
    for row in db.execute(f'SELECT * FROM "{name}" ORDER BY {",".join(keys)}'):
        # SQLite 动态类型须区分 BLOB、文本、数字和 NULL。
        digest.update(b"\n" + _encode([{"blob": v.hex()} if isinstance(v, bytes) else v
                                      for v in row]))
        count += 1
    return {"rows": count, "sha256": digest.hexdigest()}


def _frozen(path: Path) -> tuple:
    if path.is_symlink() or not path.is_file():
        raise ValueError("需要独立冻结副本")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("冻结副本存在伴随文件")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def database_report(path: Path, *, stage: str, batch: str, receipt: str,
                    candidate: str) -> dict:
    """生成数据库分项。缺证直接拒绝，不生成部分报告或推断外部证据。"""
    with _database_snapshot(path, stage=stage, batch=batch, receipt=receipt, candidate=candidate) as (_, report):
        return report


@contextmanager
def _database_snapshot(path: Path, *, stage: str, batch: str, receipt: str,
                       candidate: str) -> Iterator[tuple[sqlite3.Connection, dict]]:
    version = {"T0": 7, "T1": 30, "T2": 30, "rollback": 7, "restored": 7}.get(stage)
    if not version or len(MIGRATIONS) != 30 or not all(
            isinstance(v, str) and re.fullmatch("[0-9a-f]{%d}" % n, v)
            for v, n in ((batch, 32), (receipt, 32), (candidate, 64))):
        raise ValueError("验收阶段或绑定无效")
    with closing(sqlite3.connect(":memory:")) as reference:
        for migration in MIGRATIONS[:version]:
            for statement in migration:
                reference.execute(statement)
        expected = _schema(reference)
    before = _frozen(path)
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            if (db.execute("PRAGMA user_version").fetchone() != (version,)
                    or _schema(db) != expected
                    or db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError("冻结库结构或完整性异常")
            tables = {name: _table(db, name) for kind, name, _, _ in expected if kind == "table"}
            report = dict(stage=stage, batch=batch, receipt=receipt, candidate=candidate,
                          utc=datetime.now(timezone.utc).isoformat(), version=version,
                          schema_sha256=sha256(_encode(expected)).hexdigest(), tables=tables,
                          database_complete=True, quick_check="ok", foreign_key_errors=0)
            report["sha256"] = sha256(_encode(report)).hexdigest()
            db.row_factory = sqlite3.Row
            yield db, report
    except sqlite3.Error:
        raise ValueError("冻结库读取失败") from None
    if before != _frozen(path):
        raise ValueError("冻结副本发生变化")


def check_migration(t0: dict, t1: dict) -> None:
    """只核对本地生成的可信数据库分项，摘要不提供来源认证。"""
    for report, stage, version in ((t0, "T0", 7), (t1, "T1", 30)):
        body = {k: v for k, v in report.items() if k != "sha256"}
        if (report.get("sha256") != sha256(_encode(body)).hexdigest()
                or report.get("stage") != stage or report.get("version") != version
                or report.get("database_complete") is not True):
            raise ValueError("数据库分项不完整")
    if any(t0[k] != t1[k] for k in ("batch", "receipt", "candidate")):
        raise ValueError("验收绑定不一致")
    old, new = t0["tables"], t1["tables"]
    if (len(old) != 27 or len(new) != 47 or any(new.get(k) != v for k, v in old.items())
            or any(not k.startswith("pkg_") or new[k]["rows"] != 0 for k in new.keys() - old.keys())):
        raise ValueError("迁移历史或新增表异常")


def reconcile_recovery(t0: dict, copy: Path, *, stage: str, incident: Path | None = None) -> dict:
    """只读核对 V7 副本。提交后必须另附 V30 现场，差异仅定位到表。"""
    if stage not in ("rollback", "restored") or (stage == "restored") != (incident is not None):
        raise ValueError("恢复阶段与现场证据不匹配")
    binding = {key: t0.get(key) for key in ("batch", "receipt", "candidate")}
    baseline = {k: v for k, v in t0.items() if k != "sha256"}
    if (t0.get("sha256") != sha256(_encode(baseline)).hexdigest()
            or t0.get("stage") != "T0" or t0.get("version") != 7
            or t0.get("database_complete") is not True or t0.get("quick_check") != "ok"
            or t0.get("foreign_key_errors") != 0):
        raise ValueError("T0 数据库证据无效")
    scene = None
    if incident is not None:
        frozen = _frozen(incident)
        scene = database_report(incident, stage="T2", **binding)
    current = database_report(copy, stage=stage, **binding)
    if scene is not None and _frozen(incident) != frozen:
        raise ValueError("异常现场发生变化")
    old = t0.get("tables")
    if (not isinstance(old, dict) or old.keys() != current["tables"].keys()
            or t0.get("schema_sha256") != current["schema_sha256"]):
        raise ValueError("T0 表或结构不完整")
    changed = sorted(name for name, value in current["tables"].items() if old[name] != value)
    result = dict(t0_sha256=t0["sha256"], copy=current, t2=scene,
                  matches_t0=not changed, changed_tables=changed)
    if scene is not None:
        result["incident_history_changes"] = sorted(
            name for name in old if scene["tables"][name] != old[name])
        result["incident_new_rows"] = {
            name: value["rows"] for name, value in scene["tables"].items() if name not in old}
    return result


def row_digest(table: str, row: tuple) -> str:
    """按 V30 列顺序对独立预期行取摘要，包含主键和表名。"""
    return sha256(_encode([table, [{"blob": v.hex()} if isinstance(v, bytes) else v
                                   for v in row]])).hexdigest()


def _indexed_rows(path: Path, table: str) -> dict[bytes, str]:
    # 表名只来自已核对结构的本地报告。
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    result = {}
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        columns = db.execute(f'PRAGMA table_info("{table}")').fetchall()
        pk = [c[0] for c in columns if c[5]]
        for row in db.execute(f'SELECT * FROM "{table}"'):
            key = tuple(row[i] for i in pk)
            if None in key or any(isinstance(v, bytes) for v in key):
                raise ValueError("主键不可核对")
            encoded = _encode(key)
            if encoded in result:
                raise ValueError("主键重复")
            result[encoded] = row_digest(table, row)
    return result


def reconcile_delta(t0: dict, t1: dict, before: Path, after: Path, *, expected: dict) -> dict:
    """核对可信隔离宿主预先冻结的增量清单。仅允许追加及指定游标替换。"""
    check_migration(t0, t1)
    if (type(expected) is not dict or expected.keys() != {"t1_sha256", "changes"}
            or expected["t1_sha256"] != t1["sha256"]
            or type(expected["changes"]) is not list):
        raise ValueError("增量清单绑定无效")
    approved = set()
    for item in expected["changes"]:
        if (type(item) is not dict or item.keys() != {"table", "before", "after"}
                or type(item["table"]) is not str or item["table"] not in t1["tables"]
                or type(item["after"]) is not str
                or not re.fullmatch("[0-9a-f]{64}", item["after"])
                or (item["before"] is not None and (
                    item["table"] != "source_streams" or type(item["before"]) is not str
                    or not re.fullmatch("[0-9a-f]{64}", item["before"])))):
            raise ValueError("增量条目无效")
        entry = (item["table"], item["before"], item["after"])
        if entry in approved:
            raise ValueError("重复增量")
        approved.add(entry)
    stamps = _frozen(before), _frozen(after)
    if stamps[0][:2] == stamps[1][:2]:
        raise ValueError("需要独立的 T1 和 T2 副本")
    binding = {key: t1[key] for key in ("batch", "receipt", "candidate")}
    initial = database_report(before, stage="T1", **binding)
    if any(initial[k] != t1[k] for k in ("tables", "schema_sha256")):
        raise ValueError("T1 副本不匹配")
    final = database_report(after, stage="T2", **binding)
    changes = []
    for table, summary in final["tables"].items():
        if summary == initial["tables"][table]:
            continue
        old = _indexed_rows(before, table)
        new = _indexed_rows(after, table)
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) != new.get(key):
                changes.append((table, old.get(key), new.get(key)))
    if stamps != (_frozen(before), _frozen(after)):
        raise ValueError("核销期间副本发生变化")
    actual = set(changes)
    return dict(t1_sha256=t1["sha256"], t2=final, expected_sha256=sha256(_encode(expected)).hexdigest(),
                matches_expected=actual == approved, unexpected=[c for c in changes if c not in approved],
                missing=sorted(approved - actual, key=_encode), matched=len(actual & approved))
