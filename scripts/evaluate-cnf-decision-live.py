#!/usr/bin/env python3
"""Fixed representative live checks, admitted only by the frozen offline batch.

One remote operation per admitted case/method. Failed or unknown restoration
stops the batch; a lost acknowledgement is never a reason to start again.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent.legacy.compose_transport import ComposeTransport
from services.cnf_agent.legacy.compose_tools import ComposeTools
from services.cnf_agent.legacy.compose_workflow import ComposeWorkflow
from services.cnf_agent.legacy.online_workflow import OnlineWorkflow, OnlineTools
from services.cnf_agent.runtime.memory import Memory
from services.cnf_agent.runtime.schemas import Phase
from services.cnf_agent.legacy.trace import export_events

def load(name,filename):
    spec=importlib.util.spec_from_file_location(name,ROOT/'scripts'/filename)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

evaluation=load('decision_live_evaluation','evaluate-cnf-decisions.py')
archiver=load('decision_live_archive','archive-cnf-compose.py')
SELECTION=('complete-2','missing-1','change-1')


def run_case(case,oracle,method,t,folder,db,config):
    folder.mkdir(exist_ok=False)
    provider=evaluation.provider_for(method,config)
    workflow_class,tools_class=(ComposeWorkflow,ComposeTools) if case['scope']=='compose' else (OnlineWorkflow,OnlineTools)
    with Memory(db) as memory:
        workflow=workflow_class(memory,provider,tools_class(t));session=workflow.create()
        evaluation.write(folder/'identity.json',{'session_id':session.id,'method':method,'case':case['id']})
        turn_rows=[];scheduler_queries=0
        try:
            for index,text in enumerate(case['messages']):
                if session.operation_id:
                    if case['scope']!='online':raise ValueError('Unexpected post-start compose message')
                    started=time.monotonic()
                    while True:
                        scheduler_queries+=1
                        try:
                            observation=t.call('online_observe',{'operation_id':session.operation_id})
                            evaluation.write(folder/f'event-{index}-observation.json',observation);break
                        except Exception:
                            if time.monotonic()-started>80 or scheduler_queries>=12:raise
                            time.sleep(5)
                session=workflow.advance(session.id,text)
                evaluation.write(folder/f'turn-{index+1}-session.json',session.model_dump(mode='json'))
                actual={'decision':'ready' if session.operation_id and session.phase==Phase.EXECUTING else
                        ('clarify' if session.phase==Phase.WAITING else session.phase.value),
                    'goals':tools_class.batch(session.requirement) if session.requirement else [],
                    'notes':list(session.notes)}
                expected=oracle['turns'][index]
                turn_rows.append({'turn':index+1,**actual,'matches_expected_decision':actual['decision']==expected['decision'],
                    'matches_expected_goals':'goals' not in expected or actual['goals']==sorted(expected['goals'],key=lambda v:v['user_slot'])})
                evaluation.write(folder/'turns.json',turn_rows)
                if session.operation_id:print(method,case['id'],'operation',session.operation_id,flush=True)
                elif session.phase not in (Phase.WAITING,):break
        finally:
            provider.close();workflow.provider=None
        deadline=time.monotonic()+260
        while session.operation_id and session.result is None and time.monotonic()<deadline:
            time.sleep(8 if case['scope']=='online' else 3)
            session=workflow.advance(session.id)
            evaluation.write(folder/'latest-session.json',session.model_dump(mode='json'))
            if session.phase==Phase.BUDGET:break
        evaluation.write(folder/'session.json',session.model_dump(mode='json'))
        export_events(memory.events(session.id),folder/'events.jsonl')
        snapshot=t.call('result',{'operation_id':session.operation_id}) if session.operation_id else None
        evaluation.write(folder/'result.json',snapshot)
        restored=bool(session.result and session.result.restoration=='restored')
        row={'case':case['id'],'method':method,'operation_id':session.operation_id,'session_id':session.id,
            'release_id':t.release_id,'scope':case['scope'],'turns':turn_rows,'usage':session.usage.model_dump(),
            'actual_model_calls':0 if method in ('fixed_rules','history_rules') else session.usage.model_calls,
            'scheduler_queries':scheduler_queries,
            'summary':snapshot['result']['summary'] if snapshot and snapshot.get('result') else None,
            'outcome':'passed' if session.phase==Phase.SUCCEEDED and all(v['matches_expected_decision'] and v['matches_expected_goals'] for v in turn_rows)
                and len(turn_rows)==len(case['messages']) else 'failed',
            'restoration':session.result.restoration if session.result else 'not_started' if not session.operation_id else 'unknown'}
        return row,restored


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frozen',type=Path,required=True);parser.add_argument('--decision-root',type=Path,required=True)
    parser.add_argument('--batch-prefix',default='v2-');parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--config',type=Path,default=ROOT/'.work/cnf-agent/deepseek.local.json')
    args=parser.parse_args();manifest=evaluation.verify_frozen(args.frozen)
    cases={v['id']:v for v in evaluation.read(args.frozen/'inputs.json')['cases']}
    oracle=evaluation.read(args.frozen/'oracle.json')['cases'];methods=evaluation.METHODS
    # Select by predeclared representative slots, then gate every method by its
    # entire offline case. Do not replace a failed representative with an easier one.
    plan=[]
    for case_id in SELECTION:
        for method in methods:
            offline=args.decision_root/(args.batch_prefix+method)
            meta=evaluation.read(offline/'metadata.json');summary=evaluation.read(offline/'summary.json')
            if meta['manifest_sha256']!=evaluation.sha(args.frozen/'manifest.json') or summary['outcome']!='completed_decision_evaluation':
                raise ValueError('Incomplete or differently frozen offline gate')
            row=next(v for v in summary['rows'] if v['id']==case_id)
            plan.append({'case':case_id,'method':method,'admitted':row['passed']})
    args.out.mkdir(parents=True,exist_ok=False)
    evaluation.write(args.out/'selection.json',{'policy':'Fixed representative slots, no replacement after a failed offline gate','rows':plan})
    t=ComposeTransport();t.deploy()
    evaluation.write(args.out/'metadata.json',{'route':'R2','stage':'R2.S5','frozen_manifest':str(args.frozen.resolve()),
        'release_id':t.release_id,'started_at':datetime.now(timezone.utc).isoformat(),'independent_samples':False,
        'selection':list(SELECTION),'offline_input_sha256':manifest['input_sha256']})
    inspection=t.call('inspect',{});evaluation.write(args.out/'initial-inspection.json',inspection)
    source="""import json,os,subprocess
