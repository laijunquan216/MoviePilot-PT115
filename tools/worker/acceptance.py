"""G6 control-side gate. A model completion marker cannot attest host or remote evidence."""
import hashlib
import json
from pathlib import Path
import subprocess as sp
import time
import re
import shutil
import outbox

ROOT=Path(__file__).resolve().parents[2]
VERSIONS=("3.3.0","3.3.2")
JOB="1797112306143939212-g6auto"


def valid(folder,label):
    log=folder/(label+".log")
    marker=folder/(label+".ok")
    if not log.is_file() or not marker.is_file() or log.is_symlink() or marker.is_symlink():
        return False
    return marker.read_text().startswith(hashlib.sha256(log.read_bytes()).hexdigest()+"  ")


def missing(folder):
    names=["build","media","matrix","scale-10000","scale-100000","g7","page-10000","page-100000"]
    for v in VERSIONS:
        names.extend([f"contract-{v}",f"perf-{v}",f"browser-{v}",f"{v}/live"])
    gaps=[k for k in names if not valid(folder,k)]
    for v in VERSIONS:
        if f"perf-{v}" not in gaps:
            p=json.loads((folder/f"perf-{v}.log").read_text())
            for key in ("samples_ms","synthetic_preview_samples_ms"):
                samples=p[key]
                if len(samples)!=20 or not all(0<x<60000 for x in samples) or sorted(samples)[18]>2000:
                    gaps.append(f"p95-{v}")
    if "scale-100000" not in gaps:
        p=json.loads((folder/"scale-100000.log").read_text())
        if p["objects"]!=100000 or p["peak_growth_kib"]>256*1024:
            gaps.append("scale-budget")
    return gaps


def verify(job,state):
    head=sp.check_output(["git","rev-parse","HEAD"],cwd=job/"work",text=True).strip()
    if head!=state["checkpoint"] or not re.fullmatch("[a-f0-9]{40}",head):
        raise ValueError("head")
    short=sp.check_output(["git","rev-parse","--short","HEAD"],cwd=job/"work",text=True).strip()
    folder=ROOT/"runtime/accept96"/short
    if shutil.disk_usage(ROOT).free < 8*1024**3:
        raise OSError("disk")
    folder.mkdir(exist_ok=True)
    for script in ("accept.sh","accept-live.sh","offline-g7.sh"):
        with (folder/(script+".trace")).open("ab") as log:
            sp.run(["bash","tools/lab/"+script],cwd=ROOT,stdout=log,stderr=sp.STDOUT,timeout=1400)
        outbox.flush()
    gaps=missing(folder)
    summary=dict(commit=head,step=state["step"],missing=gaps,real_115=False,nas=False,at=int(time.time()))
    (folder/"gate.json").write_text(json.dumps(summary))
    return gaps


def assess(job,state,save):
    # Only the dedicated queue record can run the fixed trusted scripts.
    if job.name!=JOB or not state.get("auto_gate") or state.get("retry",0)>time.time():
        return
    head=state["checkpoint"]
    try:
        gaps=verify(job,state)
    except (OSError,ValueError,KeyError,sp.SubprocessError) as exc:
        gaps=[type(exc).__name__]
    result=dict(state, gaps=gaps,reason="lab" if gaps else "real_115")
    result.pop("retry",None)
    repairable=[k for k in gaps if k.startswith(("browser-","contract-","perf-","p95-")) or k in ("build","g7")]
    if repairable and state.get("repairs",0)<2 and state.get("last_fix")!=head:
        logs=ROOT/"runtime/accept96"/head[:7]
        traces=[]
        for label in repairable:
            path=logs/(label+".log")
            if not path.is_file():
                continue
            body=path.read_text(errors="replace")[-6000:]
            if any(k in body for k in ("AssertionError","SyntaxError","TimeoutError","Error:","FAIL:","ERROR:")):
                frames=re.findall(r'File "/project/tests/([a-z0-9_]+[.]py)", line ([0-9]+)',body)
                tests=re.findall(r'(?:FAIL|ERROR): (test_[a-z0-9_]+)',body)
                traces.append(label+" "+str(frames[-3:])+str(tests[:3]))
        if traces:
            result.update(status="queued",attempts=0,lab_checks=0,repairs=state.get("repairs",0)+1,
                          fix=" ".join(traces),last_fix=head)
            save(job,**result)
            return
    if not gaps:
        result.update(status="waiting_authorization")
        note="自动脚本通过。仍待产品清单复核和真实 115 只读授权，未放行 NAS。"
    else:
        attempts=state.get("lab_checks",0)+1
        result.update(status="blocked_environment",lab_checks=attempts)
        if attempts<3:
            result["retry"]=int(time.time())+600*attempts
        note="验收未通过 "+", ".join(gaps)+"。"+("将限次复查。" if attempts<3 else "需检查实验环境。")
    save(job,**result)
    outbox.enqueue(f"lab/{head}/{result['status']}",f"PT115 · G6 第 {state['step']} 步 · {head[:8]}\n"+note)
