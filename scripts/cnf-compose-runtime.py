#!/usr/bin/env python3
"""Locked, evidence-producing composition transactions for the dedicated fixture."""
import copy
import importlib.util
import json
import math
import re
import subprocess
import time
from datetime import timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
_spec=importlib.util.spec_from_file_location('compose_fixture_runtime',ROOT/'scripts/cnf-compose-fixture.py')
f=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(f)
p,m1,need=f.policy,f.m1,f.need


def save(folder,name,value):
    folder.mkdir(parents=True,exist_ok=True)
    m1.save(folder,name,value)


def tc(pod):
    raw={'qdisc':f.queue(pod,'tc','-j','-s','qdisc','show','dev','eth0').stdout,
         'class':f.queue(pod,'tc','-s','-d','class','show','dev','eth0').stdout,
         'filter':f.queue(pod,'tc','-s','filter','show','dev','eth0').stdout}
    return {**f.legacy.live.auditor.parse_tc_native(json.loads(raw['qdisc']),raw['class'],raw['filter']),'raw':raw}


def tc_shape(value):
    return f.legacy.live.auditor.tc_shape(value)


def check_tc(value, expected=None, *, partial=False):
    if expected is None:
        need(len(value['qdisc'])==1 and value['qdisc'][0]['kind']=='noqueue' and not value['class'] and not value['filter'],'Expected clean dedicated queue')
        return
    roots=[q for q in value['qdisc'] if q.get('root')]
    need(len(roots)==1 and roots[0]['kind']=='htb' and roots[0]['handle']=='1:' and roots[0]['options']['default']=='0x99','Foreign root')
    configs={'1:1':(expected['capacity']*125000,expected['capacity']*125000,0),'1:99':(12500,expected['capacity']*125000,7)}
    for slot,q in expected['classes'].items():
        configs['1:10' if slot=='ue1' else '1:20']=(q['rate']*125000,q['ceil']*125000,q['prio'])
    need(len({c['handle'] for c in value['class']})==len(value['class']),'Duplicate classes')
    for c in value['class']:
        need(c['kind']=='htb' and c['handle'] in configs and tuple(c['options'][k] for k in ('rate','ceil','prio'))==configs[c['handle']], 'Foreign class/rate')
        need(c['parent']==('1:' if c['handle']=='1:1' else '1:1'),'Foreign class parent')
    if not partial:
        need({c['handle'] for c in value['class']}==set(configs),'Missing class')
    leaves=[q for q in value['qdisc'] if not q.get('root')]
    need(all(q['kind']=='fq_codel' and q['parent'] in ('1:10','1:20','1:99') and q['handle']==q['parent'].split(':')[1]+':'
             and q['options']['limit']==256 for q in leaves),'Foreign leaf')
    if not partial:
        need({q['parent'] for q in leaves}=={'1:10','1:20','1:99'},'Missing leaf')
    expected_filters={(('1:10' if slot=='ue1' else '1:20'),10,(('00060000','00ff0000',8),(f'{port["listenerPort"]<<16:08x}','ffff0000',20)))
                      for slot,port in p.spec()['ingress'].items()}
    actual=set()
    for rule in value['filter']:
        need(rule['kind']=='u32' and rule['parent']=='1:' and rule['protocol']=='ip','Foreign filter')
        actual.add((rule['options']['flowid'],rule['pref'],tuple(tuple(m) for m in rule['options']['matches'])))
    need(actual<=expected_filters and (partial or actual==expected_filters),'Foreign/missing flow matches')


def counter_growth(before,after,raw):
    counts=[]
    for slot,num in (('ue1','10'),('ue2','20')):
        a=next(c['bytes'] for c in before['class'] if c['handle']=='1:'+num)
        b=next(c['bytes'] for c in after['class'] if c['handle']=='1:'+num)
        payload=raw[slot]['end']['sum_received']['bytes']
        need(b-a>=payload*.98,'Dedicated class does not cover received payload: '+slot)
        counts.append({'user_slot':slot,'class_bytes':b-a,'receiver_bytes':payload})
    return counts