os.environ.setdefault('KUBECONFIG',os.path.expanduser('~/.kube/config'))
p=subprocess.run(['kubectl','-n','cnf-agent-compose','get','deployment,service,configmap,networkpolicy','-o','json'],capture_output=True,text=True,check=True)
print(json.dumps({'ok':True,'value':json.loads(p.stdout)}))"""
    evaluation.write(args.out/'fixture-resource-snapshot.json',t._python(source,{},30))
    rows=[]
    for item in plan:
        if not item['admitted']:
            rows.append({**item,'outcome':'not_admitted','operation_id':None});continue
        case=cases[item['case']];method=item['method'];folder=args.out/(item['case']+'-'+method)
        row,restored=run_case(case,oracle[item['case']],method,t,folder,args.out/'sessions.sqlite',args.config)
        rows.append(row);evaluation.write(args.out/'summary.json',{'outcome':'running','rows':rows})
        if row['operation_id']:
            archiver.export(row['operation_id'],t.release_id,args.out/'archives'/row['operation_id'])
        print(method,item['case'],row['outcome'],flush=True)
        if row['operation_id'] and not restored:
            evaluation.write(args.out/'summary.json',{'outcome':'stopped_unresolved_restoration','rows':rows})
            raise ValueError('Restoration failed/unknown; no further live writes')
        if not row['operation_id']:
            evaluation.write(args.out/'summary.json',{'outcome':'stopped_prewrite_failure','rows':rows})
            raise ValueError('Live readiness/decision failed before start; retain evidence and inspect before further writes')
    final=t.call('inspect',{});evaluation.write(args.out/'final-inspection.json',final)
    evaluation.write(args.out/'summary.json',{'outcome':'completed_representative_checks','rows':rows,
        'attempted':sum(v.get('operation_id') is not None for v in rows),
        'passed':sum(v['outcome']=='passed' for v in rows),
        'not_admitted':sum(v['outcome']=='not_admitted' for v in rows)})


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8');main()
