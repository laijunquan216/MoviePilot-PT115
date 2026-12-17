import os,sys,json,time,subprocess as sp,fcntl,re,hashlib,signal
from pathlib import Path
D=Path.cwd()
cfg=json.loads((D/'task.json').read_text())
version=cfg['version']
W=D/'work'
R=D.parents[1]
sys.path.insert(0,str(R/'tools/worker'))
import channel,gateway,recovery,progress
sys.path.insert(0,str(D))
import evidence, accept_stage, finite_audit as auditlib
LIMIT=cfg['limit']
IDLE_LIMIT=cfg.get('idle_limit',3)
if type(IDLE_LIMIT) is not int or not 1<=IDLE_LIMIT<=3:raise ValueError('idle_limit')
PREVIOUS_RECORD=cfg.get('previous_record','state.json')
if PREVIOUS_RECORD not in ('state.json','completion.json'):raise ValueError('previous_record')
lock=open(D/'lock','a')
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
s=json.loads((D/'state.json').read_text())
def now():return int(time.time())
def save(**kw):
    s.update(kw,updated=now(),limit=LIMIT)
    tmp=D/'state.tmp'
    with tmp.open('w') as f:
        json.dump(s,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
    tmp.replace(D/'state.json')
    fd=os.open(D,os.O_RDONLY);os.fsync(fd);os.close(fd)
def record(event,**kw):
    with (D/'channel.jsonl').open('a') as f:
        print(json.dumps(dict(event=event,stage=s['stage'],used=s['used'],at=now(),**kw)),file=f)
        f.flush();os.fsync(f.fileno())
import runpy
stages=(D/'stages.txt').read_text().splitlines()
def phase():
    return str(s['stage'])
def notify(text):
    try:
        n=runpy.run_path(str(R/'tools/lab/notify.py'))
        n['STAGES']['finite']=version+' '+cfg['title']
        n['EVENTS']['finite']=text
        return n['main'](['finite','finite']) is None
    except Exception:return False
def stop(reason,finished=False):
    save(status='finished' if finished else 'paused',reason=reason,pid=None)
    stats=(D/'business.txt').read_text() if (D/'business.txt').exists() else '51条尚未完成验收'
    save(final_notice=notify(f"{reason}。{stats}。本次使用 {s['used']}/{LIMIT} 轮，已停止。"))
    raise SystemExit
def git(*a):
    return sp.check_output(['git',*a],cwd=W,timeout=90).decode().strip()
def reserve():
    marks=sorted(int(p.name) for p in (D/'rounds').iterdir())
    if marks!=list(range(1,len(marks)+1)) or s['used']!=len(marks):stop('轮次账本异常')
    if s['idle']>=IDLE_LIMIT:stop(f'连续{IDLE_LIMIT}轮没有实质进展')
    if len(marks)>=LIMIT:stop('已达轮次上限')
    path=D/'rounds'/f'{len(marks)+1:02}'
    path.mkdir()
    fd=os.open(path.parent,os.O_RDONLY);os.fsync(fd);os.close(fd)
    save(used=len(marks)+1,status='running',pid=None,reason='')
    return path
def signature():
    h=hashlib.sha256()
    for folder in ['plugins.v3','tests']:
        for p in sorted((W/folder).rglob('*')):
            if not p.is_symlink() and p.is_file() and p.suffix in ('.py','.vue','.ts','.js','.css') and 'dist' not in p.parts:
                h.update(str(p.relative_to(W)).encode());h.update(p.read_bytes())
    return h.digest()
def preflight():
    old=json.loads(next((R/'runtime/worker').glob('*g6auto/state.json')).read_text())
    if old['status']!='blocked' or old['hold']!='manual-approval' or json.loads((D.parent/'p1/state.json').read_text())['status']!='finished':stop('旧任务锁变化')
    if git('branch','--show-current')!=cfg['branch']:stop('分支异常')
    if json.loads((D.parent/cfg['previous']/PREVIOUS_RECORD).read_text())['status']!='finished':stop('上一阶段状态变化')
    if not git('merge-base','HEAD',cfg['baseline'])==cfg['baseline']:stop('基线异常')
    auditlib.ledger(D,s,LIMIT)
    if auditlib.halted(D,json.loads((D/'state.json').read_text())):raise SystemExit
def execute():
    preflight()
    route=channel.approved()
    if route.provider!='cpa' or route.model!=gateway.MODEL:stop('通道不符')
    i=s['stage']
    prompt=recovery.RULES+(D/'policy.txt').read_text()+f"本轮只执行以下阶段，已用{s['used']}轮，上次摘要："+s['last']+'\n'+stages[i-1]
    before=signature()
    prior=git('rev-parse','HEAD')
    job=reserve()
    record('policy_loaded',phase=phase(),digest=hashlib.sha256(prompt.encode()).hexdigest(),policy='mp-first')
    save(prior=prior,pre_signature=before.hex())
    result=job/'result.txt'
    args,env=gateway.setup(job,route,result)
    args[1:1]=['-a','never','-c','features.multi_agent=false']
    audit=dict(provider=route.provider,model=route.model)
    start=gateway.position()
    save(window_start=start)
    with (job/'events.jsonl').open('xb+') as log,(job/'stderr').open('xb+') as err:
        proc=sp.Popen(args,cwd=W,env=env,stdin=sp.PIPE,stdout=log,stderr=err,start_new_session=True,preexec_fn=gateway.restrict_client)
        save(pid=proc.pid,**audit)
        record('exec',pid=proc.pid,**audit)
        timed_out=False
        try:
            proc.stdin.write(prompt.encode());proc.stdin.close()
            begin=now()
            while proc.poll() is None:
                if now()-begin>5400:timed_out=True;break
                if s.get('resume_pending') and log.tell()>0:
                    with (job/'events.jsonl').open() as f:
                        if any(command_event(x) for x in f):
                            check={}
                            issue=gateway.observe(start,check)
                            if check.get('window_posts') and not timed_out and (not issue or check.get('transport_pairs') or check.get('quota_http_recovered')):
                                save(resumed=now(),resume_posts=check['window_posts'],resume_pending=False)
                                record('execution_observed',pid=proc.pid,posts=check['window_posts'])
                                notice=(D/'recovery-notice.txt').read_text() if (D/'recovery-notice.txt').exists() else version
                                save(resume_notice=notify(notice+f"后台已启动，监督 PID {os.getpid()}，模型 PID {proc.pid}，CPA 已响应且模型已执行命令。第{s['used']}/{LIMIT}轮，剩余{LIMIT-s['used']}轮。"))
                time.sleep(3)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid,signal.SIGTERM)
                try:proc.wait(timeout=12)
                except sp.TimeoutExpired:os.killpg(proc.pid,signal.SIGKILL);proc.wait()
        os.fsync(log.fileno());os.fsync(err.fileno())
        log.seek(0);err.seek(0)
        audit.update(window_start=start,window_end=gateway.position(),exit=proc.returncode,
                     events_sha256=hashlib.file_digest(log,'sha256').hexdigest(),
                     result_sha256=hashlib.sha256(result.read_bytes()).hexdigest() if result.exists() else None)
        audit.update(tree=signature().hex(),timed_out=timed_out)
        record('client_exit',**audit)
        log.seek(0)
        try:
            if timed_out:
                record('timeout_checkpoint',exit=proc.returncode)
                raise channel.Halt('stream')
            if proc.returncode:
                gateway.outcome(start,log,err.read().decode(errors='replace'),result,proc.returncode,audit)
                raise channel.Halt('stream')
            if not result.exists() or result.read_text().splitlines()[:1] not in (['PT115_NEXT'],['PT115_DONE']):
                gateway.outcome(start,log,err.read().decode(errors='replace'),result,0,audit)
            auditlib.replay(job,auditlib.exit_record(D,s),audit,record)
        except channel.Halt as e:
            record('client_failure',reason=e.reason,**audit)
            raise
        record('returned',**audit)
    finish(job,i,before!=signature())

