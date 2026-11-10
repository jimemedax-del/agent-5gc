#!/usr/bin/env python3
"""F5 detached transaction. Live receiver TCP counters, at most one repair."""
import copy
from datetime import timedelta
import importlib.util
import json
import math
import os
from pathlib import Path
import time


def load(name,path):
    item=importlib.util.spec_from_file_location(name,path);value=importlib.util.module_from_spec(item);item.loader.exec_module(value);return value


r=load('feedback_runtime',Path(__file__).with_name('cnf-compose-runtime.py'))
q=load('feedback_policy',Path(__file__).with_name('cnf-feedback-policy.py'))
p,f,need=r.p,r.f,r.need


def read(path):return json.loads(path.read_text(encoding='utf-8'))


def atomic(path,value):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(value,allow_nan=False),encoding='utf-8');tmp.replace(path)


def receiver_sample(binding,slot,op):
    need(len(op)==32 and all(c in '0123456789abcdef' for c in op),'Invalid operation')
    before=time.monotonic()
    script=('read p s < /tmp/cnf-compose-'+op+'.pid; '
        'case "$p" in ""|*[!0-9]*) exit 2;; esac; '
        't=$(awk \'{print $22}\' /proc/$p/stat); [ "$s" = "$t" ] || exit 3; '
        'echo "$p $s"; ss -HtinepO')
    raw=r.m1.kube('-n','free5gc','exec',binding['pod'],'--','sh','-ec',script,timeout=5).stdout
    stamp=p.now();after=time.monotonic()
    need(after-before<=3,'Receiver query too slow')
    return {**q.parse_receiver(raw,binding['ip'],p.spec()['ingress'][slot]['nodePort']),
        'monotonic':(before+after)/2,'observed_at':stamp.isoformat(),'raw':raw,'query_seconds':after-before}


def observe(folder):
    need(not (folder/'result.json').exists(),'Feedback transaction complete')
    state=read(folder/'feedback-state.json')
    if state['status']!='ready':return state
    doc=state['observation']
    need(p.now()<p.instant(doc['expires_at']),'Feedback evidence expired')
    path=folder/'issued';path.mkdir(exist_ok=True)
    issued=path/(p.digest(doc)+'.json')
    if not issued.exists():issued.write_text(json.dumps(doc),encoding='utf-8')
    return state


def submit(folder,operation_id,decision,observation,plan):
    receipt=read(folder/'receipt.json')['payload']
    need(receipt['mode']=='feedback','Not a feedback transaction')
    need(not (folder/'result.json').exists(),'Feedback transaction completed')
    issued=folder/'issued'/(p.digest(observation)+'.json')
    need(issued.is_file() and read(issued)==observation,'Unissued feedback observation')
    need(observation['bindings']==receipt['observation']['bindings'] and observation['fixture_ref']==receipt['observation']['fixture_ref'],
        'Feedback session/fixture changed')
    q.validate_decision(decision,receipt['requests'],observation,operation_id)
    if decision['action']=='repair':p.validate(plan,receipt['requests'],observation,shared=True)
    else:need(plan is None,'Nonrepair decision cannot carry a plan')
    value={'decision':decision,'observation':observation,'plan':plan}
    path=folder/'feedback-decision.json';temporary=folder/('feedback-'+p.digest(value)+'.tmp')
    temporary.write_text(json.dumps(value,allow_nan=False),encoding='utf-8')
    try:os.link(temporary,path)
    except FileExistsError:need(read(path)==value,'Feedback already claimed; never replace/replay')
    finally:temporary.unlink(missing_ok=True)
    return {'operation_id':operation_id,'decision_ref':p.digest(value),'status':'accepted'}


