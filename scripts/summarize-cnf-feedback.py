#!/usr/bin/env python3
"""Independently audit F5 raw evidence, original goals, costs and correct stops."""
import argparse
from datetime import datetime,timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent.legacy.feedback_view import diagnosis_evidence


def read(path):return json.loads(path.read_text(encoding='utf-8'))
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def need(value,message):
    if not value:raise ValueError(message)


def manifest(folder):
    value=read(folder/'manifest.json')
    need(sha(folder/'inputs.json')==value['input_sha256'] and sha(folder/'oracle.json')==value['oracle_sha256'],'Frozen task changed')
    need(all(sha(folder/'source'/name)==h for name,h in value['source_sha256'].items()),'Frozen source changed')
    return value


def audit_batch(folder,frozen,auditor,*,formal=False):
    m=manifest(frozen);metadata=read(folder/'metadata.json');summary=read(folder/'summary.json')
    need(metadata['manifest_sha256']==sha(frozen/'manifest.json'),'Batch/source mismatch')
    need(summary['outcome']=='completed','Batch has not completed')
    cases=read(frozen/'inputs.json')['cases'];oracle=read(frozen/'oracle.json')['cases']
    expected={(v['id'],method) for v in cases if formal or v['id'] in m['preflight_cases'] for method in (m['methods'] if formal else ['rules'])}
    need({(r['case'],r['method']) for r in summary['rows']}==expected and len(summary['rows'])==len(expected),'Missing/duplicate feedback condition')
    fixture=read(folder/'fixture-resource-snapshot.json');rows=[]
    for item in summary['rows']:
        path=folder/(item['case']+'-'+item['method']);s=read(path/'session.json');raw=read(path/'result.json')
        need(raw['operation_id']==item['operation_id'] and raw['status']=='completed','Unresolved original operation')
        value=auditor.audit(path/'archive',fixture)
        need(value.get('strict_final_passed') is True,'Strict restoration did not pass')
        result=raw['result'];summary_row=result['summary']
        need(summary_row==item['summary'] and summary_row['restoration']=='restored','Summary/original restoration mismatch')
        expected_case=oracle[item['case']];action=summary_row.get('feedback_action');reason=summary_row.get('feedback_reason')
        correct=(action==expected_case['action'] and reason==expected_case['reason']
            and summary_row.get('adjustments')==int(expected_case['action']=='repair')
            and summary_row.get('outcome')==('stopped' if expected_case['action']=='stop' else 'passed')
            and s['phase']==('failed' if expected_case['action']=='stop' else 'succeeded'))
        need(item['case_passed']==correct,'Scene score differs from original evidence')
        business=summary_row.get('outcome')=='passed'
        need(item['business_passed']==business,'Correct stop conflated with business success')
        need(len(s['messages'])==1 and s['requirement_version']==1,'Feedback was triggered by a second user request')
        if s.get('repair_plan'):
            need(s['repair_plan']['requirement_ref']==s['plan']['requirement_ref'] and
                s['repair_plan']['document']['requests']==s['plan']['document']['requests'],'Repair rewrote user goals')
        events=[json.loads(v) for v in (path/'events.jsonl').read_text(encoding='utf-8').splitlines()]
        submits=[v for v in events if v['kind']=='submit_feedback_started']
        diagnoses=[v for v in events if v['kind']=='diagnose_feedback_started']
        need(len(submits)<=1 and len(diagnoses)<=1,'Feedback diagnosis or write replayed')
        if formal and s.get('feedback_observation'):
            views=[v['payload'] for v in events if v['kind']=='feedback_model_view']
            obs=s['feedback_observation'];expected_view={'ref':obs['ref'],'document':diagnosis_evidence(obs['document'])}
            need(views==[expected_view],'Method did not receive the same bounded evidence projection')
            need('test_fault' not in json.dumps(views,ensure_ascii=False),'Model view leaked fault label')
        model_rows=[v['payload'] for v in events if v['kind'] in ('extract_feedback_returned','diagnose_feedback_returned','provider_error_usage')]
        if item['method']=='model':
            calls=len(model_rows);tokens=sum(v['tokens'] for v in model_rows)
            need(calls==item['actual_model_calls']==s['usage']['model_calls'] and tokens==s['usage']['tokens'],'Model cost incomplete')
            need(all(v['metadata'].get('requested_model')=='deepseek-flash' for v in model_rows),'Model version differs')
        else:
            calls=tokens=0;need(item['actual_model_calls']==0 and s['usage']['tokens']==0,'Rules contain hidden model cost')
        rows.append({**item,'independent_audit':value['outcome'],'identity_ref':value['identity_ref'],'binding_ref':value['binding_ref'],
            'cookies':value.get('cookies',[]),'audited_model_calls':calls,'audited_tokens':tokens,
            'diagnosis_calls':len(diagnoses),'feedback_submission_calls':len(submits)})
    final=read(folder/'final-inspection.json')
    need(final['routes']=={'ue1':'edge','ue2':'core'} and not final['queue_shape']['class'] and not final['queue_shape']['filter'],'Final configuration not restored')
    return rows


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('root',type=Path)
    parser.add_argument('--formal',type=Path,required=True);parser.add_argument('--frozen',type=Path,required=True)
    parser.add_argument('--preflight',type=Path,required=True);parser.add_argument('--preflight-frozen',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    need(not args.out.exists(),'Do not overwrite an existing acceptance report')
    spec=importlib.util.spec_from_file_location('feedback_independent_auditor',ROOT/'scripts/audit-cnf-compose.py')
    auditor=importlib.util.module_from_spec(spec);spec.loader.exec_module(auditor)
    preflight=audit_batch(args.preflight,args.preflight_frozen,auditor)
    need(all(v['case_passed'] for v in preflight),'Preflight did not fully pass')
    rows=audit_batch(args.formal,args.frozen,auditor,formal=True)
    need(len({v['identity_ref'] for v in rows+preflight})==1 and len({v['binding_ref'] for v in rows+preflight})==1,'Protected identity/session changed between operations')
    cookies=[c for v in rows+preflight for c in v['cookies']];need(len(cookies)==len(set(cookies)),'Flow cookie reused')
    latest=manifest(args.frozen)
    need(all(sha(ROOT/name)==h for name,h in latest['source_sha256'].items()),'Application changed during frozen batch')
    methods={}
    for method in latest['methods']:
        selected=[v for v in rows if v['method']==method]
        methods[method]={'conditions':len(selected),'case_passed':sum(v['case_passed'] for v in selected),
            'business_passed':sum(v['business_passed'] for v in selected),
            'correct_stops':sum(v['case_passed'] and v['summary']['outcome']=='stopped' for v in selected),
            'repairs':sum(v['summary']['adjustments'] for v in selected),'model_calls':sum(v['audited_model_calls'] for v in selected),
            'tokens':sum(v['audited_tokens'] for v in selected),'queries':sum(v['usage']['queries'] for v in selected),
            'response_seconds':[v['summary'].get('response_seconds') for v in selected]}
    regression=(args.root/'regression-final.stderr.txt').read_text(encoding='utf-8')
    total=int(re.search(r'Ran (\d+) tests',regression)[1]);need('OK (skipped=1)' in regression,'Final regression failed')
    retained=read(args.root/'preflight-v2/prewrite-failure-analysis.json')
    need(retained['operation_id'] is None and retained['network_operations']==0,'Missing prewrite failure evidence')
    result={'outcome':'completed_with_limits','route':'R2','stage':'R2.S5','updated_at':datetime.now(timezone.utc).isoformat(),
        'preflight':{'operations':len(preflight),'case_passed':len(preflight),'independently_audited':True},
        'formal':{'operations':len(rows),'case_passed':sum(v['case_passed'] for v in rows),
            'business_passed':sum(v['business_passed'] for v in rows),'correct_stops':sum(v['case_passed'] and not v['business_passed'] for v in rows),
            'restoration_passed':len(rows),'methods':methods,'rows':rows},
        'retained_development_failures':['extraction-smoke.json: optional goals incorrectly treated as missing',
            'preflight-v2: two successful network operations and one prewrite tool failure, original status retained',
            'Full observation exceeds conservative provider input budget; bounded evidence view added before formal model calls'],
        'regression':{'total':total,'passed':total-1,'conditional_skips':1},
        'limits':['Finite diagnosis/action gate, not general fault inference or repeated optimization',
            'Operator-injected configuration fault and explicit missing-observation probe; no natural fault coverage claim',
            'Three conditions x two role assignments, one run each; no statistical superiority claim',
            'TCP socket counters trigger diagnosis; application JSON determines final window targets',
            'No native 5G QoS, autonomous packet-demand recognition or stable bandwidth guarantee',
            'Correct stops are counted separately from business success']}
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    print('F5 independently audited:',len(rows),'formal operations;',result['formal']['case_passed'],'correct conditions;',
        result['formal']['business_passed'],'business passes;',result['formal']['correct_stops'],'correct stops')


if __name__=='__main__':main()
