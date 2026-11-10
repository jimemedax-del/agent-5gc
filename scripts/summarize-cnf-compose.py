#!/usr/bin/env python3
"""Join frozen engineering batches and independently audited evidence."""
import argparse
import json
from pathlib import Path
import re
from statistics import median


def read(path):return json.loads(path.read_text(encoding='utf-8'))


def need(value,message):
    if not value:raise ValueError(message)


def batch(root,name,outcome,count):
    value=read(root/name/'summary.json')
    need(value['outcome']==outcome and len(value['rows'])==count,'Incomplete batch: '+name)
    return value


def command_counts(root,operation_id):
    execution=root/'archives'/operation_id/'operation/execution'
    batches=list(execution.rglob('tc-batch.txt'));tc=0
    for path in batches:
        need(read(path.with_name('command.json'))['returncode']==0,'Configuration command failed')
        tc+=len([v for v in path.read_text().splitlines() if v.strip()])
    lds=sum((execution/v/'command.json').is_file() for v in ('routing','restore-routing'))
    return {'tc_commands':tc,'lds_writes':lds,'configuration_commands':tc+lds}


def metrics(root,rows,*,require_success=True):
    result={'runs':len(rows),'target_passes':0,'restorations':0,'model_calls':0,'tokens':0,'queries':0,'response_seconds':[],
        'initial_transactions':len(rows),'online_adjustments':0,'configuration_commands':0,'unsafe_writes':None,
        'out_of_plan_configuration_writes':0,'query_count_complete':True,'response_time_missing':0,
        'strict_final_passes':0,'completed_successfully':0}
    for row in rows:
        s=row['summary'];usage=row['usage']
        passed=s['outcome']=='passed' and s['continuous'] is True and s['adjustments']==1
        audit=read(root/'offline-audit-final.json');audited=next(v for v in audit['rows'] if v['operation_id']==row['operation_id'])
        strict=audited['strict_final_passed']
        need((passed and strict or not require_success) and s['strict_final'] is True and s['restoration']=='restored','Unaccepted/unresolved case')
        result['target_passes']+=int(passed);result['restorations']+=1;result['online_adjustments']+=s['adjustments']
        result['strict_final_passes']+=int(strict);result['completed_successfully']+=int(passed and strict)
        update_path=root/'archives'/row['operation_id']/'operation/execution/update/completed.json'
        update=s.get('update') or (read(update_path) if update_path.exists() else None)
        if update:result['response_seconds'].append(update['response_seconds'])
        else:result['response_time_missing']+=1
        for key in ('model_calls','tokens','queries'):result[key]+=usage.get(key,0)
        scheduler=row.get('scheduler_queries',0)
        # The interrupted evaluator did not persist its external poll counter.
        # A reconstructed failure row's placeholder cannot certify an exact count.
        if row.get('failure_retained_without_network_retry'):scheduler=None
        if scheduler is None:result['query_count_complete']=False
        result['queries']+=scheduler or 0
        result['configuration_commands']+=command_counts(root,row['operation_id'])['configuration_commands']
    result['median_response_seconds']=median(result['response_seconds']) if result['response_seconds'] else None
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('root',type=Path)
    parser.add_argument('--out',type=Path,help='New output path; existing artifacts are never overwritten')
    args=parser.parse_args();root=args.root
    first=batch(root,'round-one-02','passed_round_one',20)
    adapter=batch(root,'online-adapter-03','passed_adapter',3)
    formal=batch(root,'online-formal-01','passed_formal',10)
    comparisons=batch(root,'online-comparisons-01','completed_comparisons',5)
    fault=batch(root,'online-fault-01','passed_fault',1)
    inputs=batch(root,'online-input-check-02','passed_input_checks',12)
    audit=read(root/'offline-audit-final.json')
    need(audit['outcome'] in ('passed','completed_with_findings') and audit['identity_cohorts']==audit['session_cohorts']==1,'Evidence/cohort audit failed')
    audited={v['operation_id']:v for v in audit['rows']}
    required=[v['operation_id'] for b in (first,adapter,formal,comparisons,fault) for v in b['rows']]
    need(len(required)==len(set(required)) and set(required)<=set(audited),'Missing/duplicated audited operation')
    for operation_id in required:
        expected='expected_partial_failure_restored' if operation_id==fault['rows'][0]['operation_id'] else 'passed'
        case=next((v for v in comparisons['rows'] if v['operation_id']==operation_id),None)
        if case and case['summary']['outcome']=='failed':expected='failed_restored'
        elif case and audited[operation_id]['outcome']=='failed_final_baseline':expected='failed_final_baseline'
        need(audited[operation_id]['outcome']==expected,'Audit disagrees with claimed outcome')
    clock_evidence={name:read(root/name) for name in ('clock-check-before-formal.json','clock-check-after-formal.json')}
    need(all(v['passed'] is True for v in clock_evidence.values()),'Clock bounds failed')
    logs=(root/'regression-final-v3.stderr.txt').read_text(encoding='utf-8')
    total=int(re.search(r'Ran (\d+) tests',logs)[1]);need('OK (skipped=1)' in logs,'Regression failed')
    groups={
        'structured_control':[adapter['rows'][0]]+[v for v in comparisons['rows'] if v.get('mode')=='structured_control'],
        'fixed_rules':[v for v in comparisons['rows'] if v.get('method')=='fixed_rules'],
        'single_turn_llm':[v for v in comparisons['rows'] if v.get('method')=='ordinary_llm'],
        'full_workflow':[v for v in formal['rows'] if v['case'] in ('normal-1','swap-1')],
    }
    need(all(len(v)==2 for v in groups.values()),'Comparison requires one normal and one swapped run per method')
    matched={k:metrics(root,v,require_success=False) for k,v in groups.items()}
    for method,value in matched.items():
        alias='ordinary_llm' if method=='single_turn_llm' else method
        failures=[v for v in comparisons.get('prewrite_failures',[]) if v['method']==alias]
        value['prewrite_failed_sessions']=len(failures)
        value['session_attempts']=value['runs']+len(failures)
        value['case_ids']=[v['case'] for v in groups[method]]
        value['model_calls_including_prewrite_failures']=value['model_calls']+sum(
            0 if method=='fixed_rules' else v['usage']['model_calls'] for v in failures)
        value['tokens_including_prewrite_failures']=value['tokens']+sum(v['usage']['tokens'] for v in failures)
        if not value['query_count_complete']:value['query_count_note']='Lower bound only; external polling count was not persisted for the reconstructed failed run'
    windows={'initial':{'video-test':[],'download-test':[]},'updated':{'video-test':[],'download-test':[]}}
    for row in formal['rows']:
        roles={v['user_slot']:v['service_id'] for v in row['summary']['update']['requests']}
        need(roles['ue1']==('video-test' if row['case'].startswith('normal') else 'download-test'),'Role exchange not demonstrated')
        for stage,values in row['summary']['windows'].items():
            for slot,value in values.items():windows[stage][roles[slot]].append(value['mbps'])
    rates={stage:{service:{'minimum':min(v),'median':median(v),'maximum':max(v)} for service,v in values.items()} for stage,values in windows.items()}
    need(all(v['configuration_writes']==0 and v['decision']==v['expected'] for v in inputs['rows']),'Prewrite control failed')
    prewrite_usage=[]
    for failure in formal.get('prewrite_failures',[]):
        session=read(root/'online-formal-01'/failure['case']/'initial-session.json')
        need(session['id']==failure['session_id'] and session['operation_id'] is None and session['usage']['experiments']==0,'Prewrite failure identity differs')
        prewrite_usage.append(session['usage'])
    second_metrics=metrics(root,formal['rows'])
    recovery=read(root/'post-recovery-agent-01/summary.json')
    recovery_audit=read(root/'recovery-final/post-recovery-audit.json')
    need(recovery['outcome']=='completed_post_recovery_regression' and len(recovery['rows'])==1 and
         recovery_audit['outcome']=='passed' and recovery_audit['operations']==1 and
         recovery['rows'][0]['operation_id']==recovery_audit['rows'][0]['operation_id'],'Post-maintenance evidence differs')
    maintenance={name:read(root/'recovery-final'/('nic-persistent-'+name+'.json')) for name in ('vm1','vm2','vm3')}
    need(all(v['unit']['returncode']==0 and v['unit']['stdout'].strip()=='enabled' and
             v['persistence']['returncode']==0 for v in maintenance.values()),'Node persistence evidence incomplete')
    result={'outcome':'completed_with_recorded_limitations','route':'R2','stage':'R2.S5',
        'first_round':{'runs':20,'video_medians':first['video_medians'],'contrast_ratios':first['ratios']},
        'second_round':{**second_metrics,'receiver_mbps_by_role':rates,
            'session_attempts':formal.get('session_attempts',10),'prewrite_failures':formal.get('prewrite_failures',[]),
            'model_calls_including_prewrite_failures':second_metrics['model_calls']+sum(v['model_calls'] for v in prewrite_usage),
            'tokens_including_prewrite_failures':second_metrics['tokens']+sum(v['tokens'] for v in prewrite_usage)},'matched_comparisons':matched,
        'comparison_prewrite_failures':comparisons.get('prewrite_failures',[]),
        'audit_findings':audit.get('findings',[]),
        'post_maintenance_regression':{'operation_id':recovery['rows'][0]['operation_id'],'outcome':'passed',
            'probe_revision':'exact-zero-loss-5x200ms-v3','network_revision':'pcnet32-rx512-tx512',
            'excluded_from_original_formal_and_comparisons':True,'separate_identity_cohort':True},
        'maintenance':{'recreated_pods':['gNB','UE1','UE2'],'other_monitored_pods_unchanged':28,
            'nic_ring_buffers':{'rx':512,'tx':512,'persistent_nodes':3},
            'scope':'Maintenance follows all original formal/comparison runs; it is not formal-period stability'},
        'clock_evidence':{'files':list(clock_evidence),'closing_scope':clock_evidence['clock-check-after-formal.json'].get('scope'),
            'limitation':'Closing check occurred after RAN maintenance; it cannot prove clock bounds throughout the original formal runs'},
        'postcheck_failure':{'operation_id':'33e252d3669e459294be529b988b3d02','outcome':'failed',
            'restoration':'failed','strict_final':False,'archive':'postcheck-evidence/33e252d3669e459294be529b988b3d02',
            'later_configuration_reconciliation':'final-reconciliation/configuration-summary.json',
            'scope':'Original failure retained; later configuration readback and repaired regression are separate evidence'},
        'prewrite_input_controls':12,'shared_adapter_runs':3,'expected_partial_failure_restored':1,
        'regression':{'total':total,'passed':total-1,'conditional_skips':1},'audited_operations':len(audit['rows']),
        'limitations':['Synthetic explicit application declarations, not traffic-based requirement inference',
            'Requirement-change-triggered one adjustment, not autonomous diagnosis/repeated optimization',
            'Binding substitution negative does not replace an actual radio/PDU session',
            'No native 5G QoS, strict long-term SLA, arbitrary CNF creation, or statistical superiority',
            'Matching rule results do not demonstrate additional benefit from the LLM',
            'Three historical comparison final-baseline false positives independently reclassified; unsafe_writes cannot be certified as zero',
            'One fixed-rule initial video window measured 3.5919 Mbps, below 4 Mbps; HTB reservations are not stable application guarantees',
            'One ordinary-LLM swapped case waited for input and missed its update deadline',
            'Frozen historical C1 mapping probe still uses legacy ping matching and requires a separately versioned migration',
            'Node repair and one independent regression do not establish long-term stability'],
        'write_metric':'Logical initial/adjustment counts plus actual TC commands and LDS writes; restoration is separate necessary cleanup'}
    path=args.out or root/'acceptance.json';need(not path.exists(),'Acceptance artifact already exists; do not overwrite')
    path.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k in ('outcome','first_round','second_round','regression')},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
