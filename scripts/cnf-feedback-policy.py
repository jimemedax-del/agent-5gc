#!/usr/bin/env python3
"""Pure F5 decision gate. No model output can change goals or choose commands."""
import copy
import importlib.util
import math
import re
from pathlib import Path

_s=importlib.util.spec_from_file_location('feedback_compose_policy',Path(__file__).with_name('cnf-compose-policy.py'))
p=importlib.util.module_from_spec(_s);_s.loader.exec_module(p)
need=p.need
AUTHORIZATION='允许根据实测结果，在本事务内最多一次恢复符合原目标的带宽配置；不得降低最低目标或改变用户与后端'


def parse_receiver(raw,local_host,peer_port):
    lines=raw.splitlines();need(lines and re.fullmatch(r'\d+ \d+',lines[0]),'Missing operation PID marker')
    marker=lines[0];pid=marker.split()[0];found=[]
    for line in lines[1:]:
        fields=line.split()
        if len(fields)<5 or fields[0]!='ESTAB':continue
        local,peer=fields[3],fields[4]
        if not local.startswith(local_host+':') or peer!='192.168.244.128:'+str(peer_port):continue
        count=re.search(r'\bbytes_received:(\d+)\b',line);inode=re.search(r'\bino:(\d+)\b',line)
        if count and int(count[1])>65536 and inode and re.search(r'\bpid='+pid+r'\b',line):
            found.append({'pid_marker':marker,'bytes_received':int(count[1]),'socket':{'local_host':local_host,
                'local_port':int(local.rsplit(':',1)[1]),'peer_host':'192.168.244.128','peer_port':peer_port,'inode':inode[1]}})
    need(len(found)==1,'Missing/ambiguous operation-owned receiver socket')
    return found[0]


def validate_goals(requests):
    requests=p.validate_requests(requests,shared=True)
    p.queues(requests,True)
    for r in requests:
        expected=(6,8,'high','edge') if r['service_id']=='video-test' else (1.5,2,'low','core')
        need((r['min_mbps'],r['max_mbps'],r['priority'],r['destination'])==expected,'Unsupported feedback goals')
    return requests


def fault_queues(requests):
    """Operator-only controlled actuator fault, never selected by the model."""
    value=copy.deepcopy(p.queues(validate_goals(requests),True))
    video=next(r['user_slot'] for r in requests if r['service_id']=='video-test')
    value['classes'][video]={'rate':2,'ceil':2,'prio':0}
    return value


def evidence_window(first,last):
    for sample in (first,last):
        socket=sample['socket']
        parsed=parse_receiver(sample['raw'],socket['local_host'],socket['peer_port'])
        need(all(sample[k]==v for k,v in parsed.items()),'Receiver raw/derived evidence differs')
        need(type(sample['monotonic']) in (int,float) and math.isfinite(sample['monotonic']),'Invalid receiver clock')
        need(0<=sample['query_seconds']<=3,'Receiver query too slow')
        p.instant(sample['observed_at'])
    need(first['socket']==last['socket'],'Receiver socket changed')
    need(first['pid_marker']==last['pid_marker'],'Receiver process changed')
    seconds=last['monotonic']-first['monotonic']
    need(19.5<=seconds<=30,'Insufficient/oversized telemetry window')
    need(all(type(s['bytes_received']) is int and s['bytes_received']>=0 for s in (first,last)),'Invalid receiver count')
    count=last['bytes_received']-first['bytes_received']
    need(count>0,'No received data')
    return {'seconds':seconds,'received_bytes':count,'mbps':count*8/seconds/1e6,
            'first':first,'last':last}


def classify(requests,document):
    validate_goals(requests)
    if document.get('telemetry_status')!='complete':return 'stop','insufficient_evidence'
    rates={}
    try:
        for r in requests:
            slot=r['user_slot'];v=document['telemetry'][slot]
            recomputed=evidence_window(v['first'],v['last'])
            need(v==recomputed,'Derived telemetry differs from original counters')
            need(v['first']['socket']['local_host']==document['bindings'][slot]['ip'],'Receiver binding differs')
            need(v['first']['socket']['peer_host']=='192.168.244.128'
                 and v['first']['socket']['peer_port']==p.spec()['ingress'][slot]['nodePort'],'Wrong receiver peer')
            need(math.isfinite(v['mbps']),'Nonfinite receiver rate')
            need(0<=p.instant(document['observed_at']).timestamp()-p.instant(v['last']['observed_at']).timestamp()<=30,'Stale receiver window')
            rates[slot]=v['mbps']
    except (ValueError,TypeError,KeyError):return 'stop','insufficient_evidence'
    correct=document.get('configuration')==p.queues(requests,True)
    met=all(r['min_mbps']<=rates[r['user_slot']]<=r['max_mbps'] for r in requests)
    if correct and met:return 'maintain','goals_met'
    if not correct and document.get('configuration')==fault_queues(requests) and document.get('owned_configuration') is True:
        return 'repair','owned_config_mismatch'
    return 'stop','unknown_cause'


def validate_decision(value,requests,observation,operation_id,*,at=None):
    at=at or p.now()
    need(observation['feedback_operation_id']==operation_id,'Feedback operation mismatch')
    need(p.instant(observation['observed_at'])<=at<p.instant(observation['expires_at']),'Feedback observation expired/future')
    need(at<p.instant(observation['decision_deadline']),'Feedback deadline expired')
    need(value['observation_ref']==p.digest(observation),'Feedback evidence reference differs')
    need((value['action'],value['reason'])==classify(requests,observation),'Unsupported diagnosis/action')
    refs=value['evidence_refs']
    need(isinstance(refs,list) and refs and len(set(refs))==len(refs),'Missing/duplicate evidence references')
    allowed={'configuration','telemetry_status','telemetry.ue1','telemetry.ue2'}
    need(set(refs)<=allowed,'Unknown evidence reference')
    required={'telemetry_status'} if value['reason']=='insufficient_evidence' else {'configuration','telemetry.ue1','telemetry.ue2'}
    need(required<=set(refs),'Diagnosis lacks required evidence references')
    need(isinstance(value['explanation'],str) and 0<len(value['explanation'])<=1200,'Missing diagnosis explanation')
    return value
