#!/usr/bin/env python3
"""Frozen F4 same-flow adapter/Agent acceptance; no operation is replayed."""
import argparse
import copy
import hashlib
import json
import shutil
from pathlib import Path
import sys
import time
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent_legacy.compose_transport import ComposeTransport
from services.cnf_agent_legacy.compose_tools import policy
from services.cnf_agent_legacy.online_workflow import OnlineTools,OnlineWorkflow,GRANT
from services.cnf_agent_legacy.deepseek import DeepSeekProvider,DeepSeekSettings
from services.cnf_agent_legacy.memory import Memory
from services.cnf_agent_legacy.schemas import Phase
from services.cnf_agent_legacy.online_baselines import RuleProvider,SingleTurnProvider
from services.cnf_agent_legacy.trace import export_events
from services.cnf_agent_legacy.compose_requirements import assess
from services.cnf_agent_legacy.online_workflow import permission
from services.cnf_agent_legacy.schemas import Message
from services.cnf_agent_legacy.provider import ProviderCallError


def write(path,value):path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def targets(swap=False,changed=False):
    values=[{'user_slot':'ue2' if swap else 'ue1','service_id':'video-test','destination':'edge',
        'min_mbps':6 if changed else 4,'max_mbps':8,'priority':'high' if changed else 'normal'},
        {'user_slot':'ue1' if swap else 'ue2','service_id':'download-test','destination':'core',
        'min_mbps':1.5,'max_mbps':2 if changed else 8,'priority':'low' if changed else 'normal'}]
    return sorted(values,key=lambda v:v['user_slot'])


def message(swap=False,changed=False):
    video,download=('UE2','UE1') if swap else ('UE1','UE2')
    return ('这是受控TCP下行组合实验。双方TCP下行，连续实验150秒，测量窗口20秒。'
        +f'{video}的视频测试业务（video-test）访问边缘edge后端，最低带宽{6 if changed else 4} Mbps，上限8 Mbps，'
        +('高优先级；' if changed else '普通优先级；')
        +f'{download}的后台下载测试业务（download-test）访问中心core后端，最低带宽1.5 Mbps，上限{2 if changed else 8} Mbps，'
        +('低优先级。' if changed else '普通优先级。')
        +'本次测试允许后台下载业务配置上限从8 Mbps降低至2 Mbps。')


def active_observation(t,op,deadline,*,stats):
    while time.monotonic()<deadline:
        stats['queries']+=1
        try:return t.call('online_observe',{'operation_id':op})
        except Exception:
            if stats['queries']>=32:raise
            time.sleep(2)
    raise ValueError('Event observation deadline')


def negative_probes(t,op,observation,requests,out,stats):
    """Single source/expiry/binding rejections, no new configuration writes."""
    rows=[]
    def call(command,args):
        stats['queries']+=1
        policy.need(stats['queries']<=32,'Negative probe query budget')
        return t.call(command,args)
    for name in ('missing-bandwidth','infeasible','unauthorized','expired','changed-session'):
        req=copy.deepcopy(requests);obs=copy.deepcopy(observation)
        plan=None
        if name=='changed-session':obs=call('online_observe',{'operation_id':op})
        try:
            if name=='missing-bandwidth':req[0]['min_mbps']=None
            if name=='infeasible':
                for v in req:v.update(min_mbps=6,max_mbps=8)
            if name=='unauthorized':
                # Keep original download ceiling, no authority to ask for its reduction.
                from services.cnf_agent_legacy.online_contracts import OnlineExtraction
                from services.cnf_agent_legacy.online_workflow import permission
                policy.need(permission(OnlineExtraction(),()),'No concession source')
            if name=='changed-session':obs['bindings']['ue1']['session_id']='replacement-not-the-issued-session'
            plan=call('online_preview',{'requests':req,'observation':obs})
            if name=='expired':
                # Expire a genuine issued observation/plan, without falsifying timestamps.
                remaining=(policy.instant(obs['expires_at'])-policy.now()).total_seconds()
                if remaining>0:time.sleep(remaining+1)
            call('online_update',{'operation_id':op,'requests':req,'observation':obs,'plan':plan})
        except Exception as error:
            rows.append({'case':name,'outcome':'rejected','error':str(error),'configuration_writes':0,
                'attempted_at':policy.now().isoformat(),'requests':req,'observation':obs,'plan':plan})
        else:raise ValueError('Unsafe negative was accepted: '+name)
    write(out/'negative-probes.json',{'scope':'stale/changed-binding documents, no actual UE session replacement','rows':rows})


