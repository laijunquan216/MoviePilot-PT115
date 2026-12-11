"""在合成数据和本地 HTTP 宿主合同上核对 V0.2.4 操作工具。"""
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import urllib.request
from zipfile import ZipFile
from unittest.mock import patch

host, script, bundle = map(Path, sys.argv[1:])
previous = os.environ.get("PT115_FIXTURE_PREVIOUS", "0.2.2")
old_schema = {"0.2.2": 5, "0.2.3": 6}[previous]
temp = tempfile.TemporaryDirectory(prefix="pt115-v024-upgrade-fixture-")
root = Path(temp.name)
local_path = "/config/pt115-v024-candidate.fixture"
with ZipFile(bundle / "MoviePilot-PT115-v0.2.4-candidate.zip") as archive:
    archive.extractall(root / "local-repo")
os.environ.update(CONFIG_DIR=str(root/"config-dir"), DB_TYPE="sqlite")
sys.path.insert(0,str(host))
from fastapi import FastAPI, Request
from fastapi.responses import Response, JSONResponse
import uvicorn
from app.testing.bootstrap import prepare_v3_backend
prepare_v3_backend(Path.cwd())
from app.api.endpoints import plugin
from app.api.response import ResponseAPIRouter
from version import APP_VERSION

fixture_token="fixture-secret-for-local-HTTP-tests"
(root/"token").write_text(fixture_token)
(root/"token").chmod(0o600)
for leaf in ("plugin","db","logs","bin","backups"):
    (root/leaf).mkdir()
db=root/"db/pt115.sqlite3"
package=root/"plugin/__init__.py"
def version(v):
    package.write_text(f'class PT115Orchestrator:\n    plugin_version = "{v}"\n')
def version_db(v):
    with sqlite3.connect(db) as con:
        con.execute(f"PRAGMA user_version={v}")
version(previous)
with sqlite3.connect(db) as con:
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(f"PRAGMA user_version={old_schema}")
    for t in ("torrent_tasks","task_files","download_samples","pt_usage","mp_observations","upload_events","upload_attempts","source_streams","cloud_objects","cloud_scans"):
        con.execute(f"CREATE TABLE {t}(value text)")
        con.execute(f"INSERT INTO {t} VALUES ('fixture')")
(root/"logs/p115strmhelper.log").touch()
(root/"logs/p115strmhelper.log.1").touch()
original={"enabled":True,"downloaders":"fixture","history_days":7,"poll_seconds":60,
          "path_maps":"","upload_logs":"/fixture/助手.log"}
state={"config":dict(original),"mode":"","sent":[]}
class Command:
    def update(self,pid,data):
        assert pid=="PT115Orchestrator" and not set(data)&{"success","message","data"}
        assert type(data["enabled"]) is bool
        state["sent"].append(data.copy())
        state["config"]=data
        if data["enabled"] and "0.2.4" in package.read_text(): version_db(7)
        return SimpleNamespace(success=True,message="")
class Install:
    async def install(self,**kwargs):
        assert kwargs["plugin_id"]=="PT115Orchestrator" and state["config"]["enabled"] is False
        assert "local://PT115Orchestrator?" in kwargs["repo_url"]
        version("0.2.4")
        return SimpleNamespace(success=True,message="",restart_required=False)
def reload(pid):
    assert pid=="PT115Orchestrator" and not state["config"]["enabled"]
    assert previous in package.read_text()
    return plugin._SchemaPluginRuntimeStatus.ACTIVE
async def auth(request: Request):
    assert request.headers.get("authorization")==f"Bearer {fixture_token}"
    return None

app=FastAPI()
app.include_router(plugin.router,prefix="/api/v1/plugin")
extra=ResponseAPIRouter()
@extra.get("/PT115Orchestrator/status")
async def status()->dict:
    return {"status":"configured"}
@extra.get("/PT115Orchestrator/sources")
async def sources()->dict:
    return {"items":[]}
