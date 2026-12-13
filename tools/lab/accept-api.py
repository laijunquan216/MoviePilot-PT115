# validated local fixture only
from urllib.error import HTTPError
import sqlite3
if sys.argv[1]=="reload":
    api("/plugin/reload/"+plugin,method="POST")
assert api(path)["downloaders"]=="lab-only"
assert api(path+"/status")["status"]=="configured"
try:
    api(path+"/packages/preview?root_id=1&limit=20")
except HTTPError as exc:
    print("missing proof",exc.code)
    assert exc.code==403
else:
    raise AssertionError("missing proof accepted")
db=sqlite3.connect("file:/config/plugins/PT115Orchestrator/pt115.sqlite3?mode=ro",uri=True)
assert db.execute("pragma user_version").fetchone()==(30,)
assert db.execute("pragma quick_check").fetchone()==("ok",)
assert not db.execute("pragma foreign_key_check").fetchall()
print(sys.argv[1],"V30 integrity, config and route OK")
