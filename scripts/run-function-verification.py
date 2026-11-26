#!/usr/bin/env python3
"""Launch or reconcile a uniquely owned, detached VM1 capability verification.

The verifier owns the experiment lock. Disconnects do not restart the job;
status checks reconcile its exact PID generation and terminal evidence.
"""
import argparse
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RUNNER = '''
import json,os,pathlib,runpy,sys,time,traceback
root=pathlib.Path(__file__).parent
v=json.loads((root/'input.json').read_text())
sys.argv=[str(root/'verify.py'),'--deployment',str(root/'deployment.json'),
          '--video',str(root/'source.mp4'),'--window-seconds',str(v['window_seconds']),'--out',str(root/'run')]
code=1
try:
    runpy.run_path(str(root/'verify.py'),run_name='__main__')
    code=0
except SystemExit as e:code=e.code if isinstance(e.code,int) else 1
except BaseException:traceback.print_exc()
with (root/'terminal.json').open('x') as f:json.dump({'exit_code':code,'finished_unix':time.time()},f)
sys.exit(code)
'''
REMOTE = r'''
import base64,hashlib,json,os,pathlib,subprocess,sys,time
os.umask(0o077)
v=payload
root=pathlib.Path.home()/'.work/r3-functions'/v['kind']/'validation'/v['run_id']
if v['action']=='start':
 root.mkdir(parents=True,exist_ok=False)
 for name,content in v['files'].items():
  with (root/name).open('xb') as f:f.write(base64.b64decode(content,validate=True))
 with (root/'input.json').open('x') as f:json.dump({'window_seconds':v['window_seconds']},f)
 with (root/'stdout.log').open('xb') as out,(root/'stderr.log').open('xb') as err:
  p=subprocess.Popen([sys.executable,str(root/'runner.py')],stdin=subprocess.DEVNULL,
      stdout=out,stderr=err,start_new_session=True,close_fds=True,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
 ticks=pathlib.Path('/proc',str(p.pid),'stat').read_text().rsplit(')',1)[1].split()[19]
 handle={'kind':v['kind'],'run_id':v['run_id'],'root':str(root),'pid':p.pid,'start_ticks':ticks}
 with (root/'handle.json').open('x') as f:json.dump(handle,f)
 print(json.dumps(handle))
else:
 handle=json.loads((root/'handle.json').read_text())
 if v['action']=='analyze':
  assert (root/'terminal.json').exists(),'Reconcile the original job before analyzing it'
  raw=base64.b64decode(v['analyzer'],validate=True);digest=hashlib.sha256(raw).hexdigest()
  entry=root/('analysis-'+digest+'.py');out=root/('analysis-'+digest)
  if entry.exists():assert entry.read_bytes()==raw,'Analysis source conflict'
  else:
   with entry.open('xb') as f:f.write(raw)
  if not out.exists():
   completed=subprocess.run([sys.executable,str(entry),'--deployment',str(root/'deployment.json'),
       '--analyze-existing',str(root/'run'),'--out',str(out)],capture_output=True,text=True,timeout=40,
       env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
   with (root/('analysis-status-'+digest+'.json')).open('x') as f:
    json.dump({'exit_code':completed.returncode,'stdout':completed.stdout,'stderr':completed.stderr},f)
  if (out/'summary.json').exists():
   report=json.loads((out/'summary.json').read_text())
   print(json.dumps({'state':'terminal','analysis_mode':'read_only','passed':report['passed'],
       'core_identity_unchanged':report['core_identity_unchanged'],'root':str(root),'analysis':str(out),
       'analysis_source_sha256':digest}));sys.exit(0)
  raise RuntimeError('Read-only analysis failed; inspect its retained status')
 if (root/'terminal.json').exists():
  result={'state':'terminal',**handle,**json.loads((root/'terminal.json').read_text())}
  if (root/'run/summary.json').exists():
   summary=json.loads((root/'run/summary.json').read_text())
   result['verification_passed']=summary['passed'];result['core_identity_unchanged']=summary['core_identity_unchanged']
  result['stderr_tail']=(root/'stderr.log').read_text()[-2000:]
  result['analyses']=[{'path':str(p),'passed':json.loads(p.read_text())['passed']}
                      for p in sorted(root.glob('analysis-*/summary.json'))]
 else:
  stat=pathlib.Path('/proc',str(handle['pid']),'stat')
  same=stat.exists() and stat.read_text().rsplit(')',1)[1].split()[19]==handle['start_ticks']
  result={'state':'running' if same else 'unknown',**handle}
  result['completed_checks']=len(list((root/'run').glob('transfer-*.json')))
  result['stderr_tail']=(root/'stderr.log').read_text()[-2000:]
 if v['action']=='archive':
  assert result['state']=='terminal','Do not archive a still-running job'
  import zipfile
  target=root/'evidence.zip'
  if not target.exists():
   with zipfile.ZipFile(target,'x',zipfile.ZIP_DEFLATED) as z:
    for p in sorted(root.rglob('*')):
     if p.is_file() and p!=target:z.write(p,str(p.relative_to(root)))
  result['archive']={'path':str(target),'bytes':target.stat().st_size,'sha256':hashlib.sha256(target.read_bytes()).hexdigest()}
 print(json.dumps(result))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=['steer'], required=True)
    parser.add_argument('--action', choices=['start', 'status', 'analyze', 'archive'], required=True)
    parser.add_argument('--run-id')
    parser.add_argument('--deployment', type=Path)
    parser.add_argument('--video', type=Path)
    parser.add_argument('--window-seconds', type=int)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    run_id = args.run_id or uuid4().hex
    if not re.fullmatch('[a-f0-9]{32}', run_id) or args.out.exists():
        raise ValueError('Use an exact run identity and a new evidence output')
    payload = {'kind': args.kind, 'action': args.action, 'run_id': run_id}
    if args.action == 'start':
        if not args.deployment or not args.video or not args.window_seconds or not 60 <= args.window_seconds <= 240:
            raise ValueError('Start needs deployment, video and explicit bounded window')
        payload['window_seconds'] = args.window_seconds
        payload['files'] = {name: base64.b64encode(raw).decode() for name, raw in {
            'runner.py': RUNNER.encode(), 'verify.py': (ROOT / 'scripts/verify-steer-instance.py').read_bytes(),
            'source.mp4': args.video.read_bytes(), 'deployment.json': args.deployment.read_bytes()}.items()}
    elif args.action == 'analyze':
        payload['analyzer'] = base64.b64encode((ROOT / 'scripts/verify-steer-instance.py').read_bytes()).decode()
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
               '-o', 'ServerAliveCountMax=2', 'free5gc-vm-1', 'python3', '-']
    flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    completed = subprocess.run(command, input='payload=' + repr(payload) + '\n' + REMOTE,
        text=True, encoding='utf-8', capture_output=True, timeout=50, **flags)
    if completed.returncode:
        raise RuntimeError('Cannot reconcile verification: ' + completed.stderr[-2000:])
    value = json.loads(completed.stdout)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
    print(json.dumps(value))


if __name__ == '__main__':
    main()
