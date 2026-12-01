#!/usr/bin/env python3
"""Install/start an immutable identifier host worker on the existing VM1.

Only the dedicated function directory is written. A fresh logical instance name
is required for a new source revision; existing jobs and evidence are retained.
"""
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
FILES = [
    'scripts/cnf-identify-instance.py',
    'services/cnf_functions/__init__.py',
    'services/cnf_functions/common/__init__.py',
    'services/cnf_functions/common/function_instance.py',
    'services/cnf_functions/common/http_traffic_candidate.py',
    'services/cnf_functions/common/sources.py',
    'services/cnf_functions/common/traffic_capture.py',
    'services/cnf_functions/identify/__init__.py',
    'services/cnf_functions/identify/identify_function.py',
    'services/cnf_functions/identify/identify_instance.py',
    'services/cnf_functions/identify/identify_profile.py',
    'services/cnf_functions/identify/traffic_association.py',
]

INSTALL = r'''
import base64,fcntl,hashlib,io,json,os,pathlib,subprocess,sys,time,urllib.request,zipfile
os.umask(0o077)
v=json.load(sys.stdin)
root=pathlib.Path.home()/'.work/r3-functions/identify'
root.mkdir(parents=True,exist_ok=True)
lock=pathlib.Path.home()/'.work/cnf-planner-live.lock'
fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
if (pathlib.Path.home()/'.work/cnf-native-qos/window.json').exists():
    raise RuntimeError('Another maintenance window is active')
if v['action']!='deploy':
    import signal,sqlite3,select
    state=root/'instances'/v['instance_id']
    registered=json.loads((state/'deployment.json').read_text())
    assert registered['port']==v['port'],'Port differs from recorded instance'
    url='http://127.0.0.1:'+str(v['port'])+'/healthz'
    try:
        with urllib.request.urlopen(url,timeout=3) as response:actual=json.load(response)
    except OSError:actual=None
    if actual is None:
        print(json.dumps({'instance_id':v['instance_id'],'state':'unknown','reason':'Instance endpoint unavailable; no process was killed'}))
        sys.exit(0)
    assert actual['instance_id']==v['instance_id'] and actual['implementation_ref']==registered['profile']['implementation_ref'],'Instance identity drift'
    if v['action']=='status':
        print(json.dumps({'instance_id':v['instance_id'],'state':actual['state'],'health':actual}));sys.exit(0)
    with sqlite3.connect(state/'records.sqlite') as db:
        assert db.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]==0,'Instance has unresolved/in-progress tasks'
        ref=actual['runtime_bindings'][0]['worker_ref']
        worker=json.loads(db.execute('SELECT body FROM records WHERE ref=?',(ref,)).fetchone()[0])
    pid=worker['pid'];process=pathlib.Path('/proc')/str(pid)
    pidfd=os.pidfd_open(pid)
    try:
        assert process.stat().st_uid==os.geteuid(),'Worker belongs to another user'
        assert process.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]==worker['process_start_ticks'],'Worker PID was reused'
        arguments=process.joinpath('cmdline').read_bytes().split(b'\0')
        expected_entry=str(pathlib.Path(registered['release'])/'scripts/cnf-identify-instance.py').encode()
        assert str(state).encode() in arguments and len(arguments)>1 and arguments[1]==expected_entry,'Unexpected process entry'
        signal.pidfd_send_signal(pidfd,signal.SIGTERM)
        assert select.select([pidfd],[],[],8)[0],'Worker did not exit after SIGTERM'
    finally:os.close(pidfd)
    result={'instance_id':v['instance_id'],'state':'stopped','pid':pid,'worker_ref':ref,'source_and_evidence_retained':True}
    with (state/('stop-'+str(time.time_ns())+'.json')).open('x') as f:json.dump(result,f)
    print(json.dumps(result));sys.exit(0)
raw=base64.b64decode(v['archive'],validate=True)
assert hashlib.sha256(raw).hexdigest()==v['release_id'],'Archive hash mismatch'
release=root/'releases'/v['release_id']
with zipfile.ZipFile(io.BytesIO(raw)) as archive:
    for item in archive.infolist():
        path=pathlib.PurePosixPath(item.filename)
        assert not path.is_absolute() and '..' not in path.parts and not item.is_dir()
        dest=release.joinpath(*path.parts)
        content=archive.read(item)
        if dest.exists():assert dest.is_file() and dest.read_bytes()==content,'Immutable release drift'
        else:
            dest.parent.mkdir(parents=True,exist_ok=True)
            with dest.open('xb') as f:f.write(content)
entry=release/'scripts/cnf-identify-instance.py'
state=root/'instances'/v['instance_id']
command=[sys.executable,str(entry),'--state',str(state)]
if not (state/'instance.json').exists():
    subprocess.run(command+['init','--instance-id',v['instance_id']],check=True,capture_output=True,text=True,timeout=15)
else:
    subprocess.run(command+['profile'],check=True,capture_output=True,text=True,timeout=15)
expected=json.loads(subprocess.check_output(command+['profile'],text=True,timeout=15))
url='http://127.0.0.1:'+str(v['port'])+'/healthz'
def health():
    try:
        with urllib.request.urlopen(url,timeout=2) as r:return json.load(r)
    except OSError:return None
actual=health()
if actual is not None:
    assert actual['instance_id']==v['instance_id'] and actual['implementation_ref']==expected['implementation_ref'],'Port belongs to another instance'
else:
    with (state/'server.stdout.log').open('ab') as out,(state/'server.stderr.log').open('ab') as err:
        process=subprocess.Popen(command+['serve','--port',str(v['port'])],stdin=subprocess.DEVNULL,
            stdout=out,stderr=err,start_new_session=True,close_fds=True,
            env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
    deadline=time.monotonic()+12
    while time.monotonic()<deadline:
        if process.poll() is not None:raise RuntimeError('Identifier worker exited; inspect its dedicated log')
        actual=health()
        if actual:break
        time.sleep(.1)
    assert actual and actual['instance_id']==v['instance_id'] and actual['implementation_ref']==expected['implementation_ref']
result={'release_id':v['release_id'],'release':str(release),'state':str(state),'port':v['port'],
        'profile':expected,'health':actual,'cluster_workloads_changed':False}
record=state/'deployment.json'
if not record.exists():
    with record.open('x') as f:json.dump(result,f,indent=2)
print(json.dumps(result))
os.close(fd)
'''


