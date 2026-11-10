#!/usr/bin/env python3
"""Operator-only PCnet32 tuning; not an Agent tool. No stored credentials."""
import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import shlex
import subprocess

ROOT=Path(__file__).resolve().parents[1]
REMOTE=r'''
import json,pathlib,subprocess,base64
v=json.load(__import__('sys').stdin)
def run(args,**kw):
 r=subprocess.run(args,capture_output=True,text=True,timeout=30,**kw)
 return {'returncode':r.returncode,'stdout':r.stdout,'stderr':r.stderr}
driver=run(['ethtool','-i','ens33']);before=run(['ethtool','-g','ens33'])
if 'driver: pcnet32' not in driver['stdout']:raise ValueError('Unsupported network driver')
result={'driver':driver,'before':before}
if v['apply']:
 r=run(['sudo','-S','-p','','ethtool','-G','ens33','rx','512','tx','512'],input=v['password']+'\n');result['change']=r
 if r['returncode']:raise ValueError('Ring adjustment rejected')
if v['persist']:
 installer="import pathlib,sys,base64,subprocess; p=pathlib.Path('/etc/systemd/system/cnf-lab-nic-rings.service'); data=base64.b64decode(sys.argv[1]); assert not p.exists() or p.read_bytes()==data, 'Existing unit differs'; p.write_bytes(data); p.chmod(0o644); subprocess.run(['systemctl','daemon-reload'],check=True); subprocess.run(['systemctl','enable','--now',p.name],check=True)"
 r=run(['sudo','-S','-p','','python3','-c',installer,v['unit']],input=v['password']+'\n');result['persistence']=r
 if r['returncode']:raise ValueError('Persistent unit installation rejected')
result['after']=run(['ethtool','-g','ens33']);result['unit']=run(['systemctl','is-enabled','cnf-lab-nic-rings.service'])
print(json.dumps(result))
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',choices=('free5gc-vm-1','free5gc-vm-2','free5gc-vm-3'),required=True)
    parser.add_argument('--apply',action='store_true');parser.add_argument('--persist',action='store_true')
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    password=(os.environ.get('CNF_VM_SUDO_PASSWORD') or getpass.getpass('VM sudo password: ')) if args.apply or args.persist else ''
    payload={'apply':args.apply,'persist':args.persist,'password':password,
             'unit':base64.b64encode((ROOT/'infra/nodes/cnf-lab-nic-rings.service').read_bytes()).decode()}
    run=subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','ConnectTimeout=8',args.host,'python3 -c '+shlex.quote(REMOTE)],
        input=json.dumps(payload),capture_output=True,text=True,encoding='utf-8',timeout=100)
    if run.returncode:raise ValueError('Maintenance response failed; inspect actual state before retrying a mutation')
    value=json.loads(run.stdout);args.out.parent.mkdir(parents=True,exist_ok=True)
    with args.out.open('x',encoding='utf-8') as stream:json.dump(value,stream,indent=2)
    print(args.host,'ring buffers verified; persistent unit:',value['unit']['stdout'].strip())


if __name__=='__main__':main()