def finish(job,i,changed):
    preflight()
    raw=(job/'result.txt').read_text()
    if git('rev-parse','HEAD')!=s['prior']:stop('未授权提交，暂停核对')
    if any(not line[3:].startswith(('plugins.v3/','tests/','docs/','package.v3.json'))
           for line in sp.check_output(['git','status','--porcelain','--untracked-files=all'],cwd=W,text=True).splitlines()):stop('工作树范围异常')
    for folder in ('plugins.v3','tests','docs'):
        if any(p.is_symlink() for p in (W/folder).rglob('*')):stop('发现符号链接')
    git('add','--','plugins.v3','tests','docs','package.v3.json')
    if git('diff','--cached','--name-only'):
        git('-c','user.name=PT115 Local','-c','user.email=pt115@localhost','commit','-qm',f'{version} 阶段{i} 第{s["used"]}轮')
    save(commit=git('rev-parse','HEAD'),status='checking',pid=None,last=raw[:1500])
    dispatch(job,i,raw.splitlines()[0],changed)

def dispatch(job,i,marker,changed):
    ready=accept_stage.readiness(W,i)
    action=progress.action(i,marker,changed,ready)
    if changed and not ready:action='partial'
    record('dispatch',action=action,marker=marker,changed=changed)
    if action=='idle':
        save(idle=s['idle']+1,status='ready',last='未检测到业务或验收入口变更。请直接解决上一轮阻塞，禁止只修改文档。')
        return
    accept_stage.check_stage(sys.modules[__name__],job,i,partial=action=='partial')

