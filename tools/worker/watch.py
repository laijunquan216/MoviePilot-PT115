"""Read-only job watchdog, independent of the model turn and service main loop."""
import json
import os
import subprocess
import time
from pathlib import Path
import outbox

ROOT=Path(__file__).resolve().parents[2]
JOB=ROOT/"runtime/worker/1797112306143939212-g6auto"


def issue(s,now,active):
    if not active:
        return "Worker 服务已停止"
    age=now-s["updated"]
    status=s["status"]
    if status=="running" and age>2100:
        return "开发轮超过 35 分钟"
    if status=="pending_acceptance" and age>4500:
        return "验收脚本超时"
    if status in ("queued","waiting_quota","unknown","cooldown") and now>max(s["updated"],s.get("retry",0))+300:
        return "已到复核时间，队列未推进"
    return None


if __name__=="__main__":
    os.umask(0o077)
    s=json.loads((JOB/"state.json").read_text())
    active=subprocess.run(["systemctl","--user","is-active","--quiet","pt115-worker.service"],timeout=8).returncode==0
    reason=issue(s,time.time(),active)
    if reason:
        outbox.enqueue(f"watch/{s['updated']}/{reason}",f"PT115 · {reason}。已完成 {s.get('step',0)} 步，请检查运行状态。未重放工具。")
    outbox.flush()
