#!/usr/bin/env python3
"""Install the prepared immutable FFmpeg binaries in VM3's owned function area."""
import argparse
import hashlib
import json
from pathlib import Path
from pathlib import PurePosixPath
import re
import subprocess
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

PREPARE = r'''
import hashlib,json,pathlib
v=payload
root=pathlib.Path.home()/'.work/r3-functions/video'
package=root/'packages'/(v['archive_sha256']+'.tar.xz')
staging=root/'packages'/('upload-'+v['upload_id']+'.tar.xz')
package.parent.mkdir(parents=True,exist_ok=True)
assert not staging.exists(),'Upload identity already exists; reconcile it'
if package.exists():assert hashlib.sha256(package.read_bytes()).hexdigest()==v['archive_sha256'],'Existing package integrity failure'
print(json.dumps({'cached':package.exists(),'root':str(root),'staging':str(staging),'package':str(package)}))
'''
INSTALL = r'''
import hashlib,json,os,pathlib,subprocess,tarfile
v=payload
root=pathlib.Path.home()/'.work/r3-functions/video'
package=root/'packages'/(v['archive_sha256']+'.tar.xz')
staging=root/'packages'/('upload-'+v['upload_id']+'.tar.xz')
if not package.exists():
 assert staging.is_file() and staging.stat().st_size<=128*1024*1024,'Incomplete or excessive package'
 assert hashlib.sha256(staging.read_bytes()).hexdigest()==v['archive_sha256'],'Uploaded package integrity failure'
 staging.rename(package)
assert hashlib.sha256(package.read_bytes()).hexdigest()==v['archive_sha256']
runtime=root/'runtime'/v['archive_sha256'];runtime.mkdir(parents=True,exist_ok=True)
tools={}
with tarfile.open(package,'r:xz') as archive:
 for name in ('ffmpeg','ffprobe'):
  selected=[m for m in archive.getmembers() if pathlib.PurePosixPath(m.name).name==name and m.isfile()]
  assert len(selected)==1 and selected[0].size<=128*1024*1024,'Invalid bounded binary member'
  with archive.extractfile(selected[0]) as stream:raw=stream.read(selected[0].size+1)
  assert len(raw)==selected[0].size and raw.startswith(b'\x7fELF') and hashlib.sha256(raw).hexdigest()==v['binaries'][name]['sha256'],'Binary integrity failure'
  target=runtime/name
  if target.exists():assert target.read_bytes()==raw,'Immutable binary conflict'
  else:
   with target.open('xb') as f:f.write(raw)
  target.chmod(0o755)
  p=subprocess.run([str(target),'-version'],capture_output=True,text=True,timeout=12,check=True)
  tools[name]={'path':str(target),'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw),'version':p.stdout.splitlines()[0]}
result={'version':'r3-video-edge-runtime-v1','archive_sha256':v['archive_sha256'],'source_url':v['source_url'],
        'hostname':os.uname().nodename,'uid':os.getuid(),'tools':tools,'host_packages_changed':False,
        'function_instance_deployed':False}
with (runtime/('verification-'+v['upload_id']+'.json')).open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
'''


def remote(source, payload):
    p = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2', 'free5gc-vm-3', 'python3', '-'],
        input='payload=' + repr(payload) + '\n' + source, text=True, encoding='utf-8', capture_output=True,
        timeout=70, **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if p.returncode:
        raise RuntimeError('Edge runtime preparation failed: ' + p.stderr[-1800:])
    return json.loads(p.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preparation', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError('Use a new evidence path')
    prepared = json.loads(args.preparation.read_text(encoding='utf-8'))
    package = Path(prepared['archive'])
    if not re.fullmatch('[a-f0-9]{64}', prepared['archive_sha256']) or hashlib.sha256(package.read_bytes()).hexdigest() != prepared['archive_sha256']:
        raise ValueError('Prepared archive identity differs from its actual bytes')
    payload = {**prepared, 'upload_id': uuid4().hex}
    with ExperimentWindow() as window:
        status = remote(PREPARE, payload)
        if not status['cached']:
            resolved = PurePosixPath(status['root'])
            if len(resolved.parts) != 6 or resolved.parts[:2] != ('/', 'home') or resolved.parts[3:] != ('.work', 'r3-functions', 'video'):
                raise ValueError('Unexpected remote function root')
            expected = str(resolved / 'packages' / ('upload-' + payload['upload_id'] + '.tar.xz'))
            if status['staging'] != expected:
                raise ValueError('Unexpected upload destination')
            subprocess.run(['scp', '-q', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                str(package.resolve()), 'free5gc-vm-3:' + expected], check=True, timeout=240,
                **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
        value = remote(INSTALL, payload)
        value['shared_window'] = window.evidence
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
    print(json.dumps({'hostname': value['hostname'], 'versions': {k: v['version'] for k, v in value['tools'].items()},
                      'function_instance_deployed': False}))


if __name__ == '__main__':
    main()
