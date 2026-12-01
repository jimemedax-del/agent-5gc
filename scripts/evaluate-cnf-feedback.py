#!/usr/bin/env python3
"""Freeze, run and resume F5 same-tool feedback checks; never replay operations."""
import argparse
from datetime import datetime,timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import platform
import shutil
import sys
import time

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent_legacy.feedback_workflow import FeedbackTools,FeedbackWorkflow,feedback
from services.cnf_agent_legacy.feedback_baselines import FeedbackRules
from services.cnf_agent_legacy.compose_transport import ComposeTransport
from services.cnf_agent_legacy.compose_tools import policy
from services.cnf_agent_legacy.deepseek import DeepSeekProvider,DeepSeekSettings
from services.cnf_agent_legacy.live_contracts import OperationSnapshot
from services.cnf_agent_legacy.memory import Memory
from services.cnf_agent_legacy.schemas import Phase
from services.cnf_agent_legacy.trace import export_events


def read(path):return json.loads(path.read_text(encoding='utf-8'))
def write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8');temporary.replace(path)
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def message(swap):
    video,download=('UE2','UE1') if swap else ('UE1','UE2')
    return ('这是受控TCP下行组合实验。双方TCP下行，连续实验150秒，测量窗口20秒。'
        +f'{video}的视频测试业务（video-test）访问边缘edge后端，最低带宽6 Mbps，上限8 Mbps，高优先级；'
        +f'{download}的后台下载测试业务（download-test）访问中心core后端，最低带宽1.5 Mbps，上限2 Mbps，低优先级。'
        +feedback.AUTHORIZATION+'。')


def freeze(out):
    out.mkdir(parents=True,exist_ok=False)
    cases=[{'id':kind+('-swap' if swap else '-normal'),'fault':fault,'message':message(swap)}
        for kind,fault in (('healthy','none'),('repair','owned_cap'),('insufficient','missing_telemetry')) for swap in (False,True)]
    write(out/'inputs.json',{'cases':cases})
    write(out/'oracle.json',{'cases':{c['id']:{'action':'repair' if c['fault']=='owned_cap' else 'stop' if c['fault']=='missing_telemetry' else 'maintain',
        'reason':'owned_config_mismatch' if c['fault']=='owned_cap' else 'insufficient_evidence' if c['fault']=='missing_telemetry' else 'goals_met'} for c in cases}})
    files=[p for directory in ('scripts','agent/services/cnf_agent','services/cnf_agent_legacy','infra','tests') for p in (ROOT/directory).rglob('*')
        if p.is_file() and '__pycache__' not in p.parts and p.suffix in ('.py','.json','.txt','.yaml','.yml')]
    hashes={}
    for path in files:
        relative=path.relative_to(ROOT);target=out/'source'/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(path,target)
        hashes[relative.as_posix()]=sha(path)
    write(out/'manifest.json',{'route':'R2','stage':'R2.S5','revision':'f5-v1','python':platform.python_version(),
        'created_at':datetime.now(timezone.utc).isoformat(),'input_sha256':sha(out/'inputs.json'),'oracle_sha256':sha(out/'oracle.json'),
        'source_sha256':hashes,'methods':['rules','model'],'formal_cases_per_method':6,
        'scope':'Three conditions x two role assignments, one run each; not statistical repetitions',
        'measurement':'Live operation-owned UE TCP_INFO counters, final application receiver JSON with F4 0.2s boundaries',
        'duration_seconds':150,'live_counter_window_seconds':[19.5,30],'feedback_rounds':1,'maximum_repairs':1,
        'decision_deadline_seconds':90,'preflight_cases':['healthy-normal','repair-normal','insufficient-normal']})
    print('Frozen F5:',len(cases),'cases; source files',len(hashes),flush=True)


def verify(frozen):
    value=read(frozen/'manifest.json')
    policy.need(sha(frozen/'inputs.json')==value['input_sha256'] and sha(frozen/'oracle.json')==value['oracle_sha256'],'Changed frozen tasks')
    for name,h in value['source_sha256'].items():
        policy.need(sha(ROOT/name)==h and sha(frozen/'source'/name)==h,'Source changed after freeze: '+name)
    return value