def tc_commands(queues, *, update=False):
    capacity=queues['capacity']
    commands=[] if update else [
        'qdisc add dev eth0 root handle 1: htb default 99',
        f'class add dev eth0 parent 1: classid 1:1 htb rate {capacity}mbit ceil {capacity}mbit burst 32768 cburst 32768',
        f'class add dev eth0 parent 1:1 classid 1:99 htb rate 0.1mbit ceil {capacity}mbit prio 7 burst 32768 cburst 32768 quantum 1514',
        'qdisc add dev eth0 parent 1:99 handle 99: fq_codel limit 256 noecn']
    for slot in ('ue1','ue2'):
        q=queues['classes'][slot];num='10' if slot=='ue1' else '20';op='change' if update else 'add'
        commands += [f'class {op} dev eth0 parent 1:1 classid 1:{num} htb rate {q["rate"]}mbit ceil {q["ceil"]}mbit prio {q["prio"]} burst 32768 cburst 32768 quantum 1514']
        if not update:
            port=p.spec()['ingress'][slot]['listenerPort']
            commands += [f'qdisc add dev eth0 parent 1:{num} handle {num}: fq_codel limit 256 noecn',
                         f'filter add dev eth0 parent 1: protocol ip prio 10 u32 match ip protocol 6 0xff match ip sport {port} 0xffff flowid 1:{num}']
    return commands


def write_tc(pod,commands,folder):
    runtime=f.core.upf_runtime.observe(lambda *a:m1.kube(*a).stdout)
    need(runtime['legacyProxyQosAllowed'],'Legacy proxy QoS is disabled on the native UPF baseline; use the native policy backend')
    save(folder,'tc-batch.txt','\n'.join(commands)+'\n')
    args=['kubectl','-n',f.NS,'exec','-i',pod,'-c','queue','--','tc','-batch','-']
    run=subprocess.run(args,input='\n'.join(commands)+'\n',capture_output=True,text=True,timeout=15)
    save(folder,'command.json',{'args':args,'returncode':run.returncode,'stdout':run.stdout,'stderr':run.stderr})
    need(run.returncode==0,'TC batch failed')


def inspect(folder):
    folder.mkdir(parents=True,exist_ok=False)
    with f.Backend() as guard:
        protected=guard.full(folder/'protected')
        fixture=f.verify()
        queues=tc(fixture['proxy_pod']);check_tc(queues)
        routes=f.routes(fixture['proxy_pod'])
        need(routes==p.spec()['baselineDestinations'],'Unrestored routes')
        at=p.now()
        return {'observed_at':at.isoformat(),'expires_at':(at+timedelta(seconds=180)).isoformat(),
                'bindings':protected['bindings'],'fixture_ref':fixture['fixture_ref'],'protected':protected,
                'protected_topology':guard.topology,'fixture':fixture,'routes':routes,'queue_shape':tc_shape(queues)}


def protected_guard(reference):
    data=json.loads(m1.kube('get','pods','-A','-o','json',timeout=5).stdout)['items']
    expected={**reference['protected']['pods'],**reference['fixture']['pods']}
    actual={ns:{} for ns in expected}
    for pod in data:
        ns=pod['metadata']['namespace']
        if ns not in actual:continue
        need(not pod['metadata'].get('deletionTimestamp'),'Protected Pod terminating')
        actual[ns][pod['metadata']['name']]={'uid':pod['metadata']['uid'],'phase':pod['status']['phase'],
            'containers':[{k:c.get(k) for k in ('name','containerID','restartCount','ready','state')}
                          for c in pod['status'].get('containerStatuses',[])]}
    m1.assert_steady(expected,actual)
    for slot,binding in reference['bindings'].items():
        sessions=m1.kube('-n','free5gc','exec',binding['pod'],'--','./nr-cli',binding['supi'],'-e','ps-list',timeout=5).stdout
        need(f.legacy.live.session_record(binding['supi'],{'pod':binding['pod'],'podUID':binding['podUID'],'ip':binding['ip']},sessions)==binding,'Session changed')
    upf,_=m1.one_pod(reference['protected']['pods'],'free5gc','free5gc-helm-free5gc-upf-upf')
    memory=m1.upf_memory_bytes(upf,host_view=reference['protected'].get('upfRuntime',{}).get('kind')=='oai-native')
    need(memory<p.spec()['maximumUpfMemoryBytes'],'UPF memory guard')
    return {'at':p.now().isoformat(),'pods':actual,'upf_memory':memory}