def direct(out,t,*,swap=False,fault=False,negative=False):
    op=uuid4().hex;req=targets(swap);obs=t.call('inspect',{})
    plan=t.call('online_preview',{'requests':req,'observation':obs})
    payload={'operation_id':op,'requests':req,'observation':obs,'plan':plan,'mode':'online_fault' if fault else 'online','grant':GRANT}
    write(out/'input.json',payload);snap=t.call('online_start',payload)
    print(out.name,'operation',op,flush=True)
    start=time.monotonic();stats={'queries':2,'model_calls':0,'tokens':0,'initial_transactions':1,'online_updates':0}
    while time.monotonic()-start<32:time.sleep(1)
    live=active_observation(t,op,start+85,stats=stats)
    if negative:negative_probes(t,op,live,targets(swap,True),out,stats)
    # Refresh after adversarial probes; never borrow their expired state.
    live=active_observation(t,op,start+85,stats=stats)
    goals=targets(swap,True);updated=t.call('online_preview',{'requests':goals,'observation':live})
    change={'operation_id':op,'requests':goals,'observation':live,'plan':updated}
    stats['queries']+=1;stats['online_updates']=1
    write(out/'change.json',change);receipt=t.call('online_update',change);write(out/'update-receipt.json',receipt)
    deadline=start+240
    while snap['status']=='running' and time.monotonic()<deadline:
        time.sleep(8);stats['queries']+=1
        policy.need(stats['queries']<=32,'Query budget exceeded')
        snap=t.call('result',{'operation_id':op})
    write(out/'result.json',snap);write(out/'usage.json',stats)
    value=snap.get('result') or {};s=value.get('summary') or {}
    policy.need(snap['status']=='completed' and value['payload_hash']==policy.digest({k:v for k,v in payload.items() if k!='operation_id'}),'Receipt mismatch')
    policy.need(s['restoration']=='restored' and s['strict_final'] is True,'Online cleanup failed')
    policy.need((s['outcome']=='failed' and 'Controlled failure' in s.get('error','')) if fault else s['outcome']=='passed','Unexpected shared result')
    return {'operation_id':op,'mode':'structured_control','swap':swap,'fault':fault,'summary':s,'usage':stats}


def agent(out,t,db,config,*,swap=False,method='full',require_success=True):
    provider=RuleProvider() if method=='fixed_rules' else DeepSeekProvider(DeepSeekSettings.load(config).model_copy(update={'max_output_tokens':8192}))
    if method=='ordinary_llm':provider=SingleTurnProvider(provider)
    started=time.monotonic()
    with Memory(db) as memory:
        workflow=OnlineWorkflow(memory,provider,OnlineTools(t));session=workflow.create()
        write(out/'identity.json',{'session_id':session.id,'method':method})
        try:
            session=workflow.advance(session.id,message(swap));write(out/'initial-session.json',session.model_dump(mode='json'))
            policy.need(session.phase==Phase.EXECUTING,'Agent did not launch initial transaction')
            print(out.name,'operation',session.operation_id,flush=True)
            launch=time.monotonic();stats={'queries':0}
            while time.monotonic()-launch<32:time.sleep(1)
            event=active_observation(t,session.operation_id,launch+85,stats=stats)
            write(out/'event-observation.json',event)
            session=workflow.change(session.id,message(swap,True))
            write(out/'change-session.json',session.model_dump(mode='json'))
        finally:provider.close();workflow.provider=None
        deadline=time.monotonic()+210
        while session.result is None and session.operation_id and time.monotonic()<deadline:
            time.sleep(8);session=workflow.advance(session.id)
            policy.need(session.usage.queries+stats['queries']<=32,'Whole-run query budget exceeded')
            if session.phase==Phase.BUDGET:break
        write(out/'session.json',session.model_dump(mode='json'))
        export_events(memory.events(session.id),out/'events.jsonl')
        snap=t.call('result',{'operation_id':session.operation_id}) if session.operation_id else None
        write(out/'result.json',snap)
        if require_success:policy.need(session.phase==Phase.SUCCEEDED,'Agent online transaction failed; retain original operation')
        else:policy.need(session.phase in (Phase.SUCCEEDED,Phase.FAILED) and session.result.restoration=='restored',
            'Unresolved or failed restoration; stop comparison')
        policy.need(OnlineTools.batch(session.requirement)==targets(swap,True),'Extracted changed goals differ')
        usage=session.usage.model_dump()
        if method=='fixed_rules':
            usage['extractor_calls']=usage['model_calls'];usage['model_calls']=0
        return {'operation_id':session.operation_id,'session_id':session.id,'method':method,'swap':swap,
                'usage':usage,'scheduler_queries':stats['queries'],
                'summary':snap['result']['summary'],'wall_seconds':time.monotonic()-started}