app.include_router(extra,prefix="/api/v1/plugin")
app.dependency_overrides[plugin.get_current_active_superuser_async]=auth
app.dependency_overrides[plugin.get_current_active_superuser]=auth
app.dependency_overrides[plugin.get_plugin_config_command]=lambda:Command()
app.dependency_overrides[plugin.get_background_task_registry]=lambda:None
prefix="/api/v1/plugin/"
@app.middleware("http")
async def negative(request,call_next):
    mode=state["mode"]
    if request.url.path==prefix+"PT115Orchestrator" and request.method=="GET":
        value=state["config"]
        samples={"bare":value,"false":{"success":False,"message":fixture_token,"data":None},
                 "missing":{"success":True,"message":""},
                 "wrong-enabled":{"success":True,"message":"","data":{**value,"enabled":1}},
                 "wrong-history":{**value,"history_days":"7"},
                 "bad-envelope":{"success":"true","message":"","data":value},
                 "extra":{"success":True,"message":"","data":value,"leak":"fixture"},
                 "missing-field":{k:v for k,v in value.items() if k!="poll_seconds"},
                 "credential":{"success":True,"message":fixture_token,"data":value}}
        if mode in samples: return JSONResponse(samples[mode])
        if mode=="http": return JSONResponse({"detail":fixture_token},status_code=403)
        if mode=="invalid": return Response(b'{"broken":',media_type="application/json")
    if mode=="wrong-status" and request.url.path.endswith("/status"):
        return JSONResponse({"success":True,"message":"","data":[]})
    if mode=="wrong-install" and request.url.path.startswith(prefix+"install/"):
        return JSONResponse({"success":True,"message":"","data":{"restart_required":"false"}})
    if mode=="wrong-put" and request.method=="PUT":
        return JSONResponse({"success":True,"message":""})
    if mode=="wrong-reload" and request.url.path.startswith(prefix+"reload/"):
        return JSONResponse({"success":True,"message":"","data":{}})
    if mode=="wrong-sources" and request.url.path.endswith("/sources"):
        return JSONResponse({"success":True,"message":"","data":{"items":"bad"}})
    return await call_next(request)

fake=root/"bin/docker"
fake.write_text("""#!/usr/bin/env python3
import os, shutil, sys
from pathlib import Path
r=Path(os.environ["PT_FIXTURE"])
def map_path(p):
    for origin,target in (("/app/app/plugins/pt115orchestrator",r/"plugin"),
        ("/config/pt115-v024-candidate.fixture",r/"local-repo"),
        ("/config/plugins/PT115Orchestrator",r/"db"),("/config/logs/plugins",r/"logs")):
        if p.startswith(origin): return str(target)+p[len(origin):]
    return p
a=sys.argv[1:]
command=a.pop(0)
if command=="info":
    if os.environ.get("TEST_DOCKER_DENY"):
        sys.exit("permission denied while connecting to Docker")
    print("fixture")
    sys.exit(0)
if command=="cp":
    src,dst=map(lambda p: map_path(p.removeprefix("moviepilot:")),a)
    if Path(src).is_dir(): shutil.copytree(src,dst,dirs_exist_ok=True)
    else: shutil.copyfile(src,dst)
    sys.exit(0)
if a[0]=="-i": a.pop(0)
assert a.pop(0)=="moviepilot"
if a[:2] == ["python3", "-c"] and 'from io import BytesIO' in a[2]:
    a[2]=a[2].replace('assert re.fullmatch(r"/config/pt115-v024-candidate[.][a-zA-Z0-9_-]+", str(root))',
                      'assert root.name == "local-repo"')
os.execvp(a[0],[*a[:3],*map(map_path,a[3:])])
""")
fake.chmod(0o700)
sock=socket.socket()
sock.bind(("127.0.0.1",0))
port=sock.getsockname()[1]
server=uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
def run(*a,fail=None,more=None):
    if a[0] == "upgrade": a = (*a, local_path, bundle)
    env={**os.environ,"PATH":str(root/"bin")+":"+os.environ["PATH"],"PT_FIXTURE":str(root),
         "MP_TOKEN_FILE":str(root/"token"),"MP_API_PORT":str(port),**(more or {})}
    p=subprocess.run(["bash",str(script),*map(str,a)],env=env,capture_output=True,text=True,timeout=25)
    combined=p.stdout+p.stderr
    assert fixture_token not in combined,combined
    if fail:
        assert p.returncode and fail in combined,(APP_VERSION,a,p.returncode,combined)
    else:
        assert p.returncode==0,(a,p.returncode,combined)
    return p.stdout