def run(folder,requests,observation,plan,operation_id,authorization,*,test_fault='none'):
    need(test_fault in ('none','owned_cap','missing_telemetry'),'Unknown operator-only fault')
    need(authorization==q.AUTHORIZATION,'Explicit bounded feedback authorization required')
    q.validate_goals(requests)
    execution=folder/'execution';execution.mkdir(exist_ok=False)
    r.save(execution,'inputs.json',{'requests':requests,'observation':observation,'plan':plan,'operation_id':operation_id,
        'authorization':authorization,'test_fault':test_fault})
    summary={'outcome':'failed','restoration':'not_required','strict_final':False,'mutated':False,
        'plan_ref':plan['plan_ref'],'adjustments':0,'continuous':False,'measurement_revision':'f5-receiver-v1'}
    pod=observation['fixture']['proxy_pod'];current=None;decision=None;changed=None;first_samples=None;telemetry=None
    lease=time.monotonic()+210
    with f.legacy.Backend() as guard:
        try:
            p.validate(plan,requests,observation,shared=True)
            r.fast_check(observation,execution/'initial')
            need(f.routes(pod)==observation['routes'] and r.tc_shape(r.tc(pod))==observation['queue_shape'],'Initial runtime drift')
            summary['mutated']=True
            f.set_routes(pod,{v['user_slot']:v['destination'] for v in requests},execution/'routing',idle_timeout_seconds=300)
            current=copy.deepcopy(plan['queues'])
            r.write_tc(pod,r.tc_commands(current),execution/'apply');applied=r.tc(pod);r.check_tc(applied,current)
            r.save(execution/'apply','tc.json',applied)
            if test_fault=='owned_cap':
                current=q.fault_queues(requests)
                r.write_tc(pod,r.tc_commands(current,update=True),execution/'fault')
                actual=r.tc(pod);r.check_tc(actual,current);r.save(execution/'fault','tc.json',actual)
            atomic(folder/'feedback-state.json',{'status':'sampling'})
            origin=None;sample_error=None;completed=False
            def tick(elapsed):
                nonlocal origin,first_samples,telemetry,decision,changed,current,sample_error,completed
                need(time.monotonic()<lease,'Feedback worker lease expired')
                if origin is None:origin=p.now()-timedelta(seconds=elapsed)
                if completed:return
                need(elapsed<90,'Feedback deadline expired; restore without retry')
                if first_samples is None and sample_error is None and elapsed>=5:
                    try:
                        first_samples={slot:receiver_sample(observation['bindings'][slot],slot,operation_id) for slot in ('ue1','ue2')}
                        r.save(execution/'telemetry','first.json',first_samples)
                    except Exception as error:
                        sample_error=type(error).__name__+': '+str(error)
                        r.save(execution/'telemetry','sampling-error.json',{'error':sample_error})
                if telemetry is None and sample_error is None and first_samples and time.monotonic()-max(v['monotonic'] for v in first_samples.values())>=20:
                    try:
                        last={slot:receiver_sample(observation['bindings'][slot],slot,operation_id) for slot in ('ue1','ue2')}
                        r.save(execution/'telemetry','last.json',last)
                        telemetry={slot:q.evidence_window(first_samples[slot],last[slot]) for slot in ('ue1','ue2')}
                        r.save(execution/'telemetry','windows.json',telemetry)
                    except Exception as error:
                        sample_error=type(error).__name__+': '+str(error)
                        r.save(execution/'telemetry','sampling-error.json',{'error':sample_error})
                if telemetry is None and sample_error is None:return
                if test_fault=='missing_telemetry' and elapsed<30:return
                stamp=p.now();deadline=origin+timedelta(seconds=90)
                actual=r.tc(pod);r.check_tc(actual,current)
                last_stamp=min(p.instant(v['last']['observed_at']) for v in telemetry.values()) if telemetry else stamp
                expires=min(stamp+timedelta(seconds=30),last_stamp+timedelta(seconds=30),deadline)
                live={**observation,'observed_at':stamp.isoformat(),'expires_at':expires.isoformat(),
                    'feedback_operation_id':operation_id,'decision_deadline':deadline.isoformat(),
                    'configuration':copy.deepcopy(current),'owned_configuration':True,'queue_shape':r.tc_shape(actual),
                    'telemetry_status':'complete' if telemetry and not sample_error and test_fault!='missing_telemetry' else 'insufficient',
                    'telemetry':telemetry if test_fault!='missing_telemetry' else {},'telemetry_source':'ue_tcp_info_bytes_received'}
                atomic(folder/'feedback-state.json',{'status':'ready','observation':live})
                path=folder/'feedback-decision.json'
                if not path.exists():return
                value=read(path);given=value['observation'];decision=value['decision']
                q.validate_decision(decision,requests,given,operation_id)
                need(given['bindings']==observation['bindings'] and given['fixture_ref']==observation['fixture_ref'],'Feedback binding differs')
                need(given['configuration']==current and given['queue_shape']==r.tc_shape(actual),'Configuration changed after observation')
                r.fast_check(observation,execution/'before-feedback',during_traffic=True)
                actual=r.tc(pod);r.check_tc(actual,current)
                need(r.tc_shape(actual)==given['queue_shape'],'Configuration drift before feedback')
                r.save(execution,'feedback-decision.json',value)
                if decision['action']=='repair':
                    p.validate(value['plan'],requests,given,shared=True)
                    summary['adjustments']=1
                    r.save(execution/'repair','tc-before.json',actual)
                    next_queues=value['plan']['queues']
                    for index,command in enumerate(r.tc_commands(next_queues,update=True)):
                        r.write_tc(pod,[command],execution/'repair'/str(index))
                        slot='ue1' if index==0 else 'ue2';current['classes'][slot]=copy.deepcopy(next_queues['classes'][slot])
                        r.save(execution/'repair'/str(index),'tc-after.json',r.tc(pod))
                    r.check_tc(r.tc(pod),next_queues);changed=p.now()
                    r.save(execution/'repair','completed.json',{'at':changed.isoformat(),'plan_ref':value['plan']['plan_ref']})
                completed=True
                summary.update(feedback_action=decision['action'],feedback_reason=decision['reason'],decision_ref=p.digest(value),
                    response_seconds=(p.now()-last_stamp).total_seconds())
                atomic(folder/'feedback-state.json',{'status':'decided','action':decision['action']})
            raw,paths=r.measure(execution/'measurement',observation,requests,operation_id,duration=150,tick=tick)
            need(completed,'No feedback decision')
            final=r.tc(pod);r.check_tc(final,current);r.save(execution/'apply','tc-after-traffic.json',final)
            r.save(execution,'counter-growth.json',r.counter_growth(applied,final,raw))
            # Live counters trigger the decision; final success requires application-received bytes.
            start=max(math.ceil(changed.timestamp()-v['start']['timestamp']['timesecs'])+6 for v in raw.values()) if changed else 100
            need(start+20<=150,'Insufficient post-feedback window')
            windows={slot:r.receive_window(value,start,start+20,boundary_tolerance=.2) for slot,value in raw.items()}
            met=all(v['min_mbps']<=windows[v['user_slot']]['mbps']<=v['max_mbps'] for v in requests)
            need(sum(v['mbps'] for v in windows.values())<=10.2,'Excess aggregate rate')
            initial={slot:r.receive_window(value,5,25,boundary_tolerance=.2) for slot,value in raw.items()}
            summary.update(outcome='passed' if met and decision['action']!='stop' else 'stopped' if decision['action']=='stop' else 'failed',
                continuous=True,windows={'before':initial,'after':windows},targets_met=met,
                repair_completed_at=changed.isoformat() if changed else None)
            r.save(execution,'verification.json',{'windows':summary['windows'],'paths':paths,'decision':decision})
        except Exception as error:summary['error']=type(error).__name__+': '+str(error)
        finally:
            atomic(folder/'feedback-state.json',{'status':'restoring'})
            try:
                if summary['mutated']:
                    actual=r.tc(pod);r.save(execution/'restore','tc-before.json',actual)
                    if any(v['kind']=='htb' for v in actual['qdisc']):
                        r.check_tc(actual,current,partial=True);r.write_tc(pod,['qdisc del dev eth0 root handle 1:'],execution/'restore')
                    else:r.check_tc(actual)
                    f.set_routes(pod,observation['routes'],execution/'restore-routing')
                    clean=r.tc(pod);r.check_tc(clean);r.save(execution/'restore','tc-after.json',clean)
                    need(f.routes(pod)==observation['routes'],'Routes not restored');summary['restoration']='restored'
                r.fast_check(observation,execution/'final')
                guard.topology=observation['protected_topology'];guard.pod=guard.topology['contention']['pod']
                need(guard.observe(execution/'final-protected')==observation['protected'],'Protected baseline changed')
                r.m1.baseline(execution,'strict-final');summary['strict_final']=True
            except Exception as error:summary.update(outcome='failed',restoration='failed',restore_error=type(error).__name__+': '+str(error))
            atomic(folder/'feedback-state.json',{'status':'finished'});r.save(execution,'summary.json',summary)
    return summary
