"""公共有限任务监护。与模型及内部监督进程分离，绝不重新调用扫描器。"""
import builtins
import dis
import types
import fcntl
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import finite_audit as audit
import channel
import recovery


def load(d):
    return json.loads((d/'state.json').read_text())


def inspect_exit(d, state, code):
    if audit.halted(d,state):
        return 'hold'
    if state.get('pid') and Path('/proc',str(state['pid'])).exists():
        return 'active'
    if state['status'] in ('checking','running','reconcile'):
        audit.exit_record(d,state)
        if (d/f"validation-{state['used']}").exists():
            return 'inflight'
        return 'reconcile'
    if state['status'] in ('cooldown','ready','repair') and code:
        return 'checkpoint'
    return 'unknown'


def checkpoint(d, **data):
    with (d/'guardian.jsonl').open('a') as f:
        print(json.dumps(dict(at=int(time.time()),**data)),file=f)
        f.flush()
        os.fsync(f.fileno())


def diagnose(d, state, code):
    decision = inspect_exit(d,state,code)
    if decision not in ('checkpoint','reconcile'):
        return decision
    cause = f"{state['status']}/{code}"
    previous = d/'guardian.jsonl'
    history = {}
    if previous.exists():
        for line in previous.read_text().splitlines():
            row = json.loads(line)
            if 'attempt' in row:
                history.setdefault(row['cause'],[]).append(row['attempt'])
    facts = {'status':state['status'], 'used':state['used'], 'stage':state['stage'],
             'adapter':audit.digest(d/'accept_stage.py') if (d/'accept_stage.py').exists() else None,
             'commit':state.get('commit')}
    if decision=='reconcile':
        e=audit.exit_record(d,state)
        job=d/'rounds'/f"{state['used']:02}"
        report={}
        audit.replay(job,e,report,lambda event,**kw:checkpoint(d,event=event,**kw))
        facts['window']=report['window_digest']
    if len(history.get(cause,[]))>=1 and (d/'accept_stage.py').exists():
        check_adapter(d)
        audit.ledger(d,state,json.loads((d/'task.json').read_text())['limit'])
    direction=recovery.plan(history,cause,json.dumps(facts,sort_keys=True).encode())
    if not direction:
        return 'exhausted'
    checkpoint(d,event=decision,cause=cause,attempt=history[cause][-1],
               direction=direction,**facts)
    return decision


def check_adapter(d):
    # 静态检查专项适配器，不在自检过程中运行任何业务入口。
    source=d/'accept_stage.py'
    module=compile(source.read_bytes(),str(source),'exec')
    declared={op.argval for op in dis.get_instructions(module)
              if op.opname in ('STORE_NAME','STORE_GLOBAL')}
    audit.require({'check_stage','readiness'}<=declared)
    def validate(code):
        for op in dis.get_instructions(code):
            if op.opname=='LOAD_GLOBAL':
                audit.require(op.argval in declared or hasattr(builtins,op.argval))
        for value in code.co_consts:
            if isinstance(value,types.CodeType):
                validate(value)
    validate(module)


def selftest(d):
    config=json.loads((d/'task.json').read_text())
    audit.ledger(d,load(d),config['limit'])
    for name in ('policy.txt','stages.txt','accept_stage.py','evidence.py','task.json'):
        audit.require((d/name).is_file() and not (d/name).is_symlink())
    check_adapter(d)
    with (d/'framework-tests.log').open('ab') as log:
        proc=sp.run([sys.executable,'-IB','-m','unittest','discover','-s','tests',
                     '-p','test_worker*.py'],cwd=HERE.parents[1],stdout=log,stderr=log,timeout=120)
    audit.require(proc.returncode==0 and (HERE.parents[1]/'tests/test_worker_finite.py').is_file())
    checkpoint(d,event='selftest',adapter=audit.digest(d/'accept_stage.py'),framework={f:audit.digest(HERE/f) for f in
               ['finite.py','guardian.py','finite_audit.py','recovery.py','progress.py','gateway.py']})


def supervise(d):
    with (d/'guardian.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if audit.halted(d,load(d)):
            return
        try:
            selftest(d)
            while not audit.halted(d,load(d)):
                proc=sp.Popen([sys.executable,'-IB',str(HERE/'finite.py')],cwd=d)
                checkpoint(d,event='spawn',pid=proc.pid,guardian=os.getpid())
                code=proc.wait()
                state=load(d)
                checkpoint(d,event='exit',code=code,used=state['used'],status=state['status'])
                result=diagnose(d,state,code)
                if result=='hold':
                    return
                if result not in ('checkpoint','reconcile'):
                    raise channel.Halt(result)
        except Exception as exc:
            checkpoint(d,event='safety_stop',reason=type(exc).__name__)
            if not audit.halted(d,load(d)):
                import finite
                finite.stop('独立诊断未能确认安全恢复，已保存审计现场 '+type(exc).__name__)


if __name__=='__main__':
    os.umask(0o077)
    audit.require(Path.cwd().parent==HERE.parents[1]/'runtime' and os.getuid()!=0)
    supervise(Path.cwd())
