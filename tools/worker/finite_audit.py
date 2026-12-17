"""有限任务只读复核。原退出窗口优先，迟到尾部仅按同一请求 ID 收敛。"""
import hashlib
import json
import re
import time

import channel
import gateway
import recovery


def require(ok):
    if not ok:
        raise channel.Halt('audit_gap')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_window(start, end):
    require(start[0] == end[0] and 0 <= start[1] <= end[1] <= start[1]+4_000_000)
    with (gateway.CPA/'logs/main.log').open('rb') as f:
        import os
        st = os.fstat(f.fileno())
        require(st.st_ino == start[0] and st.st_size >= end[1])
        f.seek(start[1])
        raw = f.read(end[1]-start[1])
    require(len(raw) == end[1]-start[1])
    return raw


def replay(job, entry, report, note, wait=time.sleep):
    log, result = job/'events.jsonl', job/'result.txt'
    require(entry['event']=='client_exit' and entry['provider']=='cpa' and
            entry['model']==gateway.MODEL and entry['exit']==0)
    require(digest(log)==entry['events_sha256'] and digest(result)==entry['result_sha256'])
    with log.open('rb') as stream:
        require(recovery.intact(stream, result))
    events = [json.loads(x) for x in log.read_bytes().splitlines()]
    started = [e['item']['id'] for e in events if e['type']=='item.started']
    done = [e['item']['id'] for e in events if e['type']=='item.completed']
    require(len(set(started))==len(started) and len(set(done))==len(done)
            and set(started)<=set(done))
    start, end = entry['window_start'], entry['window_end']
    raw = read_window(start, end)
    original = raw
    # 不将其他客户端的后续成功响应借给本轮。延迟窗口要求请求 ID 已有警告或半行证据。
    pending = set()
    for attempt in range(4):
        rows = raw.decode().splitlines()
        posts = [r for r in rows if re.search(r'POST\s+"/v1/responses"', r)]
        ids = {x[23:31] for x in posts}
        warnings = [x for x in rows if 'upstream execution failed' in x]
        missing = {x[23:31] for x in warnings}-ids
        if not attempt:
            pending = missing.copy()
            if raw and not raw.endswith(b'\n'):
                pending.add(rows[-1][23:31])
            initial = ids.copy()
        require(ids-initial <= pending)
        if posts and not missing and raw.endswith(b'\n'):
            break
        require(attempt<3 and time.time()-entry['at']<15)
        note('audit_probe', probe=('flush','inode_and_offset','bounded_tail')[attempt],
             size=len(raw), pending=len(missing))
        wait((0.3,1,3)[attempt])
        end = gateway.position()
        raw = read_window(start,end)
        require(raw.startswith(original))
    require(len(posts)==len(ids) and all(re.fullmatch('[a-f0-9]{8}', k) for k in ids))
    require(all(re.search(r'\] 200 \|', x) for x in posts))
    require(all(any(p[23:31]==w[23:31] for p in rows[i+1:] if p in posts)
                for i,w in enumerate(rows) if 'upstream execution failed' in w))
    issue = gateway.window_issue(rows,report)
    # 限离线编码回合。每条已知上游警告已在上方按原位置配对唯一终态 200。
    if issue and issue.reason in ('auth','overload','stream','upstream','limited') and entry.get('tree') and not entry.get('timed_out'):
        rejected=[x for x in warnings if '] 401 |' in x]
        temporary=[x for x in warnings if re.search(r'\] (?:408|429|502|503|504) \|',x)]
        other=[x for x in warnings if x not in rejected+temporary]
        require(all('invalidated' in x for x in rejected))
        require(all('provider=codex model='+gateway.MODEL+' ' in x for x in rejected+temporary))
        require(len({x[23:31] for x in warnings})==len(warnings))
        require(not other or recovery.transport([x for x in rows if x not in rejected+temporary])==len(other))
        report.update(upstream_401_then_200=len(rejected),transport_pairs=len(other),
                      transient_then_200=len(temporary),upstream_warning=issue.reason)
        issue=None
    report.update(window_digest=hashlib.sha256(raw).hexdigest(), verified_end=end)
    with log.open('rb') as stream:
        answer = gateway.checked_outcome(issue,stream,'',result,0,report)
    require(report.get('thread') and report['usage']['output_tokens']>0)
    return answer


def halted(d, state):
    return (state.get('hold') or state.get('manual_pause') or
            state['status'] in ('paused','finished','maintenance','blocked')
            or any((d/name).exists() for name in ('hold','pause','STOP','io/blocked')))


def ledger(d, state, limit):
    require(state['limit']==limit and 0<=state['used']<=limit)
    require(sorted(p.name for p in (d/'rounds').iterdir())==
            [f'{n:02}' for n in range(1,state['used']+1)])


def exit_record(d, state):
    entries = [json.loads(x) for x in (d/'channel.jsonl').read_text().splitlines()]
    items = [x for x in entries if x['used']==state['used'] and x['event'] in ('exec','client_exit')]
    require([x['event'] for x in items]==['exec','client_exit'])
    start, end = items
    require(start['stage']==end['stage']==state['stage'] and start['at']<=end['at']
            and list(end['window_start'])==list(state['window_start']))
    return end
