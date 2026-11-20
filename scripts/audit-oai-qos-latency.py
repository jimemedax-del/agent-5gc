#!/usr/bin/env python3
"""Independent audit of raw synthetic RTT, bulk receipt, PFCP binding and timing.

Accepts measurement integrity, never declares a latency SLA or formal QoS gate.
"""
import argparse
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re

spec=importlib.util.spec_from_file_location('wire',Path(__file__).with_name('audit-oai-native-qos.py'))
wire=importlib.util.module_from_spec(spec);spec.loader.exec_module(wire)


def read(path): return json.loads(path.read_text(encoding='utf-8'))


def stats(values):
    values=sorted(values)
    if not values: return {'count':0,'p50Ms':None,'p95Ms':None,'p99Ms':None,'maxMs':None}
    return {'count':len(values),**{'p'+str(p)+'Ms':values[max(0,math.ceil(p*len(values)/100)-1)] for p in [50,95,99]},
            'maxMs':max(values),'meanMs':sum(values)/len(values)}


def classes(raw):
    result={}
    for block in raw.split('\n\n'):
        row=re.search(r'^class htb (\S+).*? rate (\S+)',block,re.M)
        count=re.search(r'Sent (\d+) bytes (\d+) pkt',block)
        if row and count: result[row[1]]={'rate':row[2],'bytes':int(count[1]),'packets':int(count[2]),'raw':block}
    return result