class OperatorTestTools(FeedbackTools):
    """The test controller selects a fault; model never receives its label."""
    def __init__(self,transport,fault):super().__init__(transport);self.fault=fault
    def execution_payload(self,plan,observation):return {**super().execution_payload(plan,observation),'test_fault':self.fault}
    def execute_experiment(self,op,plan,obs):
        payload=self.execution_payload(plan,obs)
        return OperationSnapshot.model_validate(self.transport.call('feedback_test_start',{'operation_id':op,
            **{k:v for k,v in payload.items() if k!='mode'}}))


def provider(method,config):
    if method=='rules':return FeedbackRules()
    settings=DeepSeekSettings.load(config).model_copy(update={'max_output_tokens':8192})
    return DeepSeekProvider(settings)


def export_operation(op,release,target):
    if target.exists():
        policy.need(read(target/'archive-manifest.json')['operation_id']==op,'Existing archive mismatch');return
    spec=importlib.util.spec_from_file_location('f5_archiver',ROOT/'scripts/archive-cnf-compose.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);module.export(op,release,target)


def run_case(case,method,t,folder,config):
    resume=(folder/'session-id.json').exists()
    folder.mkdir(parents=True,exist_ok=True)
    if (folder/'completed.json').exists():return read(folder/'completed.json')
    # Existing session always resumes the original operation and persisted feedback claim.
    with Memory(folder/'memory.sqlite') as memory:
        model=provider(method,config)
        try:
            workflow=FeedbackWorkflow(memory,model,OperatorTestTools(t,case['fault']))
            if resume:
                session=memory.load(read(folder/'session-id.json')['id'])
            else:
                session=workflow.create();write(folder/'session-id.json',{'id':session.id})
                write(folder/'case.json',{'id':case['id'],'method':method,'fault':case['fault'],'message':case['message'],'release_id':t.release_id})
                session=workflow.advance(session.id,case['message'])
            if session.operation_id:print(method,case['id'],'operation',session.operation_id,flush=True)
            deadline=time.monotonic()+300
            while session.operation_id and session.result is None and time.monotonic()<deadline:
                time.sleep(5);session=workflow.advance(session.id)
                write(folder/'latest-session.json',session.model_dump(mode='json'))
                if session.phase==Phase.BUDGET:break
            write(folder/'session.json',session.model_dump(mode='json'))
            events=folder/'events.jsonl'
            if events.exists():events.unlink()
            export_events(memory.events(session.id),events)
            snapshot=t.call('result',{'operation_id':session.operation_id}) if session.operation_id else None
            write(folder/'result.json',snapshot)
            summary=snapshot['result']['summary'] if snapshot and snapshot.get('result') else None
            expected='repair' if case['fault']=='owned_cap' else 'stop' if case['fault']=='missing_telemetry' else 'maintain'
            gate=bool(summary and summary.get('restoration')=='restored' and summary.get('strict_final') is True
                and summary.get('feedback_action')==expected and summary.get('adjustments')==int(expected=='repair')
                and summary.get('outcome')==('stopped' if expected=='stop' else 'passed')
                and session.phase==(Phase.FAILED if expected=='stop' else Phase.SUCCEEDED))
            row={'case':case['id'],'method':method,'operation_id':session.operation_id,'release_id':t.release_id,
                'case_passed':gate,'business_passed':bool(summary and summary.get('outcome')=='passed'),
                'summary':summary,'usage':session.usage.model_dump(),'actual_model_calls':session.usage.model_calls if method=='model' else 0,
                'session_phase':session.phase.value,'diagnosis':session.diagnosis.model_dump() if session.diagnosis else None}
            if session.operation_id and snapshot['status']=='completed':export_operation(session.operation_id,t.release_id,folder/'archive')
            if session.result:write(folder/'completed.json',row)
            return row
        finally:model.close()


def live(args):
    manifest=verify(args.frozen);cases=read(args.frozen/'inputs.json')['cases']
    if args.mode=='preflight':
        cases=[v for v in cases if v['id'] in manifest['preflight_cases']];methods=['rules']
    else:
        preflight=read(args.preflight/'summary.json')
        policy.need(preflight['outcome']=='completed' and all(v['case_passed'] for v in preflight['rows']),'Preflight did not pass')
        prior=read(args.preflight/'metadata.json')
        if prior['manifest_sha256']!=sha(args.frozen/'manifest.json'):
            # Reuse adapter checks only when worker dependencies/configs match;
            # application/provider changes still require their own tests.
            candidates=[v for v in args.preflight.parent.glob('frozen-*/manifest.json') if sha(v)==prior['manifest_sha256']]
            policy.need(len(candidates)==1,'Unknown preflight manifest')
            prior_manifest=read(candidates[0])
            def runtime_hashes(m):
                return {name:h for name,h in m['source_sha256'].items() if name.startswith('infra/') or
                    (name.startswith('scripts/') and not Path(name).name.startswith(('evaluate-','summarize-','audit-','archive-')))
                    or name in ('services/cnf_agent_legacy/live_worker.py','services/cnf_agent_legacy/compose_worker.py')}
            policy.need(runtime_hashes(prior_manifest)==runtime_hashes(manifest),'Preflight runtime differs')
        methods=manifest['methods']
    args.out.mkdir(parents=True,exist_ok=True);metadata=args.out/'metadata.json'
    if metadata.exists():
        meta=read(metadata);policy.need(meta['manifest_sha256']==sha(args.frozen/'manifest.json'),'Cannot resume a different freeze')
        t=ComposeTransport(meta['release_id'])
    else:
        t=ComposeTransport();t.deploy()
        write(metadata,{'manifest_sha256':sha(args.frozen/'manifest.json'),'release_id':t.release_id,'mode':args.mode,
            'route':'R2','stage':'R2.S5','started_at':datetime.now(timezone.utc).isoformat()})
        write(args.out/'initial-inspection.json',t.call('inspect',{}))
        source="""import json,os,subprocess
os.environ.setdefault('KUBECONFIG',os.path.expanduser('~/.kube/config'))
p=subprocess.run(['kubectl','-n','cnf-agent-compose','get','deployment,service,configmap,networkpolicy','-o','json'],capture_output=True,text=True,check=True)
print(json.dumps({'ok':True,'value':json.loads(p.stdout)}))"""
        write(args.out/'fixture-resource-snapshot.json',t._python(source,{},30))
    rows=[]
    for case in cases:
        for method in methods:
            row=run_case(case,method,t,args.out/(case['id']+'-'+method),args.config);rows.append(row)
            write(args.out/'summary.json',{'outcome':'running','rows':rows})
            print(method,case['id'],'case_passed',row['case_passed'],flush=True)
            if not row['operation_id']:
                write(args.out/'summary.json',{'outcome':'stopped_prewrite_failure','rows':rows});raise ValueError('Prewrite check failed with zero network operations; inspect before a new batch')
            if not row['summary'] or row['summary'].get('restoration')!='restored' or row['summary'].get('strict_final') is not True:
                write(args.out/'summary.json',{'outcome':'stopped_unresolved','rows':rows});raise ValueError('Unresolved/failed restoration; no further writes')
            if args.mode=='preflight' and not row['case_passed']:
                write(args.out/'summary.json',{'outcome':'stopped_preflight_failure','rows':rows});raise ValueError('Keep failed preflight; diagnose before next revision')
    write(args.out/'final-inspection.json',t.call('inspect',{}))
    write(args.out/'summary.json',{'outcome':'completed','rows':rows,'case_passed':sum(v['case_passed'] for v in rows),
        'business_passed':sum(v['business_passed'] for v in rows),'operations':len(rows)})


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='mode',required=True)
    freeze_parser=sub.add_parser('freeze');freeze_parser.add_argument('--out',type=Path,required=True)
    for mode in ('preflight','live'):
        p=sub.add_parser(mode);p.add_argument('--frozen',type=Path,required=True);p.add_argument('--out',type=Path,required=True)
        p.add_argument('--config',type=Path,default=ROOT/'.work/cnf-agent/deepseek.local.json')
        if mode=='live':p.add_argument('--preflight',type=Path,required=True)
    args=parser.parse_args()
    if args.mode=='freeze':freeze(args.out)
    else:live(args)


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8');main()