def fast_check(observation,folder, *, during_traffic=False):
    checks=protected_guard(observation)
    save(folder,'protected-check.json',checks)
    need(f.resources()==observation['fixture']['resources'],'Dedicated resource config changed')
    if not during_traffic:
        for binding in observation['bindings'].values():
            need(m1.kube('-n','free5gc','exec',binding['pod'],'--','pgrep','-x','iperf3',required=False).returncode==1,'Unmanaged client already active')


def receive_window(data,start,end,*,boundary_tolerance=.05):
    need(not data.get('error') and data['start']['test_start']['reverse']==1,'Not a valid downlink measurement')
    need(boundary_tolerance in (.05,.2),'Unsupported receiver boundary tolerance')
    intervals=[i['sum'] for i in data['intervals'] if start-boundary_tolerance <= i['sum']['start'] and i['sum']['end'] <= end+boundary_tolerance]
    seconds=sum(i['seconds'] for i in intervals)
    need(end-start-.2<=seconds<=end-start+.2,'Incomplete receiver window')
    need(all(not i.get('sender',False) and i['bytes']>0 for i in intervals),'Missing receiver data')
    need(all(abs(a['end']-b['start'])<.001 for a,b in zip(intervals,intervals[1:])),'Receiver bins are not continuous')
    return {'start':start,'end':end,'actual_start':intervals[0]['start'],'actual_end':intervals[-1]['end'],
            'seconds':seconds,'received_bytes':sum(i['bytes'] for i in intervals),
            'mbps':sum(i['bytes'] for i in intervals)*8/seconds/1e6}


def client_command(slot,binding,duration,operation_id):
    need(re.fullmatch('[a-f0-9]{32}',operation_id) is not None,'Invalid operation ID')
    # The only shell text embeds validated local IP/ports/UUID, never model text.
    port=p.spec()['ingress'][slot]['nodePort']
    marker='/tmp/cnf-compose-'+operation_id+'.pid'
    args=['iperf3','-c','192.168.244.128','-B',binding['ip'],'-p',str(port),'-P','1','-b','12M','-t',str(duration),
          '-l','16384','-i','1','-J','--get-server-output','--connect-timeout','5000','-R']
    import shlex
    script='p=$$; s=$(awk \'{print $22}\' /proc/$p/stat); echo "$p $s" > '+shlex.quote(marker)+'; exec '+shlex.join(args)
    return ['kubectl','-n','free5gc','exec',binding['pod'],'--','sh','-ec',script]


def stop_client(binding,operation_id,was_running):
    marker='/tmp/cnf-compose-'+operation_id+'.pid'
    need(re.fullmatch('[a-f0-9]{32}',operation_id) is not None,'Invalid operation ID')
    script='f='+marker+'; if [ -f "$f" ]; then read p s < "$f"; case "$p" in ""|*[!0-9]*) exit 2;; esac; '
    if was_running:
        script+='if [ -r /proc/$p/cmdline ]; then t=$(awk \'{print $22}\' /proc/$p/stat); [ "$s" = "$t" ] || exit 4; c=$(tr "\\000" " " < /proc/$p/cmdline); case "$c" in "iperf3 -c 192.168.244.128 "*) kill -TERM "$p";; *) exit 3;; esac; for i in 1 2 3 4 5 6 7 8 9 10; do [ ! -e /proc/$p ] && break; sleep 0.1; done; fi; '
    script+='rm -f "$f"; fi'
    r=m1.kube('-n','free5gc','exec',binding['pod'],'--','sh','-ec',script,required=False)
    return {'returncode':r.returncode,'stdout':r.stdout,'stderr':r.stderr}


