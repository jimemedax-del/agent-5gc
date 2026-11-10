#!/usr/bin/env python3
"""Bounded 150-second shared TCP transaction; one online, same-flow update."""
import copy
from datetime import timedelta
import importlib.util
import json
import math
import os
from pathlib import Path
import time

ROOT=Path(__file__).resolve().parents[1]
item=importlib.util.spec_from_file_location('compose_online_runtime',ROOT/'scripts/cnf-compose-runtime.py')
r=importlib.util.module_from_spec(item);item.loader.exec_module(r)
p,f,need=r.p,r.f,r.need


def read(path):return json.loads(path.read_text(encoding='utf-8'))


def atomic(path,value):
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value,allow_nan=False),encoding='utf-8')
    temporary.replace(path)


def roles(requests):return {v['service_id']:v for v in requests}


def validate_initial(requests,grant):
    p.validate_requests(requests,shared=True)
    by_role=roles(requests)
    need(grant=={'service_id':'download-test','from_max_mbps':8,'to_max_mbps':2},'Explicit bounded concession required')
    for service,floor in (('video-test',4),('download-test',1.5)):
        value=by_role[service]
        need(value['destination']==('edge' if service=='video-test' else 'core') and value['min_mbps']==floor
             and value['max_mbps']==8 and value['priority']=='normal','Unsupported initial shared demand')


def validate_update(requests,observation,plan,initial,grant,operation_id,*,at=None):
    at=at or p.now()
    validate_initial(initial,grant)
    p.validate(plan,requests,observation,shared=True,at=at)
    need(observation['online_operation_id']==operation_id,'Observation belongs to another operation')
    need(30<=observation['elapsed_seconds']<90 and at<p.instant(observation['event_deadline']),'Event outside bounded update window')
    by_role=roles(requests);original=roles(initial)
    for service in ('video-test','download-test'):
        v=by_role[service];old=original[service]
        need(v['user_slot']==old['user_slot'] and v['destination']==old['destination'],'Online rebind/route change is unsupported')
        floor,cap,priority=(6,8,'high') if service=='video-test' else (1.5,2,'low')
        need((v['min_mbps'],v['max_mbps'],v['priority'])==(floor,cap,priority),'Unsupported changed goals')


def observe(folder):
    need(not (folder/'result.json').exists(),'Transaction is complete')
    value=read(folder/'online-state.json')
    need(value['status']=='awaiting_update' and p.now()<p.instant(value['observation']['expires_at']),'No fresh active event observation')
    document=value['observation']
    issued=folder/'issued';issued.mkdir(exist_ok=True)
    path=issued/(p.digest(document)+'.json')
    if not path.exists():path.write_text(json.dumps(document),encoding='utf-8')
    return document


def submit(folder,operation_id,requests,observation,plan):
    receipt=read(folder/'receipt.json')['payload']
    need(receipt['mode'] in ('online','online_fault'),'Not an online transaction')
    issued=folder/'issued'/(p.digest(observation)+'.json')
    need(issued.is_file() and read(issued)==observation,'Observation was not issued by this operation')
    need(observation['bindings']==receipt['observation']['bindings'] and observation['fixture_ref']==receipt['observation']['fixture_ref'],'Session/fixture binding differs')
    validate_update(requests,observation,plan,receipt['requests'],receipt['grant'],operation_id)
    need(not (folder/'result.json').exists(),'Transaction completed')
    value={'requests':requests,'observation':observation,'plan':plan}
    # Atomic create claims the single allowed adjustment before acknowledgement.
    path=folder/'online-update.json'
    temporary=folder/('update-'+p.digest(value)+'.tmp')
    temporary.write_text(json.dumps(value,allow_nan=False),encoding='utf-8')
    try:
        os.link(temporary,path)
    except FileExistsError:
        need(read(path)==value,'Adjustment already claimed; never replace/replay')
    finally:temporary.unlink(missing_ok=True)
    return {'operation_id':operation_id,'update_ref':p.digest(value),'status':'accepted'}


