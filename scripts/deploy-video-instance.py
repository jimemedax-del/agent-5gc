#!/usr/bin/env python3
"""Deploy an owned, cgroup-bounded VM3 video worker without changing core Pods."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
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
    'services/cnf_functions/common/function_measurements.py',
    'services/cnf_functions/common/function_mutations.py',
    'services/cnf_functions/common/function_resources.py',
    'services/cnf_functions/common/sources.py',
    'services/cnf_functions/common/traffic_capture.py',
    'services/cnf_functions/video/__init__.py',
    'services/cnf_functions/video/media_tools.py',
    'services/cnf_functions/video/video_function.py',
    'services/cnf_functions/video/video_instance.py',
    'services/cnf_functions/video/video_profile.py',
]
FILES += ['scripts/cnf-video-instance.py', 'infra/functions/video-processing.json']
NODE = r'''
import json,os,pathlib,subprocess,time
os.environ.setdefault('KUBECONFIG',str(pathlib.Path.home()/'.kube/config'))
nodes=json.loads(subprocess.check_output(['kubectl','get','nodes','-o','json']))['items']
selected=[n for n in nodes if any(a['type']=='InternalIP' and a['address']=='192.168.244.130' for a in n['status']['addresses'])]
assert len(selected)==1,'Video host node mapping is ambiguous'
n=selected[0]
print(json.dumps({'machine_id':n['status']['nodeInfo']['machineID'],
 'node_binding':{'name':n['metadata']['name'],'uid':n['metadata']['uid']},
 'node_resource_version':n['metadata']['resourceVersion'],'observed_unix':time.time()}))
'''
INSTALL = r'''
import base64,hashlib,io,json,pathlib,subprocess,sys,time,urllib.request,zipfile
v=payload
root=pathlib.Path.home()/'.work/r3-functions/video';release=root/'releases'/v['release_id']
state=root/'instances'/v['instance_id'];state.mkdir(parents=True,exist_ok=True)
assert pathlib.Path('/etc/machine-id').read_text().strip()==v['placement']['machine_id'],'Host/node identity mismatch'
raw=base64.b64decode(v['archive'],validate=True)
assert hashlib.sha256(raw).hexdigest()==v['release_id']
with zipfile.ZipFile(io.BytesIO(raw)) as archive:
 for item in archive.infolist():
  p=pathlib.PurePosixPath(item.filename)
  assert not p.is_absolute() and '..' not in p.parts and not item.is_dir()
  target=release.joinpath(*p.parts);body=archive.read(item)
  if target.exists():assert target.read_bytes()==body,'Immutable source conflict'
  else:
   target.parent.mkdir(parents=True,exist_ok=True)
   with target.open('xb') as f:f.write(body)
for name,body in [('runtime.json',v['runtime']),('placement.json',v['placement'])]:
 target=state/('prepared-'+name)
 if target.exists():assert json.loads(target.read_text())==body,'Instance preparation drift'
 else:
  with target.open('x') as f:json.dump(body,f)
entry=release/'scripts/cnf-video-instance.py'
if not (state/'instance.json').exists():
 p=subprocess.run([sys.executable,str(entry),'--state',str(state),'init','--instance-id',v['instance_id'],
     '--settings',str(release/'infra/functions/video-processing.json'),'--runtime',str(state/'prepared-runtime.json'),
     '--placement',str(state/'prepared-placement.json')],capture_output=True,text=True,timeout=30)
 assert p.returncode==0,'Video init failed: '+p.stderr[-1800:]
unit=v['instance_id']+'.service'
existing=subprocess.run(['systemctl','--user','show',unit,'--property=ActiveState','--value'],capture_output=True,text=True,timeout=10)
if existing.stdout.strip()!='active':
 limits=v['settings']['worker_limits'];assert limits['cpu_millicores']==1000
 command=['systemd-run','--user','--unit',unit,'--property=MemoryMax='+str(limits['memory_bytes']),
   '--property=TasksMax='+str(limits['max_tasks']),
   '--property=KillMode=control-group','--property=Restart=no','--property=WorkingDirectory='+str(state),
   '--setenv=PYTHONDONTWRITEBYTECODE=1',sys.executable,str(entry),'--state',str(state),'serve']
 p=subprocess.run(command,capture_output=True,text=True,timeout=15)
 assert p.returncode==0,'Owned video unit did not start: '+p.stderr[-1200:]
deadline=time.monotonic()+20;health=None
while time.monotonic()<deadline:
 try:
  with urllib.request.urlopen('http://127.0.0.1:'+str(v['settings']['control_port'])+'/healthz',timeout=3) as r:health=json.load(r)
  break
 except OSError:time.sleep(.2)
if health is None:
 logs=subprocess.run(['journalctl','--user','-u',unit,'-n','18','--no-pager'],capture_output=True,text=True,timeout=10)
 raise RuntimeError('Video unit did not become ready: '+logs.stdout[-2200:])
assert health['instance']['instance_id']==v['instance_id'] and health['instance']['state']=='ready'
props=subprocess.check_output(['systemctl','--user','show',unit,'--property=MainPID','--property=MemoryMax',
 '--property=CPUQuotaPerSecUSec','--property=TasksMax','--property=ControlGroup'],text=True,timeout=10)
result={'version':'r3-video-deployment-v1','instance_id':v['instance_id'],'release_id':v['release_id'],
 'release':str(release),'state':str(state),'unit':unit,'control_port':v['settings']['control_port'],
 'health':health,'systemd_properties':props,'core_pods_changed':False}
with (state/('deployment-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
'''


def remote(host, source, payload=None, timeout=70):
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2', host, 'python3', '-'],
        input=('payload=' + repr(payload) + '\n' if payload is not None else '') + source,
        text=True, encoding='utf-8', capture_output=True, timeout=timeout,
        **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if result.returncode:
        raise RuntimeError('Video deployment failed: ' + result.stderr[-2600:])
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or not re.fullmatch('r3-video-[a-z0-9-]{1,40}', args.instance_id):
        raise ValueError('Use a new valid owned video instance and evidence path')
    runtime = json.loads(args.runtime.read_text(encoding='utf-8'))
    settings = json.loads((ROOT / 'infra/functions/video-processing.json').read_text(encoding='utf-8'))
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(FILES):
            item = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0));item.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(item, (ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    raw = stream.getvalue()
    with ExperimentWindow() as window:
        placement = remote('free5gc-vm-1', NODE)
        payload = {'instance_id': args.instance_id, 'release_id': hashlib.sha256(raw).hexdigest(),
            'archive': base64.b64encode(raw).decode(), 'runtime': runtime, 'settings': settings, 'placement': placement}
        value = remote('free5gc-vm-3', INSTALL, payload)
        value['shared_window'] = window.evidence
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
    print(json.dumps({'instance_id': args.instance_id, 'state': value['health']['instance']['state'],
        'node_bindings': value['health']['instance']['node_bindings'], 'worker_limits': value['health']['worker_limits']['content']['limits']}))


if __name__ == '__main__':
    main()
