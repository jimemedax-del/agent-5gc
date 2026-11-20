#!/usr/bin/env python3
"""VM1 maintenance worker with fresh private backups and an independent rollback watchdog.

This restores Kubernetes configuration and verifies traffic, not VM snapshots.
Uploaded alongside the two measurement scripts and cnf-oai-upf-experiment.py.
"""
import argparse
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback

SCRIPT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('operator',SCRIPT/'cnf-oai-upf-experiment.py')
op=importlib.util.module_from_spec(spec); spec.loader.exec_module(op)
IMAGE='docker.io/local/oai-upf@sha256:1d1ff235c2765c5cc7fb83e050f4ad97deeec003dc6c81505367a9258637dd53'
DEPS=[op.UPF,'free5gc-helm-free5gc-smf-smf','ueransim-gnb','ueransim-ue','cnf-a-ue2']
CMS=['free5gc-helm-free5gc-smf-configmap','free5gc-helm-free5gc-upf-upf-configmap']
ACCESS=['ueransim-ue','cnf-a-ue2','free5gc-helm-free5gc-smf-smf']
GUARD=Path.home()/'.work/cnf-native-qos/window.json'


def write(path,value):
    with path.open('x') as f: json.dump(value,f,indent=2)


def get(kind,name): return json.loads(op.kube('get',kind,name,'-o','json').stdout)


def ready(name):
    op.kube('rollout','status','deploy/'+name,'--timeout=60s')
    deadline=time.monotonic()+30
    while True:
        obj=get('deployment',name)
        selector=','.join(k+'='+v for k,v in obj['spec']['selector']['matchLabels'].items())
        pods=json.loads(op.kube('get','pods','-l',selector,'-o','json').stdout)['items']
        if len(pods)==obj['spec']['replicas'] and all(not p['metadata'].get('deletionTimestamp') and
            all(c['ready'] for c in p['status'].get('containerStatuses',[])) and
            len(p['status'].get('containerStatuses',[]))==len(p['spec']['containers']) for p in pods): return
        if time.monotonic()>deadline: raise RuntimeError('Unique Ready Pod not reached: '+name)
        time.sleep(1)


def stop_access():
    for dep in ACCESS: op.kube('scale','deploy/'+dep,'--replicas=0')
    deadline=time.monotonic()+60
    while True:
        pods=json.loads(op.kube('get','pods','-o','json').stdout)['items']
        if not any(any(p['metadata']['name'].startswith(d+'-') for d in ACCESS) for p in pods): return
        if time.monotonic()>deadline: raise RuntimeError('Old access/SMF Pods did not stop')
        time.sleep(1)


def start_access():
    for dep in reversed(ACCESS):
        saved=json.loads((op.ROOT/('rollback/Deployment--'+dep+'.json')).read_text())
        op.kube('scale','deploy/'+dep,'--replicas='+str(saved['spec']['replicas']))
        ready(dep)
    time.sleep(5)


def business(seconds=3):
    results={}
    for ue,(dep,supi) in op.UES.items():
        addr=json.loads(op.kube('exec','deploy/'+dep,'--','ip','-j','-4','addr','show','uesimtun0').stdout)[0]['addr_info'][0]['local']
        flows=[]
        for reverse in [True,False]:
            cmd=['exec','deploy/'+dep,'--','iperf3','-c','192.168.244.128','-p',str(31601 if ue=='ue1' else 31602),
                 '-B',addr,'-t',str(seconds),'-b','20M' if reverse else '10M','-J','--connect-timeout','3000']
            if reverse: cmd+=['-R']
            value=json.loads(op.kube(*cmd).stdout)
            assert not value.get('error') and value['end']['sum_received']['bytes']>0,value.get('error')
            flows.append({'reverse':reverse,'iperf':value})
        results[ue]={'ip':addr,'flows':flows}
    return results


