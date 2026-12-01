#!/usr/bin/env python3
"""Offline replay of original TCP composition evidence, not summary trust."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent.legacy.live_transport import bundle


def read(path):return json.loads(path.read_text(encoding='utf-8'))


def need(value,message):
    if not value:raise ValueError(message)


def audit(folder,fixture):
    manifest=read(folder/'archive-manifest.json')
    for name,expected in manifest['files'].items():need(hashlib.sha256((folder/name).read_bytes()).hexdigest()==expected,'Archive changed: '+name)
    release=folder/'release';need(bundle(release)[0]==manifest['release_id'],'Immutable release does not rehash')
    item=importlib.util.spec_from_file_location('audited_compose_runtime',release/'scripts/cnf-compose-runtime.py')
    r=importlib.util.module_from_spec(item);item.loader.exec_module(r)
    p,f=r.p,r.f;operation=folder/'operation';execution=operation/'execution'
    for path in execution.rglob('tc*.json'):
        value=read(path)
        if isinstance(value,dict) and 'raw' in value:
            native=f.legacy.live.auditor.parse_tc_native(json.loads(value['raw']['qdisc']),value['raw']['class'],value['raw']['filter'])
            need(all(value[k]==v for k,v in native.items()),'Native/derived queue evidence differs: '+path.name)
    receipt=read(operation/'receipt.json');payload=receipt['payload'];result=read(operation/'result.json');s=result['summary']
    need(result['payload_hash']==receipt['payload_hash']==p.digest(payload),'Receipt hash differs')
    need(receipt['operation_id']==manifest['operation_id'],'Operation identity differs')
    need(result['plan_ref']==s['plan_ref']==payload['plan']['plan_ref'],'Plan reference differs')
    online=payload['mode'] in ('online','online_fault');feedback_mode=payload['mode']=='feedback'
    p.validate(payload['plan'],payload['requests'],payload['observation'],shared=online or feedback_mode,at=p.instant(payload['plan']['created_at']))
    need(read(execution/'summary.json')==s,'Local worker summary differs')
    obs=payload['observation'];expected={**obs['protected']['pods'],**obs['fixture']['pods']}
    cohort=p.digest([{ 'namespace':ns,'name':name,'uid':pod['uid'],
        'containers':[{k:c[k] for k in ('name','containerID','restartCount')} for c in pod['containers']]}
        for ns,pods in sorted(expected.items()) for name,pod in sorted(pods.items())])
    binding_ref=p.digest(obs['bindings'])
    for path in (execution/'initial/protected-check.json',execution/'final/protected-check.json'):
        check=read(path);r.m1.assert_steady(expected,check['pods']);need(check['upf_memory']<536870912,'UPF guard exceeded')
    for check in read(execution/'measurement/guard-samples.json'):
        r.m1.assert_steady(expected,check['pods']);need(check['upf_memory']<536870912,'UPF guard exceeded')
    need(s['restoration']=='restored' and s['strict_final'] is True,'Restoration did not pass')
    need(all(v['returncode']==0 for v in read(execution/'measurement/cleanup.json').values()),'Client cleanup failed')
    r.check_tc(read(execution/'restore/tc-after.json'))
    need(read(execution/'restore-routing/active-routes.json')==obs['routes'],'Routes not restored')
    final_report=read(execution/'strict-final/verify-report.json')
    need(len(final_report.get('workloads',[]))==15 and final_report.get('allowTagBaseline') is False
        and final_report.get('tunnelTarget')=='192.168.244.128' and 'packets transmitted' in final_report.get('ping',''),
        'Strict baseline report incomplete')
    final_zero_loss='5 packets transmitted, 5 received, 0% packet loss' in final_report['ping']
    applied=read(execution/'apply/tc.json');unshaped=payload['mode']=='unshaped_preflight'
    r.check_tc(applied,None if unshaped else payload['plan']['queues'])
    if payload['mode']=='online_fault':
        need(s['outcome']=='failed' and s['adjustments']==1 and 'Controlled failure' in s.get('error',''),'Partial failure not honestly reported')
        one=read(execution/'update/0/tc-after.json')
        original={v['handle']:v for v in applied['class']};changed={v['handle']:v for v in one['class']}
        need(original['1:10']['options']!=changed['1:10']['options'] and original['1:20']['options']==changed['1:20']['options'],'No actual partial update')
        need(final_zero_loss,'Controlled failure final baseline did not pass')
        return {'operation_id':manifest['operation_id'],'outcome':'expected_partial_failure_restored','identity_ref':cohort,'binding_ref':binding_ref,'strict_final_passed':True}
    if s['outcome']=='failed':
        need(bool(s.get('error')),'Failure lacks diagnostic')
        detail={}
        if online and (execution/'measurement/ended.json').exists() and (execution/'update/completed.json').exists():
            from math import ceil
            data={slot:read(execution/'measurement'/slot/'iperf.json') for slot in ('ue1','ue2')}
            update=read(operation/'online-update.json');completed=read(execution/'update/completed.json')
            start=max(ceil(p.instant(completed['completed_at']).timestamp()-v['start']['timestamp']['timesecs'])+6 for v in data.values())
            try:
                windows={stage:{slot:r.receive_window(value,a,b,boundary_tolerance=.2) for slot,value in data.items()}
                    for stage,a,b in (('initial',5,25),('updated',start,start+20))}
                failures=[]
                for stage,goals in (('initial',payload['requests']),('updated',update['requests'])):
                    for goal in goals:
                        value=windows[stage][goal['user_slot']]['mbps']
                        if not goal['min_mbps']<=value<=goal['max_mbps']:
                            failures.append({'stage':stage,'service_id':goal['service_id'],'actual_mbps':value,'minimum':goal['min_mbps'],'maximum':goal['max_mbps']})
                detail={'windows':windows,'failed_targets':failures}
                if 'Shared receiver target failed' in s['error']:need(bool(failures),'Reported target failure not reproduced')
            except ValueError:
                if 'Incomplete receiver window' not in s['error']:raise
        return {'operation_id':manifest['operation_id'],'outcome':'failed_restored','error':s['error'],**detail,'strict_final_passed':final_zero_loss,
                'measurement_complete':(execution/'measurement/ended.json').exists(),'identity_ref':cohort,'binding_ref':binding_ref}
    need(s['outcome']=='passed' or (feedback_mode and s['outcome']=='stopped'),'Measurement was not successful')
    measurement=execution/'measurement';data={slot:read(measurement/slot/'iperf.json') for slot in ('ue1','ue2')}
    duration=150 if online or feedback_mode else 30
    need(f.a.overlap_lower_bound(list(data.values()))>=duration-3,'Concurrent payload overlap failed')
    resources=fixture['items'];by_key={(v['kind'],v['metadata']['name']):v for v in resources}
    for v in obs['fixture']['resources']:
        current=by_key[v['kind'],v['name']]
        need(current['metadata']['uid']==v['uid'] and p.digest(current.get('spec',current.get('data',{})))==v['hash'],'Fixture snapshot no longer matches initial resource')
    paths=[]
    started=read(measurement/'started.json')['at'];ended=read(measurement/'ended.json')['at']
    access=(measurement/'envoy-access.txt').read_text(encoding='utf-8')
    backends={back:(measurement/(back+'.txt')).read_text(encoding='utf-8') for back in obs['fixture']['backends']}
    for req in payload['requests']:
        slot=req['user_slot'];raw=data[slot];back=f.backend(slot,req['destination']);binding=obs['bindings'][slot]
        need(all(c['local_host']==binding['ip'] and c['remote_host']=='192.168.244.128' and c['remote_port']==p.spec()['ingress'][slot]['nodePort']
            for c in raw['start']['connected']),'Wrong UE/tunnel/entry')
        mapped={'name':req['destination'],'listener':'compose-'+slot,'cluster':back,'listenPort':p.spec()['ingress'][slot]['listenerPort']}
        logs=[]
        for line in access.splitlines():
            try:v=json.loads(line)
            except ValueError:continue
            if v.get('user_slot')==slot and v.get('experiment')==f.VERSION:logs.append(json.dumps({**v,'business_class':v.get('destination')}))
        path=f.a.m4.validate_flow(raw,'\n'.join(logs),backends[back],'\n'.join(v for k,v in backends.items() if k!=back),mapped,
            {'configVersion':f.VERSION,'minimumPayloadBytes':16384},by_key['Service',back]['spec']['clusterIP'],
            obs['fixture']['pods'][f.NS][obs['fixture']['proxy_pod']]['ip'],started,ended,'downlink',duration)
        paths.append({'user_slot':slot,'service_id':req['service_id'],'destination':req['destination'],**path})
    need(paths==read(measurement/'path-verification.json'),'Raw proxy/backend evidence differs')
    need(len({v['cookie'] for v in paths})==2,'Cookies reused')
    before=(measurement/'upf-upf-before-interfaces.txt').read_text()
    after=(measurement/'upf-upf-after-interfaces.txt').read_text()
    need(all(b>a for a,b in zip(r.m1.path_counters(before),r.m1.path_counters(after))),'No bidirectional UPF payload counter increase')
    if not unshaped:
        final=read(execution/'apply/tc-after-traffic.json')
        if not online and not feedback_mode:r.check_tc(final,payload['plan']['queues'])
        need(r.counter_growth(applied,final,data)==read(execution/'counter-growth.json'),'Queue payload counters differ')
    if feedback_mode:
        audit_feedback(release,operation,payload,s,data,r,final)
    elif online:
        need(all(v=='300s' for v in read(execution/'routing/active-listeners.json')['idle_timeout'].values()),'Sustained control timeout not active')
        need(all(v=='60s' for v in read(execution/'restore-routing/active-listeners.json')['idle_timeout'].values()),'Baseline listener timeout not restored')
        update=read(operation/'online-update.json');p.validate(update['plan'],update['requests'],update['observation'],shared=True,at=p.instant(update['plan']['created_at']))
        r.check_tc(final,update['plan']['queues'])
        need(p.digest(update)==p.digest(read(execution/'update/intent.json')),'Update binding differs')
        need(update['observation']['bindings']==obs['bindings'],'Online sessions changed')
        need(s['adjustments']==1 and s['continuous'] is True and 0<=s['update']['response_seconds']<=60,'Invalid online update/response')
        for index in (0,1):
            command=read(execution/'update'/str(index)/'command.json')
            need(command['returncode']==0,'Online class write failed')
            lines=(execution/'update'/str(index)/'tc-batch.txt').read_text().splitlines()
            need(len(lines)==1 and lines[0].startswith('class change '),'Online update deletes/rebuilds queue')
        from math import ceil
        start=max(ceil(p.instant(s['update']['completed_at']).timestamp()-v['start']['timestamp']['timesecs'])+6 for v in data.values())
        for stage,a,b,demands in (('initial',5,25,payload['requests']),('updated',start,start+20,update['requests'])):
            windows={v['user_slot']:r.receive_window(data[v['user_slot']],a,b,boundary_tolerance=.2) for v in demands}
            need(windows==s['windows'][stage],'Receiver windows differ from bytes')
            need(sum(v['mbps'] for v in windows.values())<=10.2,'Aggregate excessive')
            need(all(v['min_mbps']<=windows[v['user_slot']]['mbps']<=v['max_mbps'] for v in demands),'Shared goal missed')
    else:
        for req in payload['requests']:
            w=r.receive_window(data[req['user_slot']],5,25);target=s['targets'][req['user_slot']]
            need(all(w[k]==target[k] for k in w),'Receiver summary differs from raw')
            need(w['mbps']>=10 if unshaped else .8*req['max_mbps']<=w['mbps']<=1.15*req['max_mbps'],'Rate target missed')
    return {'operation_id':manifest['operation_id'],'outcome':'passed' if final_zero_loss else 'failed_final_baseline',
        'reported_outcome':s['outcome'],'strict_final_passed':final_zero_loss,
        'baseline_finding':None if final_zero_loss else 'Historical verifier accepted nonzero packet loss; independently reclassified',
        'cookies':[v['cookie'] for v in paths],
        'windows':s.get('windows',s.get('targets')),'pod_count':sum(len(v) for v in expected.values()),'identity_ref':cohort,'binding_ref':binding_ref}


def audit_feedback(release,operation,payload,s,data,r,final):
    """Recompute F5 from raw receiver sockets, actual commands and application bytes."""
    from math import ceil
    item=importlib.util.spec_from_file_location('audited_feedback_policy',release/'scripts/cnf-feedback-policy.py')
    q=importlib.util.module_from_spec(item);item.loader.exec_module(q)
    execution=operation/'execution';p=r.p;requests=payload['requests'];q.validate_goals(requests)
    need(payload['authorization']==q.AUTHORIZATION,'Missing immutable feedback authorization')
    value=read(operation/'feedback-decision.json');need(value==read(execution/'feedback-decision.json'),'Feedback decision differs')
    obs=value['observation'];decision=value['decision']
    need(read(operation/'issued'/(p.digest(obs)+'.json'))==obs,'Feedback evidence was not issued')
    need(obs['bindings']==payload['observation']['bindings'] and obs['fixture_ref']==payload['observation']['fixture_ref'],'Feedback identity changed')
    check=read(execution/'before-feedback/protected-check.json')
    q.validate_decision(decision,requests,obs,read(operation/'receipt.json')['operation_id'],at=p.instant(check['at']))
    need(s['decision_ref']==p.digest(value) and s['feedback_action']==decision['action'] and s['feedback_reason']==decision['reason'],'Feedback result binding differs')
    first=read(execution/'telemetry/first.json');last=read(execution/'telemetry/last.json')
    windows={slot:q.evidence_window(first[slot],last[slot]) for slot in ('ue1','ue2')}
    need(windows==read(execution/'telemetry/windows.json'),'Socket telemetry differs from original counters')
    for slot,v in windows.items():
        need(last[slot]['bytes_received']<=data[slot]['end']['sum_received']['bytes']+65536,'TCP count exceeds application bytes without bound')
    if payload.get('test_fault')=='missing_telemetry':need(obs['telemetry_status']=='insufficient' and obs['telemetry']=={},'Missing-data probe exposed hidden samples')
    else:need(obs['telemetry_status']=='complete' and obs['telemetry']==windows,'Model did not receive original telemetry')
    owned=q.fault_queues(requests) if payload.get('test_fault')=='owned_cap' else payload['plan']['queues']
    need(obs['configuration']==owned and obs['owned_configuration'] is True,'Configuration ownership differs')
    if payload.get('test_fault')=='owned_cap':
        r.check_tc(read(execution/'fault/tc.json'),owned)
        need(read(execution/'fault/command.json')['returncode']==0,'Controlled fault did not execute')
    repair=decision['action']=='repair';need(s['adjustments']==int(repair) and s['continuous'] is True,'Invalid feedback count/continuity')
    if repair:
        plan=value['plan'];p.validate(plan,requests,obs,shared=True,at=p.instant(plan['created_at']))
        need(plan['requests']==payload['plan']['requests'],'Repair changed original goals')
        r.check_tc(read(execution/'repair/tc-before.json'),owned)
        for index in (0,1):
            folder=execution/'repair'/str(index);command=read(folder/'command.json')
            need(command['returncode']==0,'Repair command failed')
            lines=(folder/'tc-batch.txt').read_text().splitlines()
            need(lines==[r.tc_commands(plan['queues'],update=True)[index]],'Repair escaped fixed class-change commands')
        changed=read(execution/'repair/completed.json')
        need(changed['plan_ref']==plan['plan_ref'] and changed['at']==s['repair_completed_at'],'Repair completion differs')
        r.check_tc(final,plan['queues'])
        start=max(ceil(p.instant(changed['at']).timestamp()-v['start']['timestamp']['timesecs'])+6 for v in data.values())
    else:
        need(value['plan'] is None and not (execution/'repair').exists(),'Nonrepair action wrote a repair')
        r.check_tc(final,owned);start=100
    for stage,a,b in (('before',5,25),('after',start,start+20)):
        actual={slot:r.receive_window(raw,a,b,boundary_tolerance=.2) for slot,raw in data.items()}
        need(actual==s['windows'][stage],'Application receiver summary differs from raw')
        need(sum(v['mbps'] for v in actual.values())<=10.2,'Excess aggregate receive rate')
    met=all(v['min_mbps']<=s['windows']['after'][v['user_slot']]['mbps']<=v['max_mbps'] for v in requests)
    need(met==s['targets_met'],'Application target result differs')
    need(s['outcome']==('stopped' if decision['action']=='stop' else 'passed' if met else 'failed'),'Stopped feedback was treated as success')
    need(all(v=='300s' for v in read(execution/'routing/active-listeners.json')['idle_timeout'].values()),'Sustained timeout not active')
    need(all(v=='60s' for v in read(execution/'restore-routing/active-listeners.json')['idle_timeout'].values()),'Listener timeout not restored')


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('archives',type=Path);parser.add_argument('--fixture',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    fixture=read(args.fixture);rows=[]
    for folder in sorted(args.archives.iterdir()):
        if folder.is_dir():rows.append(audit(folder,fixture))
    cookies=[c for row in rows for c in row.get('cookies',[])];need(len(cookies)==len(set(cookies)),'Cookie reused across operations')
    need(len({v['identity_ref'] for v in rows})==1 and len({v['binding_ref'] for v in rows})==1,'Protected identities/sessions changed between operations')
    findings=[{'operation_id':v['operation_id'],'outcome':v['outcome'],'detail':v['baseline_finding']} for v in rows if v.get('baseline_finding')]
    result={'outcome':'completed_with_findings' if findings else 'passed','operations':len(rows),'successful_measurements':sum(v['outcome']=='passed' for v in rows),
            'findings':findings,
            'identity_cohorts':1,'session_cohorts':1,'rows':rows}
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Offline audit completed:',len(rows),'operations;',len(findings),'findings;',result['outcome'])


if __name__=='__main__':main()
