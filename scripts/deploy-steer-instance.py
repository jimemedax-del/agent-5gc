#!/usr/bin/env python3
"""Deploy the owned steering worker or its temporary core/edge HTTP test endpoints."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

FILES = [
    'services/cnf_functions/__init__.py',
    'services/cnf_functions/common/__init__.py',
    'services/cnf_functions/common/function_host.py',
    'services/cnf_functions/common/function_instance.py',
    'services/cnf_functions/common/function_json.py',
    'services/cnf_functions/common/function_mutations.py',
    'services/cnf_functions/common/http_traffic_candidate.py',
    'services/cnf_functions/common/sources.py',
    'services/cnf_functions/common/traffic_capture.py',
    'services/cnf_functions/steer/__init__.py',
    'services/cnf_functions/steer/http_steering.py',
    'services/cnf_functions/steer/steer_function.py',
    'services/cnf_functions/steer/steer_instance.py',
    'services/cnf_functions/steer/steer_profile.py',
]
FILES += ['scripts/cnf-steer-instance.py', 'scripts/serve-http-endpoint.py', 'infra/functions/http-steering.json']
ROLES = {'gateway': ('free5gc-vm-1', '192.168.244.128', 8777, None),
         'core-target': ('free5gc-vm-1', '192.168.244.128', 18781, 'core'),
         'edge-target': ('free5gc-vm-3', '192.168.244.130', 18782, 'edge')}
STOP = r'''
import json,os,pathlib,select,signal,sqlite3,sys,time,urllib.request
v=payload
root=pathlib.Path.home()/'.work/r3-functions/steer'
state=root/'instances'/v['instance_id']
url=('http://127.0.0.1:'+str(v['port'])+'/healthz') if v['role']=='gateway' else ('http://'+v['address']+':'+str(v['port'])+'/descriptor')
with urllib.request.urlopen(url,timeout=4) as response:actual=json.load(response)
runtime=actual['instance']['runtime_bindings'][0] if v['role']=='gateway' else actual['target']['content']['endpoint']['runtime_bindings'][0]
ref=runtime['worker_ref']
assert ref==v['expected_worker_ref'],'Worker generation changed; nothing stopped'
with sqlite3.connect(state/'records.sqlite') as db:
 if v['role']=='gateway':
  assert db.execute('SELECT count(*) FROM steering_routes').fetchone()[0]==0,'Gateway still has active routes'
  assert db.execute("SELECT count(*) FROM tasks WHERE status='running'").fetchone()[0]==0,'Gateway has unresolved tasks'
 record=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(ref,)).fetchone()[0])
worker=record['content'];pid=worker['pid'];proc=pathlib.Path('/proc')/str(pid)
pidfd=os.pidfd_open(pid)
try:
 assert proc.stat().st_uid==os.geteuid(),'Different process owner'
 assert proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]==worker['process_start_ticks'],'PID was reused'
 entry=pathlib.Path(worker['entry']).resolve();entry.relative_to(root/'releases')
 assert entry.name==('steer_instance.py' if v['role']=='gateway' else 'serve-http-endpoint.py'),'Wrong worker entry'
 arguments=proc.joinpath('cmdline').read_bytes().split(b'\0')
 expected=entry.parents[2]/'scripts/cnf-steer-instance.py' if v['role']=='gateway' else entry
 assert len(arguments)>1 and arguments[1]==str(expected).encode() and str(state).encode() in arguments,'Wrong command/state'
 signal.pidfd_send_signal(pidfd,signal.SIGTERM)
 assert select.select([pidfd],[],[],8)[0],'Worker did not exit'
finally:os.close(pidfd)
value={'instance_id':v['instance_id'],'role':v['role'],'worker_ref':ref,'pid':pid,'state':'stopped','evidence_retained':True}
with (state/('stop-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(value,f)
print(json.dumps(value))
'''
TARGET_DEPENDENCIES = r'''
import json,pathlib,sqlite3
root=pathlib.Path.home()/'.work/r3-functions/steer/instances'
for config in root.glob('*/instance.json'):
 descriptor=json.loads(config.read_text())
 assert descriptor['version']=='r3-http-steer-instance-v1','Unknown ingress dependency'
 with sqlite3.connect(config.parent/'records.sqlite') as db:
  for (ref,) in db.execute('SELECT route_ref FROM steering_routes'):
   route=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(ref,)).fetchone()[0])
   assert route['endpoint']['generation_ref']!=worker_ref,'An ingress still routes to this target'
print('owned-ingress-dependencies-clear')
'''
INSTALL = r'''
import base64,hashlib,io,json,os,pathlib,subprocess,sys,time,urllib.request,zipfile
os.umask(0o077)
v=payload
root=pathlib.Path.home()/'.work/r3-functions/steer'
release=root/'releases'/v['release_id'];state=root/'instances'/v['instance_id']
raw=base64.b64decode(v['archive'],validate=True)
assert hashlib.sha256(raw).hexdigest()==v['release_id']
with zipfile.ZipFile(io.BytesIO(raw)) as archive:
 for item in archive.infolist():
  p=pathlib.PurePosixPath(item.filename)
  assert not p.is_absolute() and '..' not in p.parts and not item.is_dir()
  target=release.joinpath(*p.parts);body=archive.read(item)
  if target.exists():assert target.read_bytes()==body,'Immutable release differs'
  else:
   target.parent.mkdir(parents=True,exist_ok=True)
   with target.open('xb') as f:f.write(body)
state.mkdir(parents=True,exist_ok=True)
if v['role']=='gateway':
 entry=release/'scripts/cnf-steer-instance.py'
 if not (state/'instance.json').exists():
  subprocess.run([sys.executable,str(entry),'--state',str(state),'init','--instance-id',v['instance_id'],
      '--settings',str(release/'infra/functions/http-steering.json')],check=True,capture_output=True,timeout=20)
 else:subprocess.run([sys.executable,str(entry),'--state',str(state),'profiles'],check=True,capture_output=True,timeout=20)
 command=[sys.executable,str(entry),'--state',str(state),'serve']
 url='http://127.0.0.1:'+str(v['port'])+'/healthz'
else:
 entry=release/'scripts/serve-http-endpoint.py'
 command=[sys.executable,str(entry),'--state',str(state),'--address',v['address'],'--port',str(v['port']),'--location',v['location']]
 url='http://'+v['address']+':'+str(v['port'])+'/descriptor'
def query():
 try:
  with urllib.request.urlopen(url,timeout=3) as r:return json.load(r)
 except OSError:return None
actual=query()
if actual is not None:
 if v['role']=='gateway':assert actual['instance']['instance_id']==v['instance_id'],'Port belongs to another gateway'
 else:assert (state/'endpoint.json').exists() and json.loads((state/'endpoint.json').read_text())==actual,'Target port belongs to another process'
else:
 with (state/'stdout.log').open('ab') as out,(state/'stderr.log').open('ab') as err:
  p=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=out,stderr=err,start_new_session=True,close_fds=True,
      env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
 deadline=time.monotonic()+15
 while time.monotonic()<deadline:
  if p.poll() is not None:raise RuntimeError('Owned worker exited; inspect its dedicated log')
  actual=query()
  if actual is not None:break
  time.sleep(.1)
 assert actual is not None,'Instance did not become ready'
result={'role':v['role'],'instance_id':v['instance_id'],'release_id':v['release_id'],'release':str(release),
        'state':str(state),'address':v['address'],'port':v['port'],'health':actual}
with (state/('deployment-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role', choices=ROLES, required=True)
    parser.add_argument('--action', choices=['deploy', 'stop'], default='deploy')
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--expected-worker-ref')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    import re
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}', args.instance_id) or args.out.exists():
        raise ValueError('Use a valid distinct instance ID and a new evidence path')
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(FILES):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0));entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, (ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    raw = stream.getvalue();release = hashlib.sha256(raw).hexdigest()
    host, address, port, location = ROLES[args.role]
    payload = {'role': args.role, 'instance_id': args.instance_id, 'address': address, 'port': port,
               'location': location, 'release_id': release, 'archive': base64.b64encode(raw).decode()}
    if args.action == 'stop' and not args.expected_worker_ref:
        raise ValueError('Stop requires the exact previously observed worker generation')
    payload['expected_worker_ref'] = args.expected_worker_ref
    source = 'payload=' + repr(payload) + '\n' + (STOP if args.action == 'stop' else INSTALL)
    with ExperimentWindow() as window:
        flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        if args.action == 'stop' and args.role != 'gateway':
            checked = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                'free5gc-vm-1', 'python3', '-'], input='worker_ref=' + repr(args.expected_worker_ref) + '\n' + TARGET_DEPENDENCIES,
                text=True, encoding='utf-8', capture_output=True, timeout=25, **flags)
            if checked.returncode or checked.stdout.strip() != 'owned-ingress-dependencies-clear':
                raise RuntimeError('Target dependencies are not clear: ' + checked.stderr[-1000:])
        result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
            '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2', host, 'python3', '-'],
            input=source, text=True, encoding='utf-8', capture_output=True, timeout=70, **flags)
        if result.returncode:
            raise RuntimeError('Function deployment failed: ' + result.stderr[-2000:])
        value = json.loads(result.stdout)
        value['shared_window'] = window.evidence
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'action': args.action, 'role': args.role, 'instance_id': args.instance_id,
                      'release_id': release if args.action == 'deploy' else None, 'state': value.get('state', 'ready')}))


if __name__ == '__main__':
    main()
