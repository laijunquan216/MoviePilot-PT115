"""Fresh process on each container boot; only the dedicated synthetic DB survives."""
from pathlib import Path
from threading import Event
import time
from test_cloud_scan import plugin, index, scan, files

root=Path("/fixture")
path=root/"isolated.sqlite3"
fresh=not path.exists()
store=plugin.Store(path)
store.start()
stop=Event()


def read(job):
    start=int(job["cursor"] or "0")
    end=min(4000,start+180)
    return scan.Page(files(max(0,start-5),end),str(end) if end<4000 else None,"stable",4000,True)


try:
    if fresh:
        with store.write() as db:
            index.register_roots(db,(index.Root("fixture","42","/films","library"),))
            scan.enqueue(db,1,None,"incremental",1)
        assert scan.scan_once(store,read,2,stop)
        with store.read() as db:
            assert db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0]==180
        print("checkpoint 180",flush=True)
        (root/"ready").touch()
        time.sleep(120)
        raise TimeoutError("restart not observed")
    assert (root/"ready").is_file()
    assert sum(scan.scan_once(store,read,3+i,stop) for i in range(24))==22
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM cloud_objects").fetchone()[0]==4000
        assert db.execute("SELECT state FROM cloud_scans").fetchone()[0]=="complete"
        assert db.execute("pragma quick_check").fetchone()[0]=="ok"
        assert not db.execute("pragma foreign_key_check").fetchall()
    print("recovered 4000 unique, 22 remaining pages, integrity OK",flush=True)
finally:
    store.stop()
