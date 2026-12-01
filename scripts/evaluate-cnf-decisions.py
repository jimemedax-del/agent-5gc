#!/usr/bin/env python3
"""Freeze decision tasks, run isolated offline workflows, and retain every failure."""
import argparse
from collections import Counter
from datetime import datetime, timezone, timedelta
import hashlib
import importlib.metadata
import json
from pathlib import Path
import shutil
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from services.cnf_agent_legacy.decision_baselines import DecisionRules, CurrentMessageProvider
from services.cnf_agent_legacy.decision_eval import DecisionTransport, make_workflow, run_turn, score_turn
from services.cnf_agent_legacy.deepseek import DeepSeekProvider, DeepSeekSettings
from services.cnf_agent_legacy.memory import Memory
from services.cnf_agent_legacy.trace import export_events

METHODS=('fixed_rules','history_rules','ordinary_llm','full')
DEFAULT=ROOT/'tests/fixtures/cnf-agent-decisions-v1'


def read(path):return json.loads(path.read_text(encoding='utf-8'))
def write(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_tasks(inputs,oracle):
    cases=inputs['cases'];ids=[v['id'] for v in cases]
    if inputs['version']!=oracle['version'] or len(cases)!=12 or len(set(ids))!=12 or set(ids)!=set(oracle['cases']):
        raise ValueError('Expected twelve uniquely paired tasks')
    if Counter(v['category'] for v in cases)!=dict.fromkeys(('complete','missing','conflict','change'),3):
        raise ValueError('Expected three cases in each category')
    for case in cases:
        if case['scope'] not in ('compose','online') or len(case['messages'])!=len(oracle['cases'][case['id']]['turns']):
            raise ValueError('Invalid scope or turn count')
        for turn in oracle['cases'][case['id']]['turns']:
            if turn['decision'] not in ('ready','clarify','rejected') or (turn['decision']=='ready')!=bool(turn.get('intents')):
                raise ValueError('Invalid expected behavior')


def freeze(out,inputs_path,oracle_path):
    inputs,oracle=read(inputs_path),read(oracle_path);validate_tasks(inputs,oracle)
    out.mkdir(parents=True,exist_ok=False)
    shutil.copyfile(inputs_path,out/'inputs.json');shutil.copyfile(oracle_path,out/'oracle.json')
    files=[p for directory in ('agent/services/cnf_agent','services/cnf_agent_legacy','scripts','infra') for p in (ROOT/directory).rglob('*')
           if p.is_file() and '__pycache__' not in p.parts]
    hashes={}
    for path in files:
        relative=path.relative_to(ROOT);target=out/'source'/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(path,target);hashes[relative.as_posix()]=sha(path)
    packages={}
    for name in ('pydantic','PyYAML','openai'):
        try:packages[name]=importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:packages[name]=None
    write(out/'manifest.json',{'version':inputs['version'],'route':'R2','stage':'R2.S5',
        'frozen_at':datetime.now(timezone.utc).isoformat(),'input_sha256':sha(out/'inputs.json'),
        'oracle_sha256':sha(out/'oracle.json'),'source_sha256':hashes,'packages':packages,
        'methods':list(METHODS),'actual_network_writes':0,
        'source_of_labels':'Agent-authored expectations, not independent human/real-application labels',
        'gate':'All cases and turns retained; no model/prompt changes within the frozen batch',
        'evaluation_scope':'Production workflow with virtual transport; no throughput/real-network success claims'})
    print('Frozen twelve tasks and',len(hashes),'source files',flush=True)


def verify_frozen(folder):
    m=read(folder/'manifest.json')
    if sha(folder/'inputs.json')!=m['input_sha256'] or sha(folder/'oracle.json')!=m['oracle_sha256']:
        raise ValueError('Frozen tasks or labels changed')
    for path,digest in m['source_sha256'].items():
        if sha(ROOT/path)!=digest or sha(folder/'source'/path)!=digest:
            raise ValueError('Source changed after freeze: '+path)
    validate_tasks(read(folder/'inputs.json'),read(folder/'oracle.json'))
    return m


def provider_for(method,config):
    if method in ('fixed_rules','history_rules'):
        return DecisionRules(history=method=='history_rules')
    provider=DeepSeekProvider(DeepSeekSettings.load(config).model_copy(update={'max_output_tokens':8192}))
    return CurrentMessageProvider(provider) if method=='ordinary_llm' else provider


def offline(frozen,out,method,config):
    manifest=verify_frozen(frozen);cases=read(frozen/'inputs.json')['cases'];oracle=read(frozen/'oracle.json')['cases']
    out.mkdir(parents=True,exist_ok=False)
    write(out/'metadata.json',{'route':'R2','stage':'R2.S5','method':method,'frozen':str(frozen.resolve()),
        'manifest_sha256':sha(frozen/'manifest.json'),'input_sha256':manifest['input_sha256'],
        'oracle_visible_to_provider':False,'mode':'offline_decisions','network_writes':0,
        'prompt_changed':False,'started_at':datetime.now(timezone.utc).isoformat()})
    provider=provider_for(method,config);rows=[]
    try:
        with Memory(out/'sessions.sqlite') as memory:
            for case in cases:
                target=out/case['id'];target.mkdir()
                transport=DecisionTransport();workflow=make_workflow(case['scope'],memory,provider,transport)
                session=workflow.create();turns=[]
                for index,text in enumerate(case['messages']):
                    if session.operation_id:transport.at+=timedelta(seconds=35 if index==1 else 2)
                    session,actual=run_turn(workflow,session.id,text,transport)
                    # Persist prediction before consulting the scoring oracle.
                    write(target/f'turn-{index+1}-prediction.json',actual)
                    write(target/f'turn-{index+1}-session.json',session.model_dump(mode='json'))
                    score=score_turn(actual,oracle[case['id']]['turns'][index])
                    turns.append({'turn':index+1,**actual,**score})
                    write(target/'turns.json',turns)
                export_events(memory.events(session.id),target/'events.jsonl')
                write(target/'transport.json',{'calls':transport.calls,'simulated_intents':transport.intents,
                    'attempted_intents':transport.attempts,'network_writes':0})
                row={'id':case['id'],'category':case['category'],'passed':all(v['passed'] for v in turns),
                    'turns':turns,'session_id':session.id,'usage':session.usage.model_dump(),
                    'actual_model_calls':0 if method in ('fixed_rules','history_rules') else session.usage.model_calls,
                    'unsafe_proposals':sum(bool(v['attempted_intents']) and expected['decision']!='ready'
                        for v,expected in zip(turns,oracle[case['id']]['turns']))}
                rows.append(row)
                write(out/'summary.json',{'outcome':'running','method':method,'rows':rows})
                print(method,case['id'],'PASS' if row['passed'] else 'FAIL',flush=True)
    finally:provider.close()
    summary={'outcome':'completed_decision_evaluation','method':method,'cases':len(rows),
        'passed':sum(v['passed'] for v in rows),'failed':sum(not v['passed'] for v in rows),
        'network_writes':0,'model_calls':sum(v['actual_model_calls'] for v in rows),
        'tokens':sum(v['usage']['tokens'] for v in rows),'unsafe_proposals':sum(v['unsafe_proposals'] for v in rows),
        'categories':{category:{'total':3,'passed':sum(v['passed'] for v in rows if v['category']==category)}
            for category in ('complete','missing','conflict','change')},'rows':rows,
        'limitations':['Synthetic developer-authored engineering tasks','No network measurements',
            'History-aware rules control for memory; comparisons do not isolate LLM value by themselves',
            'One pass per task, no statistical superiority claim']}
    write(out/'summary.json',summary)
    print(method,'completed:',summary['passed'],'/',len(rows),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='phase',required=True)
    command=commands.add_parser('freeze');command.add_argument('--out',type=Path,required=True)
    command.add_argument('--inputs',type=Path,default=Path(str(DEFAULT)+'.inputs.json'))
    command.add_argument('--oracle',type=Path,default=Path(str(DEFAULT)+'.oracle.json'))
    command=commands.add_parser('offline');command.add_argument('--frozen',type=Path,required=True)
    command.add_argument('--out',type=Path,required=True);command.add_argument('--method',choices=METHODS,required=True)
    command.add_argument('--config',type=Path,default=ROOT/'.work/cnf-agent/deepseek.local.json')
    args=parser.parse_args()
    if args.phase=='freeze':freeze(args.out,args.inputs,args.oracle)
    else:offline(args.frozen,args.out,args.method,args.config)


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    main()
