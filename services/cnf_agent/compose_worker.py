"""VM1 composition RPC. One-shot receipts reuse the existing detached worker core."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[2]
WORK=Path.home()/'.work/cnf-agent-compose'


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


jobs=load('compose_job_core',Path(__file__).with_name('live_worker.py'))
jobs.OPERATIONS=WORK/'operations'


def runtime():
    os.environ.setdefault('KUBECONFIG',str(Path.home()/'.kube/config'))
    return load('compose_runtime',ROOT/'scripts/cnf-compose-runtime.py')


def run_operation(operation_id):
    folder=jobs.operation_path(operation_id)
    receipt=jobs.read(folder/'receipt.json')
    with (folder/'started').open('x'):pass
    payload=receipt['payload'];error=None;summary={'outcome':'unknown','restoration':'unknown'}
    try:
        r=runtime()
        if payload['mode']=='feedback':
            feedback=load('feedback_runtime',ROOT/'scripts/cnf-feedback-runtime.py')
            summary=feedback.run(folder,payload['requests'],payload['observation'],payload['plan'],operation_id,
                payload['authorization'],test_fault=payload.get('test_fault','none'))
        elif payload['mode'] in ('online','online_fault'):
            online=load('compose_online',ROOT/'scripts/cnf-compose-online.py')
            summary=online.run(folder,payload['requests'],payload['observation'],payload['plan'],operation_id,
                               payload['grant'],fault_partial=payload['mode']=='online_fault')
        else:
            summary=r.run(folder/'execution',payload['requests'],payload['observation'],payload['plan'],operation_id,
                          unshaped=payload['mode']=='unshaped_preflight')
    except Exception as exc:
        error=type(exc).__name__+': '+str(exc)
    jobs.write(folder/'result.json',{'payload_hash':receipt['payload_hash'],'plan_ref':payload['plan']['plan_ref'],
                                   'summary':summary,'error':error})


def rpc(request):
    command,args=request['command'],request['arguments']
    if command=='result' and set(args)=={'operation_id'}:
        return jobs.query(args['operation_id'])
    if command=='execute' and set(args)=={'operation_id','requests','observation','plan','mode'}:
        if args['mode'] not in ('compose','unshaped_preflight'):raise ValueError('Unsupported operation mode')
        payload={k:args[k] for k in ('requests','observation','plan','mode')}
        return jobs.start(args['operation_id'],payload,worker_path=__file__)
    if command=='online_start' and set(args)=={'operation_id','requests','observation','plan','mode','grant'}:
        if args['mode'] not in ('online','online_fault'):raise ValueError('Unsupported online mode')
        return jobs.start(args['operation_id'],{k:v for k,v in args.items() if k!='operation_id'},worker_path=__file__)
    if command in ('feedback_start','feedback_test_start'):
        expected={'operation_id','requests','observation','plan','authorization'}
        if command=='feedback_test_start':expected.add('test_fault')
        if set(args)!=expected:raise ValueError('Unsupported feedback start arguments')
        feedback=load('feedback_validation',ROOT/'scripts/cnf-feedback-runtime.py')
        feedback.q.validate_goals(args['requests'])
        feedback.need(args['authorization']==feedback.q.AUTHORIZATION,'Feedback authorization required')
        if command=='feedback_test_start':
            feedback.need(args['test_fault'] in ('none','owned_cap','missing_telemetry'),'Unsupported controlled fault')
        return jobs.start(args['operation_id'],{'mode':'feedback',**{k:v for k,v in args.items() if k!='operation_id'}},worker_path=__file__)
    if command in ('feedback_observe','feedback_submit'):
        feedback=load('feedback_rpc',ROOT/'scripts/cnf-feedback-runtime.py')
        folder=jobs.operation_path(args['operation_id'])
        if command=='feedback_observe' and set(args)=={'operation_id'}:
            if not (folder/'feedback-state.json').exists():return {'status':'sampling'}
            return feedback.observe(folder)
        if command=='feedback_submit' and set(args)=={'operation_id','decision','observation','plan'}:
            return feedback.submit(folder,**args)
        raise ValueError('Unsupported feedback arguments')
    if command in ('online_observe','online_update'):
        online=load('compose_online_rpc',ROOT/'scripts/cnf-compose-online.py')
        folder=jobs.operation_path(args['operation_id'])
        if command=='online_observe' and set(args)=={'operation_id'}:return online.observe(folder)
        if command=='online_update' and set(args)=={'operation_id','requests','observation','plan'}:
            return online.submit(folder,**args)
        raise ValueError('Unsupported online arguments')
    r=runtime()
    if command=='inspect' and not args:
        return r.inspect(WORK/'inspections'/uuid4().hex)
    if command=='preview' and set(args)=={'requests','observation'}:
        return r.p.plan(args['requests'],args['observation'])
    if command=='online_preview' and set(args)=={'requests','observation'}:
        return r.p.plan(args['requests'],args['observation'],shared=True)
    raise ValueError('Unsupported composition RPC')


def main():
    if sys.platform!='linux':raise ValueError('VM1 only')
    if len(sys.argv)==3 and sys.argv[1]=='--run':
        run_operation(sys.argv[2]);return
    try:
        with contextlib.redirect_stdout(io.StringIO()):value=rpc(json.load(sys.stdin))
        result={'ok':True,'value':value}
    except Exception as error:
        result={'ok':False,'code':type(error).__name__+': '+str(error)}
    print(json.dumps(result,ensure_ascii=False,allow_nan=False))


if __name__=='__main__':main()
