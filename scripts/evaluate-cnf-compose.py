#!/usr/bin/env python3
"""Sequential, resumable-evidence acceptance for F3b. Never replays an operation."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
from statistics import median
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from services.cnf_agent_legacy.compose_tools import ComposeTools,policy
from services.cnf_agent_legacy.compose_transport import ComposeTransport
from services.cnf_agent_legacy.compose_workflow import ComposeWorkflow
from services.cnf_agent_legacy.deepseek import DeepSeekProvider,DeepSeekSettings
from services.cnf_agent_legacy.memory import Memory
from services.cnf_agent_legacy.schemas import Phase
from services.cnf_agent_legacy.trace import export_events,summary


def write(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def targets(destination,cap):
    return [{'user_slot':'ue1','service_id':'video-test','destination':destination,'max_mbps':cap,'min_mbps':None,'priority':'normal'},
            {'user_slot':'ue2','service_id':'download-test','destination':'core','max_mbps':5,'min_mbps':None,'priority':'normal'}]


def message(destination,cap):
    site='边缘（edge）' if destination=='edge' else '中心（core）'
    return ('这是受控TCP下行组合实验。双方TCP下行，实验30秒，测量窗口20秒。'
        f'UE1的视频测试业务（video-test）访问{site}后端，带宽上限{cap} Mbps，普通优先级；'
        'UE2的后台下载测试业务（download-test）访问中心（core）后端，带宽上限5 Mbps，普通优先级。')


def wait_operation(transport,snapshot,timeout=180):
    end=time.monotonic()+timeout
    while snapshot['status']=='running' and time.monotonic()<end:
        time.sleep(3)
        snapshot=transport.call('result',{'operation_id':snapshot['operation_id']})
    return snapshot


def preflight(out,transport):
    rows=[]
    for destination in ('edge','core'):
        for repeat in range(1,4):
            name=f'{destination}-{repeat}'
            req=targets(destination,5)
            obs=transport.call('inspect',{})
            plan=transport.call('preview',{'requests':req,'observation':obs})
            payload={'operation_id':uuid4().hex,'requests':req,'observation':obs,'plan':plan,'mode':'unshaped_preflight'}
            write(out/(name+'-input.json'),payload)
            snapshot=transport.call('execute',payload)
            print(name,'operation',payload['operation_id'],flush=True)
            snapshot=wait_operation(transport,snapshot)
            write(out/(name+'-result.json'),snapshot)
            raw=snapshot.get('result') or {};value=raw.get('summary',{})
            expected={k:payload[k] for k in ('requests','observation','plan','mode')}
            policy.need(raw.get('payload_hash')==policy.digest(expected),'Preflight receipt differs')
            policy.need(snapshot['status']=='completed' and value.get('outcome')=='passed' and value.get('restoration')=='restored'
                and value.get('strict_final') is True,'Preflight failed; stop before more experiments')
            rows.append({'case':name,'destination':destination,'operation_id':payload['operation_id'],'targets':value['targets']})
            write(out/'summary.json',{'outcome':'running','rows':rows})
            print(name,'passed', {s:round(t['mbps'],4) for s,t in value['targets'].items()},flush=True)
    write(out/'summary.json',{'outcome':'passed_preflight','rows':rows})


def round_one(out,transport,db,config):
    cases=[{'id':f'B{index}','destination':site,'cap':cap,'message':message(site,cap)} for index,(site,cap) in
           enumerate((('edge',5),('core',5),('edge',8),('core',8)))]
    write(out/'frozen-cases.json',{'scope':'Agent-authored engineering examples, not independent language accuracy','cases':cases,'repeats':5})
    rows=[]
    with Memory(db) as memory:
        for case in cases:
            for repeat in range(1,6):
                name=f'{case["id"]}-{repeat}'
                provider=DeepSeekProvider(DeepSeekSettings.load(config))
                workflow=ComposeWorkflow(memory,provider,ComposeTools(transport))
                session=workflow.create()
                write(out/(name+'-identity.json'),{'session_id':session.id,'release_id':transport.release_id})
                try:session=workflow.advance(session.id,case['message'])
                finally:provider.close();workflow.provider=None
                print(name,session.phase.value,session.operation_id,flush=True)
                end=time.monotonic()+180
                while session.phase in (Phase.EXECUTING,Phase.UNKNOWN) and session.result is None and time.monotonic()<end:
                    time.sleep(3);session=workflow.advance(session.id)
                write(out/(name+'-session.json'),session.model_dump(mode='json'))
                export_events(memory.events(session.id),out/(name+'-events.jsonl'))
                (out/(name+'-summary.txt')).write_text(summary(session)+'\n',encoding='utf-8')
                policy.need(session.phase==Phase.SUCCEEDED,'Case failed; inspect the original session/operation, never replay')
                policy.need(session.plan.document['requests']==targets(case['destination'],case['cap']),'Extracted goals differ from frozen engineering input')
                rows.append({'case':name,'session_id':session.id,'operation_id':session.operation_id,
                    'rates':{c.name:float(c.actual.split()[0]) for c in session.result.checks},
                    'checks':[c.model_dump() for c in session.result.checks]})
                write(out/'summary.json',{'outcome':'running','rows':rows})
                print(name,'passed',flush=True)
    medians={case['id']:median(row['rates']['ue1'] for row in rows if row['case'].startswith(case['id']+'-')) for case in cases}
    ratios={'B2/B0':medians['B2']/medians['B0'],'B3/B1':medians['B3']/medians['B1']}
    policy.need(all(v>=1.3 for v in ratios.values()),'Insufficient bandwidth contrast')
    write(out/'summary.json',{'outcome':'passed_round_one','rows':rows,'video_medians':medians,'ratios':ratios})


def verify_preflight(folder):
    gate=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
    policy.need(gate['outcome']=='passed_preflight' and len(gate['rows'])==6,'Six preflight runs required')
    policy.need({r['case'] for r in gate['rows']}=={d+'-'+str(i) for d in ('edge','core') for i in (1,2,3)},'Preflight cases missing')
    operations=set()
    for row in gate['rows']:
        payload=json.loads((folder/(row['case']+'-input.json')).read_text(encoding='utf-8'))
        snap=json.loads((folder/(row['case']+'-result.json')).read_text(encoding='utf-8'))
        expected={k:payload[k] for k in ('requests','observation','plan','mode')}
        raw=snap['result'];s=raw['summary']
        policy.need(snap['operation_id']==row['operation_id']==payload['operation_id'] and snap['status']=='completed','Preflight identity mismatch')
        policy.need(payload['operation_id'] not in operations,'Repeated operation');operations.add(payload['operation_id'])
        policy.need(raw['payload_hash']==policy.digest(expected) and raw['plan_ref']==payload['plan']['plan_ref'],'Preflight receipt mismatch')
        policy.need(s['outcome']=='passed' and s['restoration']=='restored' and s['strict_final'] is True
            and s['unshaped_preflight'] is True and set(s['targets'])=={'ue1','ue2'}
            and all(t['mbps']>=10 and t['passed'] is True for t in s['targets'].values()),'Preflight evidence failed')
    return gate


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=('preflight','round-one'))
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--db',type=Path,default=ROOT/'.work/cnf-agent/f3b-acceptance.sqlite')
    parser.add_argument('--config',type=Path,default=ROOT/'.work/cnf-agent/deepseek.local.json')
    parser.add_argument('--preflight',type=Path)
    args=parser.parse_args()
    if args.phase=='round-one':
        policy.need(args.preflight is not None,'Supply passed preflight evidence')
        verify_preflight(args.preflight)
    args.out.mkdir(parents=True,exist_ok=False)
    t=ComposeTransport();t.deploy()
    files=[path for directory in ('agent/services/cnf_agent','services/cnf_agent_legacy') for path in (ROOT/directory).rglob('*') if path.is_file() and '__pycache__' not in path.parts]
    files += [Path(__file__),ROOT/'infra/cnfs/compose-experiment.json']
    write(args.out/'metadata.json',{'route':'R2','stage':'R2.S5','phase':args.phase,'release_id':t.release_id,
        'source_sha256':{str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in files}})
    if args.phase=='preflight':preflight(args.out,t)
    else:round_one(args.out,t,args.db,args.config)


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    main()