def bundle():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(FILES):
            item = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(item, (ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    data = stream.getvalue()
    return hashlib.sha256(data).hexdigest(), data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--action', choices=('deploy', 'status', 'stop'), default='deploy')
    parser.add_argument('--port', type=int, default=8771)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}', args.instance_id) or not 1024 <= args.port <= 65535:
        raise ValueError('Invalid instance identity or port')
    if args.out.exists():
        raise ValueError('Keep previous deployment evidence')
    release, raw = bundle()
    flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    payload = {'instance_id': args.instance_id, 'port': args.port, 'action': args.action,
               'release_id': release, 'archive': base64.b64encode(raw).decode()}
    source = 'payload=' + repr(payload) + '\n' + INSTALL.replace('v=json.load(sys.stdin)', 'v=payload', 1)
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2', 'free5gc-vm-1', 'python3', '-'],
        input=source,
        text=True, encoding='utf-8', capture_output=True, timeout=60, **flags)
    if result.returncode:
        raise RuntimeError('Identifier deployment failed: ' + result.stderr[-2000:])
    value = json.loads(result.stdout)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    if args.action == 'deploy':
        print(json.dumps({'instance_id': value['health']['instance_id'], 'state': value['health']['state'],
                          'release_id': release, 'port': value['port']}))
    else:
        print(json.dumps(value))


if __name__ == '__main__':
    main()
