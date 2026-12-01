#!/usr/bin/env python3
"""Deploy/query the owned native assurance worker without replacing core NFs."""
import argparse
import base64
import hashlib
import io
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

FILES = [
    'services/cnf_functions/__init__.py',
    'services/cnf_functions/assure/__init__.py',
    'services/cnf_functions/assure/assure_function.py',
    'services/cnf_functions/assure/assure_instance.py',
    'services/cnf_functions/assure/assure_profile.py',
    'services/cnf_functions/assure/assure_targets.py',
    'services/cnf_functions/assure/native_pfcp.py',
    'services/cnf_functions/assure/native_qos_backend.py',
    'services/cnf_functions/common/__init__.py',
    'services/cnf_functions/common/function_host.py',
    'services/cnf_functions/common/function_instance.py',
    'services/cnf_functions/common/function_json.py',
    'services/cnf_functions/common/function_mutations.py',
    'services/cnf_functions/common/sources.py',
    'services/cnf_functions/common/traffic_capture.py',
]
FILES += ['scripts/cnf-assure-instance.py', 'scripts/upf-runtime.py', 'infra/functions/native-assure.json', 'infra/upf/native-qos-development.json']
FILES += list(json.loads((ROOT / 'infra/upf/native-qos-development.json').read_text())['fileHashesLF'])
REMOTE = r'''
import base64,hashlib,io,json,os,pathlib,subprocess,sys,time,urllib.error,urllib.request,zipfile
v=payload;os.umask(0o077)
root=pathlib.Path.home()/'.work/r3-functions/assure'
state=root/'instances'/v['instance_id'];url='http://127.0.0.1:8783/healthz'
def health():
 try:
  with urllib.request.urlopen(url,timeout=12) as r:return json.load(r)
 except urllib.error.HTTPError as e:raise RuntimeError('Existing assurance worker is not ready: '+e.read(3000).decode())
 except urllib.error.URLError as e:
  if isinstance(e.reason,ConnectionRefusedError):return None
  raise
actual=health()
if v['action']=='deploy':
 raw=base64.b64decode(v['archive'],validate=True);assert hashlib.sha256(raw).hexdigest()==v['release_id']
 release=root/'releases'/v['release_id']
 if actual is not None:
  assert actual['instance']['instance_id']==v['instance_id'],'Assurance port belongs to another instance'
  existing=json.loads((state/'deployment.json').read_text())
  assert existing['release_id']==v['release_id'],'Existing instance belongs to another release'
 else:
  with zipfile.ZipFile(io.BytesIO(raw)) as z:
   for item in z.infolist():
    p=pathlib.PurePosixPath(item.filename);assert not p.is_absolute() and '..' not in p.parts and not item.is_dir()
    dest=release.joinpath(*p.parts);body=z.read(item)
    if dest.exists():assert dest.read_bytes()==body,'Immutable release mismatch'
    else:
     dest.parent.mkdir(parents=True,exist_ok=True)
     with dest.open('xb') as f:f.write(body)
  state.mkdir(parents=True,exist_ok=True)
  entry=release/'scripts/cnf-assure-instance.py'
  if not (state/'instance.json').exists():
   command=[sys.executable,str(entry),'--state',str(state),'init','--instance-id',v['instance_id'],
      '--settings',str(release/'infra/functions/native-assure.json')]
   for run in v['qualifications']:command.extend(['--qualification',str(root/'qualification'/run)])
   result=subprocess.run(command,capture_output=True,text=True,timeout=75)
   assert result.returncode==0,result.stderr[-4000:]
  with (state/'stdout.log').open('ab') as out,(state/'stderr.log').open('ab') as err:
   process=subprocess.Popen([sys.executable,str(entry),'--state',str(state),'serve'],stdin=subprocess.DEVNULL,
     stdout=out,stderr=err,start_new_session=True,close_fds=True,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
  deadline=time.monotonic()+40
  while time.monotonic()<deadline:
   assert process.poll() is None,'Worker exited: '+(state/'stderr.log').read_text()[-3000:]
   actual=health()
   if actual is not None:break
   time.sleep(.15)
  assert actual is not None,'Worker did not become ready; reconcile this instance'
 result={'instance_id':v['instance_id'],'state':str(state),'release':str(release),'release_id':v['release_id'],
    'control_url':url.removesuffix('/healthz'),'health':actual}
 if not (state/'deployment.json').exists():
  with (state/'deployment.json').open('x') as f:json.dump(result,f,indent=2)
else:
 assert actual is not None and actual['instance']['instance_id']==v['instance_id'],'Expected instance is unavailable'
 result={**json.loads((state/'deployment.json').read_text()),'health':actual}
print(json.dumps(result))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--action', choices=['deploy', 'status'], default='deploy')
    parser.add_argument('--instance-id', required=True);parser.add_argument('--qualification', action='append')
    parser.add_argument('--out', type=Path, required=True);args = parser.parse_args()
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}', args.instance_id) or args.out.exists():
        raise ValueError('Use an exact instance identity and a new evidence path')
    if args.action == 'deploy' and (not args.qualification or any(not re.fullmatch('[a-f0-9]{32}', r) for r in args.qualification)):
        raise ValueError('Deployment requires exact successful backend qualification run identities')
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(set(FILES)):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0));entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, (ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    raw = stream.getvalue();payload = {'action': args.action, 'instance_id': args.instance_id,
        'release_id': hashlib.sha256(raw).hexdigest(), 'archive': base64.b64encode(raw).decode(), 'qualifications': args.qualification}
    with ExperimentWindow():
        result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
            'free5gc-vm-1', 'python3', '-'], input='payload=' + repr(payload) + '\n' + REMOTE,
            text=True, encoding='utf-8', capture_output=True, timeout=140, check=False,
            **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
        if result.returncode:raise RuntimeError('Reconcile this exact assurance instance: ' + result.stderr[-4500:])
        value = json.loads(result.stdout)
        with args.out.open('x', encoding='utf-8') as f:json.dump(value, f, indent=2)
    print(json.dumps({'instance_id': args.instance_id, 'state': value['health']['instance']['state'],
        'profile_ref': value['health']['profile']['ref'], 'evidence': str(args.out)}))


if __name__ == '__main__':main()