def assess(job):
    if s.get('assessed')==s['used']:return s.get('gained',[])
    facts=evidence.facts(s['used'])
    tested=set(s.get('fixed_cases',[]))
    fixed=set(evidence.differential(s['prior'],job)) if s.get('prior') else set()
    facts['baseline_fixed']=len(tested|fixed)
    high,gains,idle=progress.assess(s.get('high',{}),facts,s['idle'])
    record('progress_review',facts=facts,gained=gains,verified_fixes=sorted(fixed-tested),idle=idle)
    save(assessed=s['used'],fixed_cases=sorted(tested|fixed),high=high,gained=gains,idle=idle)
    return gains

def command_event(line):
    try:e=json.loads(line)
    except ValueError:return False
    item=e.get('item') or {}
    return e.get('type')=='item.completed' and item.get('type')=='command_execution' and item.get('exit_code')==0

def repair(cause,detail):
    if s['status']=='checking':assess(D/'rounds'/f'{s["used"]:02}')
    history=s.get('repairs',{})
    direction=recovery.plan(history,cause,detail)
    save(repairs=history,status='repair',reason=cause,pid=None,idle=s['idle'] if s.get('assessed')==s['used'] else s['idle']+1)
    record('repair_checkpoint',cause=cause,direction=direction)
    if direction:
        save(last=f'{cause}。{direction}，先查 ../lab-result.txt，禁止重复已失败做法。')
    else:
        blocked=sorted(set(s.get('blocked',[])+[s['stage']]))
        save(blocked=blocked)
        if s['stage']<len(stages):
            save(stage=s['stage']+1,last='前阶段阻塞，只继续独立模块，禁止声明通过或交付。')
        else:stop('独立模块已处理，仍有未通过的验收 '+cause)


def reconcile():
    preflight()
    job=D/'rounds'/f'{s["used"]:02}'
    e=auditlib.exit_record(D,s)
    if s.get('pid') and Path('/proc',str(s['pid'])).exists():stop('仍有在途模型进程')
    if (D/f'validation-{s["used"]}').exists():stop('在途验收证据待核对，禁止覆盖')
    report={}
    auditlib.replay(job,e,report,record)
    if signature().hex()!=e.get('tree',s.get('legacy_tree')):stop('工作树与退出检查点不一致')
    if s['status']=='checking':
        if git('status','--porcelain') or git('rev-parse','HEAD')!=s.get('commit'):stop('在途提交不一致')
        record('audit_reconciled',**report)
        dispatch(job,s['stage'],(job/'result.txt').read_text().splitlines()[0],
                 bool(git('diff','--name-only',s['prior'],'HEAD','--','plugins.v3','tests')))
    else:
        record('audit_reconciled',**report)
        finish(job,s['stage'],signature().hex()!=s.get('pre_signature'))

def main():
    if auditlib.halted(D,s):return
    auditlib.ledger(D,s,LIMIT)
    save(supervisor=os.getpid())
    if s['status'] in ('running','checking','reconcile'):
        try:reconcile()
        except (channel.Halt,ValueError,OSError,KeyError):stop('原始证据无法独立闭合，安全暂停')
    while True:
        preflight()
        if s['used']>=LIMIT:stop('已达原任务轮次上限')
        if s['idle']>=IDLE_LIMIT:stop(f'连续{IDLE_LIMIT}轮独立审核未发现新增可验证业务进展')
        if s.get('due',0)>now():time.sleep(s['due']-now())
        try:execute()
        except channel.Halt as e:
            if e.reason=='audit_gap':
                record('audit_checkpoint',reason=e.reason)
                raise SystemExit(75)
            if e.reason in ('marker','blocked_task') and s.get('pid'):
                repair(e.reason,signature())
                continue
            if e.reason not in ('limited','stream','overload','upstream'):stop('通道或任务停止 '+e.reason)
            save(status='cooldown',pid=None,idle=s['idle']+1,due=now()+max(e.delay,1800 if e.reason=='limited' else 180),reason=e.reason,last='上轮通道中断，先复核原工作树和已有成果，只继续未完成部分。')

if __name__=='__main__':main()