def validate_path(folder,observation,requests,data,logs,backend_logs,started,ended):
    rows=[]
    for request in requests:
        slot=request['user_slot'];binding=observation['bindings'][slot];raw=data[slot]
        need(raw['start']['test_start']['reverse']==1 and raw['end']['sum_received']['seconds']>=raw['start']['test_start']['duration']*.95,'Incomplete flow')
        need(raw['start']['connected'] and all(c['local_host']==binding['ip'] and c['remote_host']=='192.168.244.128'
             and c['remote_port']==p.spec()['ingress'][slot]['nodePort'] for c in raw['start']['connected']),'Wrong UE/tunnel/entry')
        back=f.backend(slot,request['destination'])
        mapped={'name':request['destination'],'listener':'compose-'+slot,'cluster':back,'listenPort':p.spec()['ingress'][slot]['listenerPort']}
        selected=[]
        for line in logs.splitlines():
            try:item=json.loads(line)
            except ValueError:continue
            if item.get('experiment')==f.VERSION and item.get('user_slot')==slot:
                # Legacy route auditor calls this observed field business_class.
                # Preserve raw logs; only rename our explicit destination field.
                selected.append(json.dumps({**item,'business_class':item.get('destination')}))
        result=f.a.m4.validate_flow(raw,'\n'.join(selected),backend_logs[back],
            '\n'.join(v for k,v in backend_logs.items() if k!=back),mapped,{'configVersion':f.VERSION,'minimumPayloadBytes':16384},
            json.loads(m1.kube('-n',f.NS,'get','service',back,'-o','json').stdout)['spec']['clusterIP'],
            observation['fixture']['pods'][f.NS][observation['fixture']['proxy_pod']]['ip'],started,ended,'downlink',raw['start']['test_start']['duration'])
        rows.append({'user_slot':slot,'service_id':request['service_id'],'destination':request['destination'],**result})
    need(len({r['cookie'] for r in rows})==2,'Cookie reused')
    save(folder,'path-verification.json',rows)
    return rows


def measure(folder,observation,requests,operation_id, *, duration=30,tick=None):
    jobs={};logs={};data={};samples=[];cleanup={}
    started=m1.now();save(folder,'started.json',{'at':started,'duration':duration})
    upf,_=m1.one_pod(observation['protected']['pods'],'free5gc','free5gc-helm-free5gc-upf-upf')
    before=m1.upf_observation(folder,'upf-before',upf)
    origin=time.monotonic();deadline=origin+duration+15
    try:
        for request in requests:
            slot=request['user_slot'];sub=folder/slot;sub.mkdir()
            args=client_command(slot,observation['bindings'][slot],duration,operation_id)
            save(sub,'command.json',args)
            stdout=(sub/'iperf.json').open('w');stderr=(sub/'stderr.txt').open('w')
            jobs[slot]=(subprocess.Popen(args,stdout=stdout,stderr=stderr,text=True),stdout,stderr)
        while any(job[0].poll() is None for job in jobs.values()):
            need(time.monotonic()<deadline,'Traffic deadline')
            sample=protected_guard(observation);samples.append(sample)
            save(folder,'guard-samples.json',samples)
            if tick:tick(time.monotonic()-origin)
            time.sleep(.5)
        ended=m1.now()
        for slot,(job,stdout,stderr) in jobs.items():
            stdout.flush();stderr.flush()
            need(job.returncode==0,'Client failed: '+slot)
            data[slot]=json.loads((folder/slot/'iperf.json').read_text())
        need(f.a.overlap_lower_bound(list(data.values()))>=duration-3,'Insufficient concurrent traffic')
        after=m1.upf_observation(folder,'upf-after',upf)
        need(all(b>a for a,b in zip(m1.path_counters(before['interfaces']),m1.path_counters(after['interfaces']))),'No UPF bidirectional increase')
        for attempt in range(20):
            access=m1.kube('-n',f.NS,'logs',observation['fixture']['proxy_pod'],'-c','envoy','--since-time='+started).stdout
            save(folder,'envoy-access.txt',access)
            for back in observation['fixture']['backends']:
                logs[back]=m1.kube('-n',f.NS,'logs','deployment/'+back,'--since-time='+started).stdout
                save(folder,back+'.txt',logs[back])
            try:
                paths=validate_path(folder,observation,requests,data,access,logs,started,ended)
                break
            except m1.PendingProxyLogs:
                need(attempt<19,'Proxy logs did not drain');time.sleep(.5)
        save(folder,'ended.json',{'at':ended,'overlap_lower_bound':f.a.overlap_lower_bound(list(data.values()))})
        return data,paths
    finally:
        for slot,(job,stdout,stderr) in jobs.items():
            active=job.poll() is None
            cleanup[slot]=stop_client(observation['bindings'][slot],operation_id,active)
            if active:
                job.terminate()
                try:job.wait(timeout=5)
                except subprocess.TimeoutExpired:job.kill();job.wait(timeout=5)
            stdout.close();stderr.close()
        save(folder,'cleanup.json',cleanup)
        need(all(v['returncode']==0 for v in cleanup.values()),'Client cleanup failed')


