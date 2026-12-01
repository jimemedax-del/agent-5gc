#!/usr/bin/env python3
"""Query/restart/stop an exact owned video worker after dependency checks."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

DEPENDENCIES = r'''
import json,pathlib,sqlite3
root=pathlib.Path.home()/'.work/r3-functions/steer/instances'
for path in root.glob('*/instance.json'):
 with sqlite3.connect(path.parent/'records.sqlite') as db:
  for (ref,) in db.execute('SELECT route_ref FROM steering_routes'):
   route=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(ref,)).fetchone()[0])
   assert route['endpoint']['generation_ref']!=payload['generation_ref'],'An ingress still targets this worker'
print(json.dumps({'owned_ingress_dependencies_absent':True}))
'''
ACTION = r'''
import json,os,pathlib,sqlite3,subprocess,time,urllib.request
v=payload;deployment=v['deployment'];state=pathlib.Path(deployment['state'])
root=pathlib.Path.home()/'.work/r3-functions/video/instances'
assert state.resolve().parent==root.resolve() and state.name==deployment['instance_id'],'Unexpected owned instance path'
unit=deployment['unit'];assert unit==deployment['instance_id']+'.service'
url='http://127.0.0.1:'+str(deployment['control_port'])+'/healthz'
def health():
 with urllib.request.urlopen(url,timeout=4) as response:return json.load(response)
before=health();assert before['generation_ref']==v['generation_ref'],'Worker generation changed before lifecycle action'
assert before['instance']['instance_id']==deployment['instance_id']
if v['action']=='status':print(json.dumps({'state':'ready','health':before}));raise SystemExit(0)
with sqlite3.connect(state/'records.sqlite') as db:
 assert db.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]==0,'Unresolved video task'
 assert db.execute('SELECT COUNT(*) FROM video_access').fetchone()[0]==0,'Live output access bindings remain'
 record=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(v['generation_ref'],)).fetchone()[0])['content']
pid=record['pid'];proc=pathlib.Path('/proc')/str(pid)
assert proc.stat().st_uid==os.geteuid() and proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]==record['process_start_ticks'],'Worker PID identity drift'
mainpid=int(subprocess.check_output(['systemctl','--user','show',unit,'--property=MainPID','--value'],text=True))
assert mainpid==pid,'User unit belongs to another process'
args=proc.joinpath('cmdline').read_bytes().split(b'\0')
assert len(args)>1 and args[1]==str(pathlib.Path(deployment['release'])/'scripts/cnf-video-instance.py').encode() and str(state).encode() in args,'Unexpected worker command/state'
subprocess.run(['systemctl','--user',v['action'],unit],check=True,capture_output=True,timeout=20)
result={'action':v['action'],'instance_id':deployment['instance_id'],'before_generation_ref':v['generation_ref'],'source_and_artifacts_retained':True}
if v['action']=='restart':
 deadline=time.monotonic()+20;after=None
 while time.monotonic()<deadline:
  try:
   after=health()
   if after['generation_ref']!=v['generation_ref'] and after['instance']['state']=='ready':break
  except OSError:pass
  time.sleep(.1)
 assert after and after['generation_ref']!=v['generation_ref'] and after['profile']==before['profile'],'Restart identity/profile check failed'
 result['health']=after;result['state']='ready'
 if v.get('request') is not None:
  body=json.dumps(v['request']).encode()
  req=urllib.request.Request(url.rsplit('/',1)[0]+'/invoke',data=body,headers={'Content-Type':'application/json'})
  with urllib.request.urlopen(req,timeout=10) as response:replay=json.load(response)
  assert replay==v['receipt'],'Original immutable receipt changed during restart'
  result['original_receipt_identical']=True;result['original_receipt_ref']=replay['ref']
else:
 active=subprocess.run(['systemctl','--user','is-active',unit],capture_output=True,text=True,timeout=10)
 assert active.returncode!=0,'Worker remains active';result['state']='stopped'
with (state/('lifecycle-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
'''


def remote(host, source, payload):
    p = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
        '-o', 'ServerAliveCountMax=2', host, 'python3', '-'], input='payload=' + repr(payload) + '\n' + source,
        text=True, encoding='utf-8', capture_output=True, timeout=65,
        **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if p.returncode:
        raise RuntimeError('Reconcile the original lifecycle action: ' + p.stderr[-2000:])
    return json.loads(p.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('--action', choices=['status', 'restart', 'stop'], required=True)
    parser.add_argument('--expected-generation', required=True)
    parser.add_argument('--completed-task', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError('Preserve the original lifecycle evidence')
    payload = {'deployment': json.loads(args.deployment.read_text(encoding='utf-8')), 'action': args.action,
               'generation_ref': args.expected_generation}
    if args.completed_task:
        value = json.loads(args.completed_task.read_text(encoding='utf-8'))
        payload.update(request=value['request'], receipt=value['receipt'])
    with ExperimentWindow() as window:
        if args.action != 'status':
            payload['dependencies'] = remote('free5gc-vm-1', DEPENDENCIES, payload)
        result = remote('free5gc-vm-3', ACTION, payload)
        result['shared_window'] = window.evidence
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:json.dump(result, stream, indent=2)
    print(json.dumps({'action': args.action, 'instance_id': payload['deployment']['instance_id'],
                      'state': result['state'], 'receipt_identical': result.get('original_receipt_identical')}))


if __name__ == '__main__':
    main()
