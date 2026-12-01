#!/usr/bin/env python3
"""Restart an idle, exact native assurance worker and replay a recorded receipt.

No core network process or policy is restarted. Requires no active bindings,
policy heads, pending native attempts or unresolved function tasks.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

REMOTE = r'''
import json,os,pathlib,select,signal,sqlite3,subprocess,sys,time,urllib.error,urllib.request
v=payload;state=pathlib.Path(v['deployment']['state']).resolve();release=pathlib.Path(v['deployment']['release']).resolve()
root=pathlib.Path.home()/'.work/r3-functions/assure'
assert state.parent==root/'instances' and release.parent==root/'releases'
url=v['deployment']['control_url']
def query(path,body=None):
 request=urllib.request.Request(url+path,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(request,timeout=15) as response:return json.load(response)
before=query('/healthz');assert before['worker_ref']==v['expected_worker_ref'],'Worker generation changed'
with sqlite3.connect(state/'records.sqlite') as db:
 for table in ('assure_heads','assure_bindings'):
  assert db.execute('SELECT count(*) FROM '+table).fetchone()[0]==0,'Worker still owns live state'
 assert db.execute("SELECT count(*) FROM native_attempts WHERE stage NOT IN ('withdrawn','rejected')").fetchone()[0]==0,'Native attempts remain unresolved'
 assert db.execute("SELECT count(*) FROM tasks WHERE result_ref IS NULL").fetchone()[0]==0,'Function tasks remain unresolved'
 record=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(before['worker_ref'],)).fetchone()[0])
worker=record['content'];pid=worker['pid'];proc=pathlib.Path('/proc',str(pid));pidfd=os.pidfd_open(pid)
try:
 assert proc.stat().st_uid==os.geteuid() and proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]==worker['process_start_ticks']
 entry=release/'scripts/cnf-assure-instance.py';arguments=proc.joinpath('cmdline').read_bytes().split(b'\0')
 assert arguments[1]==str(entry).encode() and str(state).encode() in arguments,'Unexpected owned process command'
 assert pathlib.Path(worker['entry']).resolve() in [release/path for path in (
  'services/cnf_functions/assure/assure_instance.py',
  'services/cnf_agent/runtime/assure_instance.py', 'services/cnf_agent/assure_instance.py')]
 signal.pidfd_send_signal(pidfd,signal.SIGTERM)
 assert select.select([pidfd],[],[],10)[0],'Worker did not exit'
finally:os.close(pidfd)
with (state/'stdout.log').open('ab') as out,(state/'stderr.log').open('ab') as err:
 process=subprocess.Popen([sys.executable,str(entry),'--state',str(state),'serve'],stdin=subprocess.DEVNULL,
   stdout=out,stderr=err,start_new_session=True,close_fds=True,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
deadline=time.monotonic()+35;after=None
while time.monotonic()<deadline:
 assert process.poll() is None,'Restarted worker exited; inspect retained log'
 try:
  after=query('/healthz');break
 except urllib.error.URLError:time.sleep(.15)
assert after and after['worker_ref']!=before['worker_ref'],'Worker generation did not change'
assert after['profile']==before['profile'] and after['backend_ref']==before['backend_ref'],'Profile/native generation changed'
replay=query('/invoke',v['pair']['request'])
assert replay==v['pair']['response'],'Restart changed the original function receipt'
result={'version':'r3-assure-restart-verification-v1','passed':True,'before':before,'after':after,
        'original_request_ref':v['pair']['request']['ref'],'identical_result_ref':replay['ref'],
        'native_policy_mutation_performed':False,'old_pid':pid,'new_pid':process.pid}
with (state/('restart-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True);parser.add_argument('--expected-worker-ref', required=True)
    parser.add_argument('--request-pair', type=Path, required=True);parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():raise ValueError('Use a new lifecycle evidence path')
    payload = {'deployment': json.loads(args.deployment.read_text()), 'expected_worker_ref': args.expected_worker_ref,
               'pair': json.loads(args.request_pair.read_text())}
    with ExperimentWindow():
        result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
            'free5gc-vm-1', 'python3', '-'], input='payload=' + repr(payload) + '\n' + REMOTE,
            text=True, encoding='utf-8', capture_output=True, timeout=90, check=False,
            **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
        if result.returncode:raise RuntimeError('Reconcile this exact worker; do not restart again blindly: ' + result.stderr[-3500:])
        value = json.loads(result.stdout)
        with args.out.open('x', encoding='utf-8') as stream:json.dump(value, stream, indent=2)
    print(json.dumps({'passed': value['passed'], 'profile_unchanged': True, 'original_receipt_unchanged': True,
                      'worker_ref': value['after']['worker_ref']}))


if __name__ == '__main__':main()