def audit(folder):
    initial=read(folder/'initial.json');result=read(folder/'result.json')
    qers=wire.wire_qers(folder/'pfcp.pcap')
    expected={'idle':None,'congested':None,'gbr-6-2':{'ue1':6,'ue2':2},'gbr-2-6':{'ue1':2,'ue2':6},'withdrawn':None}
    checks={name:True for name in ['completePhases','monotonicTcpRecords','validatedEchoPayloads',
        'icmpSummaryReconciled','bulkReceiptsReconciled','probesInsideCongestionWindows','nativeRatesAndCounterDeltas',
        'wireQerAndUeBinding','nativePoliciesWithdrawn','podContainersStable','echoServerReconciled']}
    if initial.get('nativeFlowFqCodel'): checks['nativeFlowQueuesFollowQerClasses']=True
    checks['completePhases']=result.get('executionComplete') is True
    checks['podContainersStable']=result.get('podContainersStable') is True
    identity_path=folder/'final-pod-identity.json'
    if identity_path.exists(): checks['podContainersStable'] &= initial['podIdentity']==read(identity_path)
    checks['nativePoliciesWithdrawn']=not result.get('remainingApplicationPolicies',{'unknown':True}) and not read(folder/'active-policies.json')
    checks['validatedEchoPayloads']=not result.get('clientCleanupErrors')
    for ue,info in initial['sessions'].items():
        selected=[q for q in qers if q['gbr'] and any(p['ueIp']==info['ip'] for p in q['pdrRefs'])]
        wanted=[6000,2000] if ue=='ue1' else [2000,6000]
        checks['wireQerAndUeBinding'] &= len(selected)==2 and [q['gbr']['dlKbps'] for q in selected]==wanted and all(
            q['qfi'] is not None and 0<q['qfi']<64 and q['mbr']['dlKbps']==8000 and len(q['pdrRefs'])==2 for q in selected)
    summaries={};success_total=0;queue_observations={};bulk_gbr_met=True
    for phase,targets in expected.items():
        queue_observations[phase]=[]
        paths=sorted((folder/phase).glob('round-*.json'))
        checks['completePhases'] &= len(paths)==3
        accum={u:{'tcp':[],'tcpAttempts':0,'tcpFailures':0,'icmp':[],'sent':0,'received':0,'bulk':[], 'rounds':[]} for u in initial['sessions']}
        for path in paths:
            record=read(path)
            queue_observations[phase].append({'round':record['index'],'flowActivations':{
                parent:int(count) for parent,count in re.findall(
                    r'qdisc fq_codel \S+ parent (1:\S+)[\s\S]*?new_flow_count (\d+)',record['qdiscAfter'])}})
            checks['completePhases'] &= record['phase']==phase and record['congested']==(phase!='idle')
            before,after=classes(record['nativeClassesBefore']),classes(record['nativeClassesAfter'])
            if initial.get('nativeFlowFqCodel'):
                leaves={handle for handle,c in after.items() if re.search(r'parent 1:(?!fffe\b)',c['raw'])}
                queues=re.findall(r'^qdisc fq_codel \S+ parent (1:\S+)',record['qdiscAfter'],re.M)
                checks['nativeFlowQueuesFollowQerClasses'] &= bool(leaves) and len(queues)==len(leaves) and set(queues)==leaves
            checks['nativeRatesAndCounterDeltas'] &= after.get('1:fffe',{}).get('rate')=='10Mbit'
            if targets is None:
                checks['nativePoliciesWithdrawn'] &= len(after)==5 and all(v['rate']=='1Kbit' for k,v in after.items() if k!='1:fffe')
            for t in record['tcp']:
                ue=t['ue'];client=t['client'];rows=client['rows'];a=accum[ue]
                checks['monotonicTcpRecords'] &= (client['sourceIp']==initial['sessions'][ue]['ip'] and
                    client['host']=='192.168.244.128' and client['port']==18998 and client['deadlineMs']==1000 and
                    client['requestBytes']==64 and client['responseBytes']==64 and 15<=client['durationSeconds']<17 and
                    bool(rows) and [x['seq'] for x in rows]==list(range(len(rows))))
                for index,x in enumerate(rows):
                    checks['monotonicTcpRecords'] &= math.isfinite(x['elapsedMs']) and 0<x['elapsedMs']<1500 and (
                        index==0 or x['startOffsetSeconds']>=rows[index-1]['startOffsetSeconds']+rows[index-1]['elapsedMs']/1000-0.001)
                    checks['monotonicTcpRecords'] &= abs((x['wallStart']-rows[0]['wallStart'])-
                        (x['startOffsetSeconds']-rows[0]['startOffsetSeconds']))<0.05
                    checks['validatedEchoPayloads'] &= (x['ok'] in [0,1] and (not x['ok'] or (x['receivedBytes']==64 and x['error']=='')))
                good=[x['elapsedMs'] for x in rows if x['ok']]
                success_total+=len(good);a['tcp']+=good;a['tcpAttempts']+=len(rows);a['tcpFailures']+=len(rows)-len(good)
                if phase!='idle':
                    flow=next(x for x in record['flows'] if x['ue']==ue)
                    checks['probesInsideCongestionWindows'] &= all(
                        flow['startedAt']+1<x['wallStart'] and x['wallStart']+x['elapsedMs']/1000<flow['finishedAt'] for x in rows)
                a['rounds'].append({'index':record['index'],'tcpSuccessful':stats(good),'tcpAttempts':len(rows),'tcpFailures':len(rows)-len(good)})
            for p in record['ping']:
                a=accum[p['ue']];raw=p['stdout']
                summary=re.search(r'(\d+) packets transmitted, (\d+) received',raw)
                parsed=re.findall(r'icmp_seq=(\d+).*?time=([\d.]+) ms',raw)
                assert summary,'Missing ping summary'
                sent,received=map(int,summary.groups())
                contract=initial['contract']['icmp']
                # iputils with BOTH -c and -w waits for count replies until the
                # deadline; it may send more than count probes. Reconcile actual
                # sent/replied values. New runs omit -w and send exactly 150.
                count_ok=sent==contract['count'] if 'deadlineSeconds' not in contract else (
                    0<sent<=math.ceil(contract['deadlineSeconds']/contract['intervalSeconds'])+1)
                checks['icmpSummaryReconciled'] &= count_ok and received==len(parsed) and len({x[0] for x in parsed})==received and all(int(x[0])<=sent for x in parsed)
                a['sent']+=sent;a['received']+=received;a['icmp'] += [float(x[1]) for x in parsed]
            checks['completePhases'] &= len(record['flows'])==(0 if phase=='idle' else 2)
            for f in record['flows']:
                value=f['iperf'];ue=f['ue'];rx=value['end']['sum_received'];intervals=[x['sum'] for x in value['intervals']]
                checks['bulkReceiptsReconciled'] &= (value['start']['test_start']['omit']==0 and value['start']['test_start']['reverse']==1
                    and value['start']['connected'][0]['local_host']==initial['sessions'][ue]['ip']
                    and value['start']['test_start']['duration']==20 and 19<=rx['seconds']<=f['finishedAt']-f['startedAt']+0.1
                    and sum(x['bytes'] for x in intervals)==rx['bytes']
                    and abs(sum(x['seconds'] for x in intervals)-rx['seconds'])<0.001
                    and abs(rx['bytes']*8/rx['seconds']-rx['bits_per_second'])<1)
                accum[ue]['bulk'].append(rx['bits_per_second']/1e6)
                if targets:
                    bulk_gbr_met &= rx['bits_per_second']/1e6>=targets[ue]
                    seid=next(q['seid'] for q in qers if q['gbr'] and any(p['ueIp']==initial['sessions'][ue]['ip'] for p in q['pdrRefs']))
                    selected=[(handle,c) for handle,c in after.items() if re.search(
                        'parent 1:'+format(seid,'x')+r'(?: leaf \S+)? prio 0 rate '+str(targets[ue])+r'Mbit ceil 8Mbit',c['raw'])]
                    checks['nativeRatesAndCounterDeltas'] &= len(selected)==1 and all(
                        c['bytes']>before.get(handle,{}).get('bytes',-1) for handle,c in selected)
            if phase!='idle':
                # A bounded concurrency check, separate from any latency/SLA result.
                checks['probesInsideCongestionWindows'] &= abs(record['flows'][0]['startedAt']-record['flows'][1]['startedAt'])<1
        summaries[phase]={u:{'tcpSuccessful':stats(a['tcp']),'tcpAttempts':a['tcpAttempts'],
            'tcpFailures':a['tcpFailures'],'tcpFailureFraction':a['tcpFailures']/a['tcpAttempts'] if a['tcpAttempts'] else None,
            'icmp':stats(a['icmp']),'icmpSent':a['sent'],'icmpReceived':a['received'],
            'icmpLossFraction':1-a['received']/a['sent'] if a['sent'] else None,
            'bulkMeanMbps':sum(a['bulk'])/len(a['bulk']) if a['bulk'] else None,'rounds':a['rounds']}
            for u,a in accum.items()}
    echoed=[x for x in read(folder/'echo-server.json') if x.get('bytes')==64]
    checks['echoServerReconciled']=len(echoed)>=success_total and all(
        re.fullmatch(r'\d{8}x{56}',x['payload']) is not None for x in echoed)
    comparisons={}
    for phase in ['gbr-6-2','gbr-2-6','withdrawn']:
        comparisons[phase]={}
        for ue in initial['sessions']:
            baseline=summaries['congested'][ue]['tcpSuccessful']['p99Ms']
            measured=summaries[phase][ue]['tcpSuccessful']['p99Ms']
            comparisons[phase][ue]={'successfulTcpP99RatioToCongested':measured/baseline if baseline and measured is not None else None}
    return {'version':'r3-native-qos-synthetic-latency-audit-v1',
            'auditorSha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'measurementIntegrityAccepted':all(checks.values()),'checks':checks,'phases':summaries,'wireQers':qers,
            'descriptiveComparisons':comparisons,
            'nativeQueueObservations':queue_observations,
            'observedEffects':{'everyGbrBulkReceiverWindowMetRequestedRate':bulk_gbr_met,
                'allTcpTransactionsSucceeded':all(d['tcpFailures']==0 for rows in summaries.values() for d in rows.values()),
                'allIcmpEchoRepliesReceived':all(d['icmpSent']==d['icmpReceived'] for rows in summaries.values() for d in rows.values()),
                'multipleInnerFlowActivationsObserved':bool(initial.get('nativeFlowFqCodel')) and all(
                    bool(r['flowActivations']) and all(n>1 for n in r['flowActivations'].values())
                    for rows in queue_observations.values() for r in rows)},
            'formalLatencySlaEvaluated':False,'radioSlaVerified':False,'oneWayDelayMeasured':False,
            'tcpQuantilesInclude':'successful complete TCP transactions only; failures reported separately',
            'icmpLossMeaning':'missing ICMP echo replies, not direct user-plane packet loss measurement',
            'tcpLoadModel':'closed loop, maximum 20 requests/s per UE; no open-loop response-time claim',
            'icmpCountContract':'actual sent count with -c/-w deadline semantics' if 'deadlineSeconds' in initial['contract']['icmp'] else 'fixed 150 sent per round',
            'podStabilityEvidence':'raw initial/final identities reconciled' if identity_path.exists() else 'legacy producer comparison only',
            'evidenceSha256':{str(p.relative_to(folder)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob('*')) if p.is_file()}}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();result=audit(args.run)
    with args.out.open('x',encoding='utf-8') as f:json.dump(result,f,indent=2,allow_nan=False)
    print(json.dumps({'accepted':result['measurementIntegrityAccepted'],'checks':result['checks'],
        'phases':{p:{u:{k:v for k,v in d.items() if k!='rounds'} for u,d in rows.items()} for p,rows in result['phases'].items()}}))
    return 0 if result['measurementIntegrityAccepted'] else 1


if __name__=='__main__':raise SystemExit(main())