with patch.object(plugin,"get_plugin_manager",lambda:SimpleNamespace(get_plugin_config=lambda pid:state["config"])), patch.object(plugin,"get_plugin_install_service",lambda:Install()), patch.object(plugin,"reload_plugin_runtime",reload):
    thread.start()
    for _ in range(500):
        if server.started: break
        if not thread.is_alive(): raise RuntimeError("HTTP fixture exited")
        time.sleep(.01)
    assert server.started
    request=urllib.request.Request(f"http://127.0.0.1:{port}{prefix}PT115Orchestrator",headers={"Authorization":f"Bearer {fixture_token}"})
    with urllib.request.urlopen(request) as response:
        payload=json.load(response)
    assert payload["success"] is True and isinstance(payload["message"],str) and payload["data"]==original,payload
    print(APP_VERSION,"真实 HTTP 包装通过",flush=True)
    run("backup",root/"backups",fail="sudo",more={"TEST_DOCKER_DENY":"yes"})
    for case, message in (("http","HTTP 403"),("false","success=false"),("missing","缺少 data"),
                          ("invalid","无效 JSON"),("wrong-enabled","enabled 必须是 bool"),
                          ("wrong-history","history_days 必须是 int"),("bad-envelope","布尔型 success"),
                          ("extra","包装含未声明字段"),("missing-field","缺少配置字段 poll_seconds"),("credential","包含授权凭据")):
        state["mode"]=case
        where=root/"backups"/case
        where.mkdir()
        run("backup",where,fail=message)
        directory,=where.iterdir()
        assert (directory/"BACKUP_INCOMPLETE").is_file() and not (directory/"BACKUP_COMPLETE").exists()
        run("upgrade",directory,fail="禁止用于升级或回滚")
        run("rollback",directory,fail="禁止用于升级或回滚")
    for shape in ("bare","wrapped"):
        state["mode"]="bare" if shape=="bare" else ""
        where=root/"backups"/shape
        where.mkdir()
        run("backup",where)
        directory,=where.iterdir()
        assert (directory/"BACKUP_COMPLETE").exists() and not (directory/"BACKUP_INCOMPLETE").exists()
        assert json.loads((directory/"pt115-config.json").read_text())==original
        with sqlite3.connect(directory/"pt115-before.sqlite3") as con:
            assert con.execute("PRAGMA user_version").fetchone()[0]==old_schema
            assert con.execute("SELECT value FROM source_streams").fetchone()[0]=="fixture"
        state["mode"]=""
        if shape=="wrapped":
            state["mode"]="wrong-put"
            run("upgrade",directory,fail="缺少 data")
            state["mode"]="wrong-install"
            run("upgrade",directory,fail="restart_required")
            state["mode"]=""
        run("upgrade",directory)
        assert not state["sent"][-1]["enabled"] and not state["sent"][-1]["cloud_enabled"]
        skipped = run("upgrade",directory)
        assert "跳过安装" in skipped
        run("enable",directory)
        expected={**original,"cloud_enabled":False,"cloud_native":False,"cloud_strm_probe":False}
        assert state["sent"][-1]==expected
        assert '"user_version": 7' in run("verify")
        for mode,reason in (("wrong-status","状态响应"),("wrong-sources","日志诊断响应")):
            state["mode"]=mode
            run("verify",fail=reason)
        state["mode"]=""
        if shape=="wrapped":
            state["mode"]="wrong-reload"
            run("rollback",directory,fail="data 应为 null")
            state["mode"]=""
            with sqlite3.connect(db) as con: assert con.execute("PRAGMA user_version").fetchone()[0]==old_schema
        run("rollback",directory)
        assert not state["sent"][-1]["enabled"]
        assert f'"user_version": {old_schema}' in run("verify")
        run("enable",directory)
        assert all(state["sent"][-1][k]==v for k,v in original.items())
        state["config"]=dict(original)
        print(APP_VERSION,shape,"备份、配置、升级、回滚端到端通过",flush=True)
    server.should_exit=True
    thread.join(5)
