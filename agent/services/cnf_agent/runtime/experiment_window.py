"""Operator-held VM1 experiment lock across commands on all three VMs."""
import json
import shlex
import subprocess
import sys

GUARD = r'''
import fcntl,json,os,pathlib,select,sys
p=pathlib.Path.home()/'.work/cnf-planner-live.lock'
fd=os.open(p,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
if (pathlib.Path.home()/'.work/cnf-native-qos/window.json').exists():
    raise RuntimeError('Native maintenance window is active')
tick=pathlib.Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]
print(json.dumps({'pid':os.getpid(),'start_ticks':tick,'lock':str(p),'held':True}),flush=True)
try:
    if select.select([sys.stdin],[],[],600)[0]:sys.stdin.readline()
finally:os.close(fd)
'''


class ExperimentWindow:
    def __init__(self, host='free5gc-vm-1'):
        self.host = host

    def __enter__(self):
        flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        self.process = subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
            '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2',
            self.host, 'python3 -c ' + shlex.quote(GUARD)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', **flags)
        raw = self.process.stdout.readline()
        if not raw:
            error = self.process.stderr.read()
            self.process.wait(timeout=10)
            raise RuntimeError('Shared test window is unavailable: ' + error[-1000:])
        self.evidence = json.loads(raw)
        return self

    def __exit__(self, *args):
        try:
            self.process.stdin.write('release\n');self.process.stdin.flush();self.process.stdin.close()
            self.process.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            self.process.terminate()
            self.process.wait(timeout=10)
        finally:
            self.process.stdout.close();self.process.stderr.close()
