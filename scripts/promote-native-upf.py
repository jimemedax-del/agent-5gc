#!/usr/bin/env python3
"""VM1: adopt the pinned native UPF as a persistent development baseline.

Failure rolls back; success deliberately retains the UPF and configuration.
No Helm history, subscriber data or host-network configuration is changed.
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
def module(name,file):
    s=importlib.util.spec_from_file_location(name,SCRIPT/file)
    m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m
win=module('adoption_window','cnf-oai-latency-window.py')
runtime=module('adoption_runtime','upf-runtime.py')
op=win.op


def write(path,value):
    with path.open('x') as f:json.dump(value,f,indent=2)


def observe():return runtime.observe(lambda *a:op.kube(*a).stdout)


def identity():
    pods=json.loads(op.kube('get','pods','-o','json').stdout)
    return {p['metadata']['name']:[p['metadata']['uid'],[
        [c['containerID'],c['restartCount']] for c in p['status'].get('containerStatuses',[])]] for p in pods['items']}


def alive(pid,start):
    try:
        fields=Path('/proc/'+str(pid)+'/stat').read_text().split()
        return fields[21]==start and fields[2]!='Z'
    except FileNotFoundError:return False


def rollback():
    result=win.restore()
    profile,_=runtime.material()
    raw=op.kube('get','cm',profile['configMap'],'--ignore-not-found','-o','json').stdout
    if raw.strip():
        cm=json.loads(raw)
        assert cm['metadata']['labels'].get('r3-qos-window')==op.MARKER,'Configuration ownership changed'
        op.kube('delete','cm',profile['configMap'])
    return result


def restart_container():
    before=win.get('pod',next(n for n in identity() if n.startswith(op.UPF+'-')))
    previous=before['status']['containerStatuses'][0]
    win.stop_access()
    kill=op.kube('exec',before['metadata']['name'],'--','pkill','-TERM','-x','oai_upf',required=False)
    deadline=time.monotonic()+150
    while True:
        current=win.get('pod',before['metadata']['name'])
        assert current['metadata']['uid']==before['metadata']['uid'],'Pod changed during container-restart check'
        statuses=current['status'].get('containerStatuses',[])
        if (len(statuses)==1 and statuses[0].get('ready') and statuses[0].get('containerID')!=previous['containerID']
                and statuses[0].get('restartCount',0)>previous['restartCount']):break
        if time.monotonic()>deadline:raise RuntimeError('Native UPF did not recover from an in-Pod container restart')
        time.sleep(2)
    win.start_access()
    report={'before':previous,'after':statuses[0],'samePodUid':True,
            'terminationCommand':{'code':kill.returncode,'stderr':kill.stderr},'runtime':observe(),'business':win.business()}
    write(op.ROOT/'container-restart.json',report)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['apply','verify','watchdog','rollback','close'])
    p.add_argument('--root',type=Path);p.add_argument('--marker')
    p.add_argument('--owner-pid',type=int);p.add_argument('--owner-start')
    args=p.parse_args();os.environ['KUBECONFIG']=str(Path.home()/'.kube/config')
    if args.action=='verify':print(json.dumps(observe()));return 0
    assert args.root and args.marker
    op.ROOT=args.root.resolve();op.MARKER=args.marker
    assert len(op.MARKER)==32 and all(c in '0123456789abcdef' for c in op.MARKER)
    if args.action=='watchdog':
        deadline=time.monotonic()+1200
        while win.GUARD.exists() and json.loads(win.GUARD.read_text()).get('marker')==op.MARKER:
            if (op.ROOT/'adopted.json').exists():return 0
            if not alive(args.owner_pid,args.owner_start) or time.monotonic()>deadline:
                if alive(args.owner_pid,args.owner_start):os.kill(args.owner_pid,signal.SIGTERM)
                process=op.ROOT/'measure-process.json'
                if process.exists():
                    handle=json.loads(process.read_text())
                    if alive(handle['pid'],handle['start']):os.killpg(handle['pid'],signal.SIGTERM)
                try:rollback()
                except Exception:traceback.print_exc()
                return 0
            time.sleep(2)
        return 0
    fd=os.open(Path.home()/'.work/cnf-planner-live.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if args.action=='close':
        assert (op.ROOT/'adopted.json').exists();observe();op.window();win.GUARD.unlink();return 0
    if args.action=='rollback':
        assert not win.GUARD.exists(),'Another maintenance window exists'
        # A successful adoption has no restored.json; an already rolled back
        # adoption must be inspected rather than used to overwrite later work.
        assert not (op.ROOT/'restored.json').exists(),'This rollback already completed'
        write(win.GUARD,{'marker':op.MARKER,'purpose':'explicit_native_baseline_rollback'})
        print(json.dumps(rollback()));return 0
    assert not win.GUARD.exists(),'Another maintenance window exists'
    profile,data=runtime.material()
    assert observe()['kind']=='free5gc-gtp5g','Apply is only for the original baseline'
    op.ROOT.mkdir(mode=0o700,parents=True,exist_ok=True);os.chmod(op.ROOT,0o700)
    backup=op.ROOT/'rollback';backup.mkdir(mode=0o700)
    for dep in win.DEPS:write(backup/('Deployment--'+dep+'.json'),win.get('deployment',dep))
    for cm in win.CMS:write(backup/(cm+'.json'),win.get('cm',cm))
    svc='free5gc-helm-free5gc-upf-upf-service';write(backup/(svc+'.json'),win.get('svc',svc))
    assert not op.kube('get','cm',profile['configMap'],'--ignore-not-found','-o','json').stdout.strip()
    write(op.ROOT/'before-business.json',win.business())
    write(win.GUARD,{'marker':op.MARKER,'purpose':'adopt_native_qos_development_baseline','root':str(op.ROOT),'createdAt':time.time()})
    log=(op.ROOT/'watchdog.log').open('x')
    watcher=subprocess.Popen([sys.executable,__file__,'watchdog','--root',str(op.ROOT),'--marker',op.MARKER,
        '--owner-pid',str(os.getpid()),'--owner-start',Path('/proc/self/stat').read_text().split()[21]],
        stdin=subprocess.DEVNULL,stdout=log,stderr=log,pass_fds=(fd,),start_new_session=True)
    write(op.ROOT/'watchdog-process.json',{'pid':watcher.pid,'start':Path('/proc/'+str(watcher.pid)+'/stat').read_text().split()[21]})
    worker=None;result={'adopted':False}
    def interrupted(signum,frame):raise RuntimeError('Adoption interrupted; rolling back')
    signal.signal(signal.SIGTERM,interrupted)
    try:
        win.stop_access()
        cm={'apiVersion':'v1','kind':'ConfigMap','metadata':{'namespace':'free5gc','name':profile['configMap'],
            'labels':{'r3-qos-window':op.MARKER,'r3-upf-baseline':profile['profileId']}},'data':data}
        q=subprocess.run(['kubectl','-n','free5gc','create','-f','-'],input=json.dumps(cm),capture_output=True,text=True,timeout=20)
        assert q.returncode==0,q.stderr
        smf=win.get('cm',win.CMS[0]);old=smf['data']['smfcfg.yaml'];block='                dnaiList:\n                  - mec\n'
        assert old.count(block)==1,'SMF configuration drift'
        smf['data']['smfcfg.yaml']=old.replace(block,'')
        op.kube('patch','cm',win.CMS[0],'--type=json','-p',json.dumps([{'op':'replace','path':'/data','value':smf['data']}]))
        op.switch(profile['image'],profile['sharedCapacityKbps'],True,profile['configMap'],profile['profileId'])
        win.ready(op.UPF);win.start_access();write(op.ROOT/'first-runtime.json',observe())
        restart_container()
        initial=identity();write(op.ROOT/'qualification-before-pods.json',initial)
        log=(op.ROOT/'qualification.log').open('x')
        worker=subprocess.Popen([sys.executable,str(SCRIPT/'measure-oai-native-qos.py'),'--out',str(op.ROOT/'qualification'),
            '--marker',op.MARKER,'--image',profile['image']],stdout=log,stderr=log,start_new_session=True)
        write(op.ROOT/'measure-process.json',{'pid':worker.pid,'start':Path('/proc/'+str(worker.pid)+'/stat').read_text().split()[21]})
        code=worker.wait(timeout=450);assert code==0,'Native QoS qualification failed'
        measured=json.loads((op.ROOT/'qualification/result.json').read_text())
        assert measured['ok'] and not measured['remainingApplicationPolicies']
        final=identity();assert initial==final,'Pods changed during qualification'
        write(op.ROOT/'qualification-after-pods.json',final)
        raw_initial=json.loads((op.ROOT/'qualification/initial.json').read_text())
        write(op.ROOT/'qualification/initial-public.json',{'sessions':raw_initial['sessions'],'podIdentity':initial})
        write(op.ROOT/'qualification-post-observation.json',{'podIdentity':final})
        audit=subprocess.run([sys.executable,str(SCRIPT/'audit-oai-native-qos.py'),'--run',str(op.ROOT/'qualification'),
            '--post-observation',str(op.ROOT/'qualification-post-observation.json'),'--out',str(op.ROOT/'qualification-audit.json')],
            capture_output=True,text=True,timeout=25)
        write(op.ROOT/'qualification-audit-command.json',{'code':audit.returncode,'stdout':audit.stdout,'stderr':audit.stderr})
        assert audit.returncode==0,'Independent native QoS audit failed'
        write(op.ROOT/'final-business.json',win.business())
        result={'adopted':True,'profileId':profile['profileId'],'runtime':observe(),'qualification':measured,
                'rollbackRoot':str(op.ROOT),'snapshotRestoreVerified':False,'at':time.time()}
        write(op.ROOT/'adopted.json',result)
        op.window();win.GUARD.unlink()
    except Exception as error:
        result.update(error=str(error),traceback=traceback.format_exc())
    finally:
        if worker and worker.poll() is None:
            os.killpg(worker.pid,signal.SIGTERM)
            try:worker.wait(timeout=10)
            except subprocess.TimeoutExpired:os.killpg(worker.pid,signal.SIGKILL);worker.wait()
        if not result['adopted']:
            try:rollback();result['rolledBack']=True
            except Exception as error:result.update(rolledBack=False,rollbackError=str(error),rollbackTraceback=traceback.format_exc())
        write(op.ROOT/'result.json',result);os.close(fd)
    print(json.dumps(result),flush=True)
    return 0 if result['adopted'] else 1


if __name__=='__main__':raise SystemExit(main())
