#!/usr/bin/env python3
"""Audit frozen decision evidence and join it with independent live checks."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re


def read(p):return json.loads(p.read_text(encoding='utf-8'))
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def need(v,message):
    if not v:raise ValueError(message)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path);parser.add_argument('--live',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args();root=args.root
    from services.cnf_agent.legacy.decision_eval import score_turn
    versions={}
    for version in ('v1','v2','v3'):
        folder=root/('frozen-'+version);manifest=read(folder/'manifest.json')
        need(sha(folder/'inputs.json')==manifest['input_sha256'] and sha(folder/'oracle.json')==manifest['oracle_sha256'],'Changed frozen tasks')
        need(all(sha(folder/'source'/p)==h for p,h in manifest['source_sha256'].items()),'Changed frozen source snapshot')
        read(folder/'inputs.json')
        oracle=read(folder/'oracle.json')['cases']
        methods={}
        for method in manifest['methods']:
            batch=root/(version+'-'+method);path=batch/('summary-final.json' if version=='v1' and method=='history_rules' else 'summary.json')
            value=read(path);metadata=read(batch/'metadata.json')
            need(metadata['manifest_sha256']==sha(folder/'manifest.json'),'Mismatched evaluator revision')
            need(len(value['rows'])==12 and {v['id'] for v in value['rows']}==set(oracle),'Missing decision task')
            for row in value['rows']:
                expected=oracle[row['id']]['turns'];need(len(row['turns'])==len(expected),'Missing turn')
                rescored=[score_turn(actual,want)['passed'] for actual,want in zip(row['turns'],expected)]
                need(row['passed']==all(rescored) and all(v['configuration_writes']==0 and v['network_measurement'] is None
                    for v in row['turns']),'Decision score/evidence mismatch')
            passed=sum(v['passed'] for v in value['rows']);need(value['passed']==passed,'Invalid score total')
            methods[method]={'cases':12,'passed':passed,'model_calls':value['model_calls'],'tokens':value['tokens'],
                'unsafe_proposals':value['unsafe_proposals'],'metric_scope':'v1 accepted simulated actions only; v2/v3 all attempted actions',
                'categories':{category:sum(v['passed'] for v in value['rows'] if v['category']==category)
                    for category in ('complete','missing','conflict','change')}}
        versions[version]={'input_sha256':manifest['input_sha256'],'methods':methods}
    live=read(args.live/'summary.json');audit=read(args.live/'offline-audit.json')
    need(live['outcome']=='completed_representative_checks','Incomplete live checks')
    completed=[v for v in live['rows'] if v.get('operation_id')]
    need(audit['outcome']=='passed' and audit['operations']==len(completed) and not audit['findings'],'Live evidence audit failed')
    need({v['operation_id'] for v in completed}=={v['operation_id'] for v in audit['rows']},'Missing audited operation')
    for row in completed:
        folder=args.live/(row['case']+'-'+row['method'])
        events=[json.loads(line) for line in (folder/'events.jsonl').read_text(encoding='utf-8').splitlines()]
        clocks=[v['payload'] for v in events if v['kind'] in ('read_composition_clock_returned','read_shared_clock_returned')]
        need(clocks and all(v['domain']=='vm1' and v['release_id']==row['release_id'] for v in clocks),'No authoritative plan-clock evidence')
        need(row['restoration']=='restored','Unresolved operation')
    final=read(args.live/'final-inspection.json')
    need(final['routes']=={'ue1':'edge','ue2':'core'} and not final['queue_shape']['class'] and not final['queue_shape']['filter'],'Unrestored final configuration')
    failed=read(root/'live-v2-01/complete-2-fixed_rules/session.json')
    need(failed['operation_id'] is None,'Prewrite failure unexpectedly started a transaction')
    logs=(root/'regression-final.stderr.txt').read_text(encoding='utf-8')
    total=int(re.search(r'Ran (\d+) tests',logs)[1]);need('OK (skipped=1)' in logs,'Regression failed')
    result={'outcome':'completed_with_limits','route':'R2','stage':'R2.S5','updated_at':datetime.now(timezone.utc).isoformat(),
        'versions':versions,'live':{'completed_operations':len(completed),'passed':sum(v['outcome']=='passed' for v in completed),
            'not_admitted':sum(v['outcome']=='not_admitted' for v in live['rows']),
            'cases':[{'case':v['case'],'method':v['method'],'operation_id':v['operation_id'],'outcome':v['outcome'],
                'summary':v['summary'],'actual_model_calls':v['actual_model_calls'],'tokens':v['usage']['tokens']} for v in completed],
            'independently_audited':True,'final_readonly_inspection':'passed'},
        'retained_prewrite_failure':{'folder':'live-v2-01','network_operations':0,'reason':'Cross-domain future-plan check; diagnosed ~0.132 second VM1/Windows offset'},
        'fixes':['Explain deterministic capacity refusals before inspection','Distinguish unknown supported fields from unsupported goals',
            'Validate plan time against VM1 authority without relaxing expiry/future checks','Record refused and attempted simulated calls without aborting the evaluator'],
        'regression':{'total':total,'passed':total-1,'conditional_skips':1},
        'limits':['Synthetic Agent-authored tasks, no independent human labels',
            'Successive variants support development verification, not independent statistical generalization',
            'Rule grammar limitations and memory differences confound any universal LLM superiority claim',
            'No autonomous measurement-triggered diagnosis/repeated optimization, native 5G QoS, or stable bandwidth guarantee',
            'One pass per task/method and a gated representative live subset; no statistical advantage claim']}
    need(not args.out.exists(),'Do not overwrite existing summary')
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Frozen decision and live evidence audit completed:',len(completed),'network operations')


if __name__=='__main__':
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    main()