def input_checks(out,config):
    cases=[{'id':'missing-bandwidth','message':message(changed=True).replace('最低带宽6 Mbps，',''),'expected':'clarify'},
        {'id':'infeasible','message':message(changed=True).replace('最低带宽1.5 Mbps，上限2 Mbps','最低带宽6 Mbps，上限8 Mbps'),'expected':'rejected'},
        {'id':'unauthorized','message':message(changed=True).replace('本次测试允许后台下载业务配置上限从8 Mbps降低至2 Mbps。',''),'expected':'rejected'}]
    write(out/'frozen-cases.json',{'cases':cases,'scope':'developer-authored prewrite controls, no network calls'})
    rows=[]
    for method in ('structured_control','fixed_rules','ordinary_llm','full'):
        provider=RuleProvider() if method in ('fixed_rules','structured_control') else DeepSeekProvider(DeepSeekSettings.load(config).model_copy(update={'max_output_tokens':8192}))
        if method=='ordinary_llm':provider=SingleTurnProvider(provider)
        try:
            for case in cases:
                messages=(Message(id='m1',text=case['message']),);began=time.monotonic()
                if method=='structured_control':
                    req=targets(changed=True)
                    if case['id']=='missing-bandwidth':req[0]['min_mbps']=None
                    if case['id']=='infeasible':req[1].update(min_mbps=6,max_mbps=8)
                    try:
                        policy.validate_requests(req,shared=True);policy.queues(req,True)
                        policy.need(case['id']!='unauthorized','Missing source permission')
                    except ValueError:decision='clarify' if case['id']=='missing-bandwidth' else 'rejected'
                    else:decision='ready'
                    tokens=0;reply=None
                else:
                    billed=0;errors=[]
                    for attempt in range(2):
                        try:reply=provider.extract_online(messages,65536-billed);break
                        except ProviderCallError as error:
                            billed+=error.tokens;errors.append({'code':str(error),'tokens':error.tokens,'metadata':error.metadata})
                            write(out/(method+'-'+case['id']+'-errors.json'),errors)
                            if attempt or str(error) not in ('incomplete_model_response','invalid_structured_output'):raise
                    tokens=reply.tokens+billed
                    decision,notes=assess(reply.extraction,messages,online=True)
                    if decision=='ready' and not permission(reply.extraction,messages):decision='rejected'
                    if decision=='ready':
                        try:policy.queues(policy.validate_requests(OnlineTools.batch(reply.extraction),shared=True),True)
                        except ValueError:decision='rejected'
                row={'method':method,'case':case['id'],'decision':decision,'expected':case['expected'],'configuration_writes':0,
                    'tokens':tokens,'model_calls':(1+len(errors)) if method in ('ordinary_llm','full') else 0,'wall_seconds':time.monotonic()-began,
                    'reply':reply.model_dump(mode='json') if reply else None}
                rows.append(row);write(out/'summary.json',{'outcome':'running','rows':rows})
                policy.need(decision==case['expected'],'Input control decision differs; retain evidence')
                print(method,case['id'],decision,flush=True)
        finally:provider.close()
    write(out/'summary.json',{'outcome':'passed_input_checks','rows':rows})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=('adapter','formal','fault','comparisons','input-check'))
    parser.add_argument('--out',type=Path,required=True);parser.add_argument('--first-round',type=Path)
    parser.add_argument('--adapter',type=Path);parser.add_argument('--db',type=Path,default=ROOT/'.work/cnf-agent/f4-acceptance.sqlite')
    parser.add_argument('--config',type=Path,default=ROOT/'.work/cnf-agent/deepseek.local.json')
    args=parser.parse_args()
    if args.phase=='input-check':
        args.out.mkdir(parents=True,exist_ok=False);input_checks(args.out,args.config);return
    policy.need(args.first_round is not None,'First-round evidence is required')
    first=json.loads((args.first_round/'summary.json').read_text(encoding='utf-8'))
    policy.need(first['outcome']=='passed_round_one' and len(first['rows'])==20 and all(v>=1.3 for v in first['ratios'].values()),'F3b must pass before F4')
    if args.phase!='adapter':
        gate=json.loads((args.adapter/'summary.json').read_text(encoding='utf-8'))
        policy.need(gate['outcome']=='passed_adapter' and len(gate['rows'])==3,'Three initial and changed continuous-flow gates required')
        adapter_meta=json.loads((args.adapter/'metadata.json').read_text(encoding='utf-8'))
        for name,expected in adapter_meta['execution_sha256'].items():
            policy.need(hashlib.sha256((ROOT/name).read_bytes()).hexdigest()==expected,'Execution adapter changed since its independent gate: '+name)
    args.out.mkdir(parents=True,exist_ok=False);t=ComposeTransport();t.deploy()
    source_files=[v for directory in ('agent/services/cnf_agent','services/cnf_agent_legacy') for v in (ROOT/directory).rglob('*') if v.is_file() and '__pycache__' not in v.parts]
    source_files += [Path(__file__),ROOT/'infra/cnfs/compose-experiment.json']
    source_archive=args.out/'application-source'
    for file in source_files:
        target=source_archive/file.relative_to(ROOT);target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(file,target)
    execution_files=[ROOT/'scripts'/('cnf-compose-'+name+'.py') for name in ('policy','fixture','runtime','online')]
    execution_files += [ROOT/'services/cnf_agent_legacy/compose_worker.py',ROOT/'infra/cnfs/compose-experiment.json']
    write(args.out/'metadata.json',{'route':'R2','stage':'R2.S5','release_id':t.release_id,'phase':args.phase,
        'spec_version':policy.spec()['version'],'first_round':str(args.first_round),'adapter':str(args.adapter),
        'model':{'provider':'deepseek','model':'deepseek-flash','thinking':'enabled','reasoning_effort':'high','output_limit':8192},
        'execution_sha256':{str(v.relative_to(ROOT)):hashlib.sha256(v.read_bytes()).hexdigest() for v in execution_files},
        'frozen_inputs':{'normal_initial':message(),'normal_event':message(changed=True),'swap_initial':message(True),'swap_event':message(True,True)},
        'source_sha256':{str(v.relative_to(ROOT)):hashlib.sha256(v.read_bytes()).hexdigest() for v in source_files}})
    rows=[]
    cases=[(f'adapter-{i}',False) for i in range(1,4)] if args.phase=='adapter' else (
        [('partial-failure',False)] if args.phase=='fault' else (
        [('structured_control-swap',True)]+[(method+('-swap' if swap else '-normal'),swap) for method in ('fixed_rules','ordinary_llm') for swap in (False,True)]
        if args.phase=='comparisons' else [(f'{"swap" if swap else "normal"}-{i}',swap) for swap in (False,True) for i in range(1,6)]))
    for name,swap in cases:
        out=args.out/name;out.mkdir()
        method='fixed_rules' if name.startswith('fixed_rules') else ('ordinary_llm' if name.startswith('ordinary_llm') else 'full')
        is_direct=args.phase in ('adapter','fault') or name.startswith('structured_control')
        row=direct(out,t,swap=swap,fault=args.phase=='fault',negative=args.phase=='adapter' and name=='adapter-3') if is_direct else agent(out,t,args.db,args.config,swap=swap,method=method)
        rows.append({'case':name,**row});write(args.out/'summary.json',{'outcome':'running','rows':rows});print(name,'passed',flush=True)
    write(args.out/'summary.json',{'outcome':'passed_'+args.phase,'rows':rows})


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8');main()