def restore():
    lock=(op.ROOT/'restore.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX)
    if (op.ROOT/'restored.json').exists(): return json.loads((op.ROOT/'restored.json').read_text())
    op.window()
    journal=op.ROOT/'measure/active-policies.json'
    policy=[]
    if journal.exists():
        bw_spec=importlib.util.spec_from_file_location('bw',SCRIPT/'measure-oai-native-qos.py')
        bw=importlib.util.module_from_spec(bw_spec); bw_spec.loader.exec_module(bw)
        for ue,url in json.loads(journal.read_text()).items():
            policy.append({'ue':ue,'response':bw.api(url+'/delete','POST',{})})
        # Even a failed policy delete is isolated by session teardown below.
    stop_access()
    op.restore(keep_access_stopped=True)
    ready(op.UPF); start_access()
    checks={}
    for dep in DEPS:
        checks['Deployment/'+dep]=get('deployment',dep)['spec']==json.loads((op.ROOT/('rollback/Deployment--'+dep+'.json')).read_text())['spec']
    for cm in CMS:
        checks['ConfigMap/'+cm]=get('cm',cm)['data']==json.loads((op.ROOT/('rollback/'+cm+'.json')).read_text())['data']
    svc='free5gc-helm-free5gc-upf-upf-service'
    checks['Service/'+svc]=get('svc',svc)['spec']==json.loads((op.ROOT/('rollback/'+svc+'.json')).read_text())['spec']
    checks['nativeSwitchOff']=op.kube('exec','deploy/'+op.UPF,'--','cat','/proc/gtp5g/qos').stdout.strip()=='QoS Enable: 0'
    traffic=business()
    assert all(checks.values()), checks
    cm=op.kube('get','cm','r3-oai-upf-candidate','--ignore-not-found','-o','json').stdout
    if cm.strip():
        assert json.loads(cm)['metadata']['labels'].get('r3-qos-window')==op.MARKER
        op.kube('delete','cm','r3-oai-upf-candidate')
    removed=[]
    for rs in json.loads(op.kube('get','rs','-o','json').stdout)['items']:
        if rs['spec']['template'].get('metadata',{}).get('annotations',{}).get('r3-qos-window')==op.MARKER:
            assert rs['spec']['replicas']==0 and rs['status'].get('replicas',0)==0
            op.kube('delete','rs',rs['metadata']['name']); removed.append(rs['metadata']['name'])
    result={'at':time.time(),'configurationChecks':checks,'business':traffic,'policyCleanup':policy,
            'removedCandidateReplicaSets':removed,'snapshotRestoreVerified':False}
    write(op.ROOT/'restored.json',result)
    assert json.loads(GUARD.read_text())['marker']==op.MARKER
    GUARD.unlink()
    return result


def owner_alive(pid,start):
    try: return Path('/proc/'+str(pid)+'/stat').read_text().split()[21]==start
    except FileNotFoundError: return False


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['run','watchdog','restore'])
    p.add_argument('--root',type=Path,required=True);p.add_argument('--marker',required=True)
    p.add_argument('--owner-pid',type=int);p.add_argument('--owner-start')
    p.add_argument('--image',default=IMAGE)
    p.add_argument('--flow-fq-codel',action='store_true')
    args=p.parse_args();op.ROOT=args.root.resolve();op.MARKER=args.marker
    assert len(op.MARKER)==32 and all(c in '0123456789abcdef' for c in op.MARKER)
    os.environ['KUBECONFIG']=str(Path.home()/'.kube/config')
    if args.action=='watchdog':
        deadline=time.monotonic()+1200
        while GUARD.exists() and json.loads(GUARD.read_text()).get('marker')==op.MARKER:
            if not owner_alive(args.owner_pid,args.owner_start) or time.monotonic()>deadline:
                if owner_alive(args.owner_pid,args.owner_start): os.kill(args.owner_pid,signal.SIGTERM)
                # A measurement has its own process group. Stop only the exact
                # recorded process, including recovery after an uncatchable exit.
                process=op.ROOT/'measure-process.json'
                if process.exists():
                    owned=json.loads(process.read_text())
                    if owner_alive(owned['pid'],owned['start']):
                        os.killpg(owned['pid'],signal.SIGTERM)
                try: restore()
                except Exception: traceback.print_exc()
                return
            time.sleep(2)
        return
    if args.action=='restore': print(json.dumps(restore())); return
    op.ROOT.mkdir(exist_ok=True,parents=True)
    os.chmod(op.ROOT,0o700)
    fd=os.open(Path.home()/'.work/cnf-planner-live.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    assert not GUARD.exists(),'Another maintenance window exists'
    rollback=op.ROOT/'rollback';rollback.mkdir(mode=0o700)
    for dep in DEPS: write(rollback/('Deployment--'+dep+'.json'),get('deployment',dep))
    for cm in CMS: write(rollback/(cm+'.json'),get('cm',cm))
    svc='free5gc-helm-free5gc-upf-upf-service';write(rollback/(svc+'.json'),get('svc',svc))
    assert not op.kube('get','cm','r3-oai-upf-candidate','--ignore-not-found','-o','json').stdout.strip()
    write(op.ROOT/'original-business.json',business())
    GUARD.parent.mkdir(exist_ok=True)
    write(GUARD,{'marker':op.MARKER,'purpose':'simulated_access_latency_validation','root':str(op.ROOT),'createdAt':time.time()})
    pid=os.getpid();start=Path('/proc/self/stat').read_text().split()[21]
    log=(op.ROOT/'watchdog.log').open('x')
    watcher=subprocess.Popen([sys.executable,__file__,'watchdog','--root',str(op.ROOT),'--marker',op.MARKER,
        '--owner-pid',str(pid),'--owner-start',start],stdin=subprocess.DEVNULL,stdout=log,stderr=log,
        pass_fds=(fd,),start_new_session=True)
    write(op.ROOT/'watchdog-process.json',{'pid':watcher.pid,'start':Path('/proc/'+str(watcher.pid)+'/stat').read_text().split()[21]})
    result={'completed':False}
    measure=None
    def interrupted(signum, frame):
        raise RuntimeError('Maintenance worker interrupted; restoring original environment')
    signal.signal(signal.SIGTERM,interrupted)
    try:
        stop_access()
        data={name:(SCRIPT/name).read_text() for name in ['entrypoint.py','config.json','arping']}
        cm={'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':'r3-oai-upf-candidate','namespace':'free5gc',
            'labels':{'r3-qos-window':op.MARKER}},'data':data}
        process=subprocess.run(['kubectl','-n','free5gc','create','-f','-'],input=json.dumps(cm),capture_output=True,text=True,timeout=20)
        assert process.returncode==0,process.stderr
        saved=get('cm',CMS[0])
        text=saved['data']['smfcfg.yaml']
        block='                dnaiList:\n                  - mec\n'
        assert text.count(block)==1,'SMF configuration drift'
        saved['data']['smfcfg.yaml']=text.replace(block,'')
        op.kube('patch','cm',CMS[0],'--type=json','-p',json.dumps([{'op':'replace','path':'/data','value':saved['data']}]))
        op.switch(args.image,10000,args.flow_fq_codel);ready(op.UPF);start_access()
        write(op.ROOT/'candidate-business.json',business())
        log_measure=(op.ROOT/'measure.log').open('x')
        measure=subprocess.Popen([sys.executable,str(SCRIPT/'measure-oai-qos-latency.py'),'--out',str(op.ROOT/'measure'),
            '--marker',op.MARKER,'--image',args.image],stdout=log_measure,stderr=log_measure,start_new_session=True)
        write(op.ROOT/'measure-process.json',{'pid':measure.pid,'start':Path('/proc/'+str(measure.pid)+'/stat').read_text().split()[21]})
        code=measure.wait(timeout=650)
        result={'completed':code==0,'measureExitCode':code}
    except Exception as error:
        result.update(error=str(error),traceback=traceback.format_exc())
    finally:
        if measure and measure.poll() is None:
            os.killpg(measure.pid,signal.SIGTERM)
            try: measure.wait(timeout=10)
            except subprocess.TimeoutExpired: os.killpg(measure.pid,signal.SIGKILL);measure.wait()
        try:
            restore();result['restored']=True
        except Exception as error:
            result.update(restored=False,restoreError=str(error),restoreTraceback=traceback.format_exc())
        result['finishedAt']=time.time();write(op.ROOT/'result.json',result)
        os.close(fd)
    print(json.dumps(result),flush=True)
    return 0 if result['completed'] and result['restored'] else 1


if __name__=='__main__': raise SystemExit(main())
