"""检查已停止的实验室副本或在线只读数据库。"""
import sqlite3
import sys
from pathlib import Path

state = Path(sys.argv[1]).absolute()
version = sys.argv[2]
with sqlite3.connect((state / "user.db").as_uri() + "?mode=ro", uri=True) as db:
    assert db.execute("pragma quick_check").fetchall() == [("ok",)]
    row = db.execute("select declared_version,payload_source_type,payload_receipt,revision "
                     "from pluginidentity where normalized_plugin_id='pt115orchestrator'").fetchone()
    print(row)
    assert row[:2] == (version, "local")
    if version == "0.2.5.2":
        assert row[2] == "sha256:fed15b88452b5c76c34c3fdbaf1e052f41135f20eb450a4472251b533eec1420"
path = state / "plugins/PT115Orchestrator/pt115.sqlite3"
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    assert db.execute("pragma quick_check").fetchall() == [("ok",)]
    assert not db.execute("pragma foreign_key_check").fetchall()
    assert db.execute("pragma user_version").fetchone() == (7,)
    tables = db.execute("select count(*) from sqlite_master where type='table' and name not like 'sqlite_%'").fetchone()
    print("V7", tables)
    assert tables == (27,)