def run(folder,requests,observation,plan,operation_id, *, unshaped=False):
    folder.mkdir(parents=True,exist_ok=False)
    save(folder,'inputs.json',{'requests':requests,'observation':observation,'plan':plan,'operation_id':operation_id,'unshaped_preflight':unshaped})
    summary={'outcome':'failed','restoration':'not_required','mutated':False,'strict_final':False,'plan_ref':plan['plan_ref'],'unshaped_preflight':unshaped}
    pod=observation['fixture']['proxy_pod'];expected=None
    with f.Backend() as guard:
        try:
            fast_check(observation,folder/'initial')
            need(f.routes(pod)==observation['routes'] and tc_shape(tc(pod))==observation['queue_shape'],'Dedicated runtime drift')
            p.validate(plan,requests,observation)
            need(not plan['shared'],'Use dedicated online transaction for shared plans')
            destinations={r['user_slot']:r['destination'] for r in requests}
            summary['mutated']=True
            save(folder,'write-intent.json',{'plan_ref':plan['plan_ref'],'at':p.now().isoformat(),'destinations':destinations,'queues':plan['queues']})
            f.set_routes(pod,destinations,folder/'routing')
            expected=None if unshaped else plan['queues']
            check_tc(tc(pod))
            if expected is not None:
                write_tc(pod,tc_commands(expected),folder/'apply')
            actual=tc(pod);save(folder/'apply','tc.json',actual);check_tc(actual,expected)
            raw,paths=measure(folder/'measurement',observation,requests,operation_id)
            after=tc(pod);save(folder/'apply','tc-after-traffic.json',after);check_tc(after,expected)
            if expected is not None:save(folder,'counter-growth.json',counter_growth(actual,after,raw))
            comparisons={}
            for r in requests:
                value=receive_window(raw[r['user_slot']],5,25);cap=r['max_mbps']
                native=observation.get('protected',{}).get('upfRuntime',{}).get('kind')=='oai-native'
                comparisons[r['user_slot']]={**value,'cap_mbps':None if unshaped else cap,
                    'criterion':'connectivity_on_native_shared_link' if native and unshaped else 'legacy_receiver_target',
                    'passed':value['received_bytes']>0 if native and unshaped else value['mbps']>=10 if unshaped else .8*cap<=value['mbps']<=1.15*cap}
            save(folder,'verification.json',{'targets':comparisons,'paths':paths})
            need(all(v['passed'] for v in comparisons.values()),'Receiver target failed')
            summary.update(outcome='passed',targets=comparisons)
        except Exception as error:
            summary['error']=type(error).__name__+': '+str(error)
        finally:
            try:
                if summary['mutated']:
                    # Clear only a complete or known additive prefix from this write intent.
                    actual=tc(pod);save(folder/'restore','tc-before.json',actual)
                    if any(q['kind']=='htb' for q in actual['qdisc']):
                        check_tc(actual,expected,partial=True)
                        write_tc(pod,['qdisc del dev eth0 root handle 1:'],folder/'restore')
                    else:check_tc(actual)
                    f.set_routes(pod,observation['routes'],folder/'restore-routing')
                    clean=tc(pod);check_tc(clean);save(folder/'restore','tc-after.json',clean)
                    need(f.routes(pod)==observation['routes'],'Route restoration failed')
                    summary['restoration']='restored'
                fast_check(observation,folder/'final')
                need(guard.observe(folder/'final-protected')==observation['protected'],'Protected configuration/queue changed')
                # Full fixed-profile verifier checks the live business tunnel again.
                f.core.strict_baseline(folder,'strict-final')
                summary['strict_final']=True
            except Exception as error:
                summary.update(outcome='failed',restoration='failed',restore_error=type(error).__name__+': '+str(error))
            save(folder,'summary.json',summary)
    return summary