def run(folder,requests,observation,plan,operation_id,grant,*,fault_partial=False):
    execution=folder/'execution';execution.mkdir(exist_ok=False)
    r.save(execution,'inputs.json',{'requests':requests,'observation':observation,'plan':plan,'operation_id':operation_id,'grant':grant,'fault_partial':fault_partial})
    summary={'outcome':'failed','restoration':'not_required','strict_final':False,'mutated':False,
             'plan_ref':plan['plan_ref'],'adjustments':0,'continuous':False}
    pod=observation['fixture']['proxy_pod'];current=None;updated=None;lease=time.monotonic()+210
    with f.legacy.Backend() as guard:
        try:
            validate_initial(requests,grant);p.validate(plan,requests,observation,shared=True)
            r.fast_check(observation,execution/'initial')
            need(f.routes(pod)==observation['routes'] and r.tc_shape(r.tc(pod))==observation['queue_shape'],'Initial runtime drift')
            summary['mutated']=True
            f.set_routes(pod,{v['user_slot']:v['destination'] for v in requests},execution/'routing',idle_timeout_seconds=300)
            current=copy.deepcopy(plan['queues'])
            r.write_tc(pod,r.tc_commands(current),execution/'apply')
            first=r.tc(pod);r.check_tc(first,current);r.save(execution/'apply','tc.json',first)
            origin=None
            def tick(elapsed):
                nonlocal origin,current,updated
                need(time.monotonic()<lease,'Online worker lease expired')
                if origin is None:origin=p.now()-timedelta(seconds=elapsed)
                stamp=p.now();deadline=origin+timedelta(seconds=90)
                if summary['adjustments']==0:
                    need(elapsed<90,'Update deadline expired; restore without retry')
                    live={**observation,'observed_at':stamp.isoformat(),'expires_at':min(stamp+timedelta(seconds=15),deadline).isoformat(),
                        'online_operation_id':operation_id,'elapsed_seconds':elapsed,'event_deadline':deadline.isoformat(),
                        'queue_shape':r.tc_shape(r.tc(pod))}
                    atomic(folder/'online-state.json',{'status':'awaiting_update' if elapsed>=30 else 'initial','observation':live})
                    if elapsed<30 or not (folder/'online-update.json').is_file():return
                    update=read(folder/'online-update.json')
                    validate_update(update['requests'],update['observation'],update['plan'],requests,grant,operation_id)
                    need(update['observation']['bindings']==observation['bindings'] and update['observation']['fixture_ref']==observation['fixture_ref'],'Session/fixture changed')
                    r.fast_check(observation,execution/'before-update',during_traffic=True)
                    actual=r.tc(pod);r.check_tc(actual,current)
                    need(r.tc_shape(actual)==update['observation']['queue_shape'],'Queue changed after observation')
                    r.save(execution/'update','tc-before.json',actual)
                    next_queues=update['plan']['queues'];commands=r.tc_commands(next_queues,update=True)
                    summary['adjustments']=1
                    r.save(execution/'update','intent.json',update)
                    for index,command in enumerate(commands):
                        r.write_tc(pod,[command],execution/'update'/str(index))
                        current['classes']['ue1' if index==0 else 'ue2']=copy.deepcopy(next_queues['classes']['ue1' if index==0 else 'ue2'])
                        r.save(execution/'update'/str(index),'tc-after.json',r.tc(pod))
                        if fault_partial and index==0:raise ValueError('Controlled failure after first online class change')
                    r.check_tc(r.tc(pod),next_queues)
                    changed=p.now();need(changed<deadline,'Update completed after event deadline')
                    updated={'completed_at':changed.isoformat(),'event_at':(origin+timedelta(seconds=30)).isoformat(),
                        'response_seconds':(changed-origin).total_seconds()-30,'requests':update['requests'],'plan_ref':update['plan']['plan_ref']}
                    r.save(execution/'update','completed.json',updated)
                    atomic(folder/'online-state.json',{'status':'updated','update':updated})
            raw,paths=r.measure(execution/'measurement',observation,requests,operation_id,duration=150,tick=tick)
            need(updated is not None,'No completed online update')
            final=r.tc(pod);r.check_tc(final,current);r.save(execution/'apply','tc-after-traffic.json',final)
            r.save(execution,'counter-growth.json',r.counter_growth(first,final,raw))
            changed=p.instant(updated['completed_at']).timestamp()
            # iperf start epoch has second resolution. Ceil +5 is conservative.
            post_start=max(math.ceil(changed-v['start']['timestamp']['timesecs'])+6 for v in raw.values())
            need(post_start+20<=150,'Insufficient post-update receiver window')
            values={}
            for stage,start,end,demands in (('initial',5,25,requests),('updated',post_start,post_start+20,updated['requests'])):
                windows={v['user_slot']:r.receive_window(raw[v['user_slot']],start,end,boundary_tolerance=.2) for v in demands}
                for v in demands:
                    rate=windows[v['user_slot']]['mbps']
                    need(v['min_mbps']<=rate<=v['max_mbps'],'Shared receiver target failed: '+stage+'/'+v['service_id'])
                need(sum(v['mbps'] for v in windows.values())<=10.2,'Aggregate exceeds shared capacity tolerance')
                values[stage]=windows
            r.save(execution,'verification.json',{'windows':values,'paths':paths,'update':updated})
            summary.update(outcome='passed',continuous=True,windows=values,update=updated)
        except Exception as error:summary['error']=type(error).__name__+': '+str(error)
        finally:
            atomic(folder/'online-state.json',{'status':'restoring'})
            try:
                if summary['mutated']:
                    actual=r.tc(pod);r.save(execution/'restore','tc-before.json',actual)
                    if any(v['kind']=='htb' for v in actual['qdisc']):
                        r.check_tc(actual,current,partial=True)
                        r.write_tc(pod,['qdisc del dev eth0 root handle 1:'],execution/'restore')
                    else:r.check_tc(actual)
                    f.set_routes(pod,observation['routes'],execution/'restore-routing')
                    clean=r.tc(pod);r.check_tc(clean);r.save(execution/'restore','tc-after.json',clean)
                    need(f.routes(pod)==observation['routes'],'Routes not restored')
                    summary['restoration']='restored'
                r.fast_check(observation,execution/'final')
                guard.topology=observation['protected_topology'];guard.pod=guard.topology['contention']['pod']
                need(guard.observe(execution/'final-protected')==observation['protected'],'Protected baseline changed')
                r.m1.baseline(execution,'strict-final');summary['strict_final']=True
            except Exception as error:summary.update(outcome='failed',restoration='failed',restore_error=type(error).__name__+': '+str(error))
            atomic(folder/'online-state.json',{'status':'finished'})
            r.save(execution,'summary.json',summary)
    return summary
