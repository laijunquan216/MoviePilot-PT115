"""串行处理显式入队的 PT115 任务，保留每个任务的独立工作副本。"""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import time
from uuid import uuid4

from limits import CODEX, pause_until

ROOT = Path(__file__).resolve().parents[2]
QUEUE = ROOT / "runtime/worker"
POLICY = """仅在当前隔离副本处理以下授权任务，先检查已有进度。遵守 AGENTS.md 安全边界。
调度器负责额度和通知，不执行实验室、通知及调度脚本，不访问凭据、其他目录、网络或 Docker。
仅按明确授权阶段推进，禁止发布、推送、远程验证、修改基线或服务。只执行本任务，保留可复核的本地修改。
最终回答首行在全部完成时写 PT115_DONE，完成一个有实质进展的小阶段且还有授权工作时写 PT115_NEXT，阻塞时写 PT115_BLOCKED，随后用中文报告结果。
"""


def save(job, **state):
    tmp = job / "state.tmp"
    tmp.write_text(json.dumps(dict(updated=int(time.time()), **state)))
    tmp.replace(job / "state.json")


def alert(event):
    try:
        sp.run([sys.executable, "-IB", "tools/lab/notify.py", event, "worker"],
               cwd=ROOT, timeout=15, check=True, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    except (sp.SubprocessError, OSError):
        with (QUEUE / "undelivered").open("a") as out:
            print(event, file=out)


def quota():
    raw = sp.check_output([sys.executable, "-B", "tools/worker/limits.py", "--json"],
                          cwd=ROOT, timeout=30, stderr=sp.DEVNULL)
    return pause_until(json.loads(raw), time.time())


def enqueue(task):
    if not task.strip() or len(task) > 4000:
        raise ValueError("invalid task")
    job = QUEUE / (str(time.time_ns()) + "-" + uuid4().hex[:6])
    job.mkdir()
    (job / "task").write_text(task)
    ref = sp.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    (job / "base").write_text(ref)
    save(job, status="queued")
    print(job)


def stop(proc):
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except sp.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def execute(job):
    work = job / "work"
    if not work.exists():
        temp = job / ("clone-" + uuid4().hex[:6])
        sp.run(["git", "clone", "--quiet", "--no-local", "--no-checkout", str(ROOT), str(temp)],
               check=True, timeout=90)
        sp.run(["git", "remote", "remove", "origin"], cwd=temp, check=True)
        sp.run(["git", "checkout", "--quiet", "--detach", (job / "base").read_text()], cwd=temp, check=True)
        temp.rename(work)
    result = job / f"result-{time.time_ns()}.txt"
    prompt = POLICY + (job / "task").read_text()
    with (job / "private.log").open("ab") as log:
        proc = sp.Popen([CODEX, "exec", "--sandbox", "workspace-write", "--ephemeral",
                         "-o", str(result), "-"], cwd=work, start_new_session=True,
                        stdin=sp.PIPE, stdout=log, stderr=log)
        try:
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            deadline = time.monotonic() + 1800
            while proc.poll() is None:
                try:
                    proc.wait(timeout=30)
                except sp.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    try:
                        until = quota()
                    except Exception:
                        return -1
                    if until:
                        return until
        finally:
            stop(proc)
    if not proc.returncode and result.exists() and result.read_text().splitlines()[:1] == ["PT115_NEXT"]:
        return -2
    if proc.returncode or not result.exists() or result.read_text().splitlines()[:1] != ["PT115_DONE"]:
        until = quota()
        if until:
            return until
        raise RuntimeError("incomplete")
    return 0


def tick(job, state):
    if state["status"] in ("done", "blocked") or state.get("retry", 0) > time.time():
        return
    try:
        until = quota()
    except Exception:
        if state["status"] != "unknown":
            alert("alert")
        save(job, status="unknown", retry=int(time.time()) + 300)
        return
    attempts = state.get("attempts", 0)
    if not until:
        alert("resume" if state["status"] in ("paused", "unknown", "running") else "working")
        attempts += 1
        save(job, status="running", attempts=attempts)
        try:
            if attempts > 5:
                raise RuntimeError("repeated interruptions")
            until = execute(job)
        except Exception as exc:
            save(job, status="blocked", reason=type(exc).__name__)
            alert("alert")
            return
    if until == -2:
        save(job, status="queued")
        alert("passed")
    elif until == -1:
        save(job, status="unknown", retry=int(time.time()) + 300)
        alert("alert")
    elif until:
        save(job, status="paused", retry=until + 10, attempts=state.get("attempts", 0))
        if state["status"] != "paused":
            alert("pause")
    else:
        save(job, status="done")
        alert("done")


def main():
    os.umask(0o077)
    if os.getuid() != 1002 or os.uname().nodename != "qaz-1":
        sys.exit("wrong host")
    QUEUE.mkdir(parents=True, exist_ok=True)
    mode = sys.argv[1]
    if mode == "enqueue":
        return enqueue(sys.stdin.read())
    if mode not in ("serve", "status"):
        sys.exit("serve | status | enqueue")
    if mode == "serve":
        lock = (QUEUE / "lock").open("w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    while True:
        for path in sorted(QUEUE.glob("*/state.json")):
            state = json.loads(path.read_text())
            if mode == "status":
                print(path.parent.name, state)
            else:
                tick(path.parent, state)
        if mode == "status":
            return
        time.sleep(15)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        if sys.argv[1:] == ["serve"]:
            alert("alert")
        raise
