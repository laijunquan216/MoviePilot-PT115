"""Private, restart-safe Telegram spool. Only scheduler-generated text."""
import fcntl
import hashlib
import json
import os
import time
from pathlib import Path
from importlib.util import module_from_spec, spec_from_file_location

spec = spec_from_file_location("pt_notify", Path(__file__).parents[1]/"lab/notify.py")
tg = module_from_spec(spec)
spec.loader.exec_module(tg)
ROOT = tg.CONFIG.parent / "outbox"
DELAYS = (45, 180, 900, 3600)


def write(p, data):
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(p)


def enqueue(key, text):
    ROOT.mkdir(mode=0o700, exist_ok=True)
    file = ROOT / (hashlib.sha256(key.encode()).hexdigest()+".json")
    with (ROOT/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not file.exists():
            write(file, dict(text=text, tries=0, due=int(time.time()), event=key))
    return file


def flush():
    if not ROOT.exists():
        return
    with (ROOT/"lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for file in sorted(ROOT.glob("*.json"), key=lambda f:f.stat().st_mtime):
            item = json.loads(file.read_text())
            if not item.get("due") or item["due"] > time.time():
                continue
            n = item["tries"]
            item.update(tries=n+1, due=int(time.time())+60)
            write(file,item)
            try:
                info = tg.CONFIG.lstat()
                if info.st_uid != os.getuid() or info.st_mode & 0o077 or tg.CONFIG.is_symlink():
                    raise PermissionError()
                tg.deliver(**json.loads(tg.CONFIG.read_text()), text=item["text"])
            except Exception as exc:
                wait = 0
                if getattr(exc,"code",0)==429:
                    try:
                        wait=int(json.load(exc)["parameters"]["retry_after"])
                    except Exception:
                        wait=300
                item.setdefault("errors",[]).append([int(time.time()),type(exc).__name__,getattr(exc,"code",None)])
                item["due"] = int(time.time())+max(DELAYS[n],wait) if n<len(DELAYS) else None
            else:
                item.update(sent=int(time.time()),due=None)
            write(file,item)
            break


def notice(job, event):
    if event=="alert" and json.loads((job/"state.json").read_text())["status"]=="failed":
        state=json.loads((job/"state.json").read_text())
        enqueue(f"{job.name}/failed/{state['updated']}",f"PT115 · 第 {state.get('step',0)} 步异常停止。副本已保留，请复核进度或中断现场后恢复。")
        return
    result=tg.report(job,event)
    if not result:
        return
    key,text=result
    if event=="passed" and (job/"telegram-stage").exists() and (job/"telegram-stage").read_text()==key:
        return
    state=json.loads((job/"state.json").read_text())
    suffix="" if event in ("passed","done") else str(state["updated"])
    enqueue(f"{job.name}/{event}/{key}/{suffix}",text)


def pulse(job):
    now=int(time.time())
    p=job/"last-progress"
    if not p.exists() or now-int(p.read_text())>=7200:
        if p.exists():
            s=json.loads((job/"state.json").read_text())
            head=(job/"checkpoint").read_text()[:8]
            enqueue(f"{job.name}/pulse/{p.read_text()}",f"PT115 · 后台执行中 · 已完成 {s.get('step',0)} 步 · {head}。验收结果待核对。")
        p.write_text(str(now))
