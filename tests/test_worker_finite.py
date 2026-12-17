"""公共监督器故障注入。只用本地假日志和临时目录。"""
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'tools/worker'),*sys.path]):
    import guardian
    import finite_audit as audit
    import progress
    import gateway
    import channel

PREFIX='[2026-12-17 03:00:00] [abcd1234] '
POST=PREFIX+'[info ] 200 | POST "/v1/responses"\n'
WARN=PREFIX+'[warn ] upstream execution failed: utls: TLS handshake: EOF\n'


class Finite(unittest.TestCase):
    def setUp(self):
        self.d=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(gateway,'CPA',self.d))
        self.job=self.d/'rounds/01'
        self.job.mkdir(parents=True)
        self.log=self.d/'logs/main.log'
        self.log.parent.mkdir()
        self.log.touch()
        self.start=gateway.position()
        self.state=dict(limit=30,used=1,stage=1,window_start=list(self.start),status='running')
        self.result=self.job/'result.txt'
        self.result.write_text('PT115_DONE')
        self.events=self.job/'events.jsonl'
        self.events.write_text(''.join(json.dumps(e)+'\n' for e in [
            dict(type='thread.started',thread_id='a'*36),dict(type='turn.started'),
            dict(type='item.completed',item=dict(type='agent_message',id='m',text='PT115_DONE')),
            dict(type='turn.completed',usage=dict(output_tokens=9))]))
        self.rows(POST)

    def rows(self, text):
        self.log.write_text(text)
        self.e=dict(event='client_exit',stage=1,used=1,exit=0,at=int(time.time()),
                    provider='cpa',model=gateway.MODEL,window_start=list(self.start),
                    window_end=gateway.position(),events_sha256=audit.digest(self.events),
                    result_sha256=audit.digest(self.result))
        (self.d/'channel.jsonl').write_text(json.dumps(dict(self.e,event='exec'))+'\n'+json.dumps(self.e)+'\n')

    def check(self,wait=lambda _:None):
        return audit.replay(self.job,self.e,{},lambda *a,**k:None,wait)

    def test_normal(self):
        self.assertEqual(self.check(),0)

    def test_mixed_tls_and_protocol(self):
        other=(WARN+POST).replace('abcd1234','aaaaaaaa').replace('utls: TLS handshake: EOF',
            'stream error: stream ID 1; PROTOCOL_ERROR; received from peer')
        self.rows(WARN+POST+other)
        self.assertEqual(self.check(),0)

    def test_intermediate_401_only_with_complete_response(self):
        warning=PREFIX+'[warn ] 401 | upstream execution failed: provider=codex model='+gateway.MODEL+' invalidated\n'
        def prepare(text):
            self.rows(text)
            self.e.update(tree='a'*64,timed_out=False)
        prepare(warning+POST+(WARN+POST).replace('abcd1234','bbbbbbbb'))
        self.assertEqual(self.check(),0)
        for text in [POST+warning,warning+POST.replace('200 |','401 |'),
                     warning.replace('invalidated','unknown')+POST,warning+POST.replace('abcd1234','eeeeeeee')]:
            prepare(text)
            with self.assertRaises(channel.Halt):
                self.check()
        self.state['window_start']=tuple(self.start)
        self.assertEqual(audit.exit_record(self.d,self.state)['window_start'],list(self.start))

    def test_delayed_log(self):
        self.rows(WARN)
        self.assertEqual(self.check(lambda _:self.log.write_text(WARN+POST)),0)

    def test_temporary_gap(self):
        self.rows(POST[:-3])
        self.assertEqual(self.check(lambda _:self.log.write_text(POST)),0)

    def test_corrupt_gap(self):
        for text in ['',WARN,POST+WARN,WARN+POST.replace('200 |','401 |'),WARN+POST+POST]:
            self.rows(text)
            with self.assertRaises(channel.Halt):
                self.check()
        self.rows(POST)
        self.events.write_text('{}')
        with self.assertRaises(channel.Halt):
            self.check()

    def test_missing_marker(self):
        self.result.write_text('finished')
        self.rows(POST)
        with self.assertRaises(channel.Halt):
            self.check()
        with self.assertRaisesRegex(channel.Halt,'marker'):
            channel.outcome(io.BytesIO(self.events.read_bytes()),'',self.result,0,{})

    def test_timeout(self):
        self.e['exit']=-15
        with self.assertRaises(channel.Halt):
            self.check()
        self.assertEqual(channel.failure('timeout').reason,'stream')

    def test_overload(self):
        self.assertEqual(channel.failure('503 overloaded retry-after: 381').delay,381)
        self.assertEqual(channel.failure('503').reason,'overload')

    def test_supervisor_exit(self):
        code=sp.call([sys.executable,'-c','import os;os._exit(75)'])
        self.assertEqual(guardian.diagnose(self.d,self.state,code),'reconcile')
        guardian.checkpoint(self.d,event='another_diagnosis')
        with (self.d/'channel.jsonl').open('a') as log:
            print(json.dumps(dict(event='dispatch',used=1)),file=log)
        self.assertEqual(guardian.diagnose(self.d,self.state,code),'exhausted')
        (self.d/'channel.jsonl').write_text('')
        with self.assertRaises(channel.Halt):
            guardian.diagnose(self.d,self.state,code)

    def test_unfinished_progress(self):
        self.assertEqual(progress.action(3,'PT115_NEXT',True,True),'verify')
        self.assertEqual(progress.assess({},dict(baseline_fixed=1),2)[2],0)

    def test_three_idle(self):
        n=0
        for _ in range(3):
            _,_,n=progress.assess(dict(build=1),dict(build=1),n)
        self.assertEqual(n,3)

    def test_pause(self):
        (self.d/'hold').touch()
        self.assertEqual(guardian.diagnose(self.d,self.state,75),'hold')
        (self.d/'hold').unlink()
        self.state['status']='paused'
        self.assertEqual(guardian.diagnose(self.d,self.state,75),'hold')

    def test_new_task_inherits(self):
        for name in ('new','another'):
            target=self.d/name
            target.mkdir()
            (target/'rounds').mkdir()
            audit.ledger(target,dict(limit=12,used=0),12)
            (target/'task.json').write_text('{"limit":12}')
            (target/'state.json').write_text('{"limit":12,"used":0}')
            for f in ('policy.txt','stages.txt','evidence.py'):
                (target/f).touch()
            adapter=target/'accept_stage.py'
            adapter.write_text('def readiness():return True\ndef check_stage():return hashlib.sha256()')
            with self.assertRaises(channel.Halt):
                guardian.selftest(target)
            adapter.write_text('import hashlib\n'+adapter.read_text())
            with patch.object(guardian.sp,'run',return_value=sp.CompletedProcess([],0)) as run:
                guardian.selftest(target)
                self.assertIn('test_worker*.py',run.call_args.args[0])
            self.assertEqual(json.loads((target/'guardian.jsonl').read_text())['framework']['recovery.py'],
                             audit.digest(guardian.HERE/'recovery.py'))
            self.rows(WARN+POST)
            self.assertEqual(self.check(),0)
