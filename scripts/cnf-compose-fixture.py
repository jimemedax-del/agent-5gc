#!/usr/bin/env python3
"""Dedicated filesystem-LDS Envoy fixture; no changes to existing NF templates."""
import copy
import importlib.util
import json
import http.client
import io
import subprocess
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    item = importlib.util.spec_from_file_location(name, ROOT/relative)
    module = importlib.util.module_from_spec(item)
    item.loader.exec_module(module)
    return module


policy = load('compose_policy', 'scripts/cnf-compose-policy.py')
legacy = load('compose_legacy', 'scripts/cnf-planner-policy.py')
core = load('compose_core', 'scripts/cnf-core-state.py')
Backend = core.Backend
a = legacy.live.c.a
m1 = a.m1
NS, PROXY = 'cnf-agent-compose', 'cnf-compose-envoy'
VERSION = policy.spec()['version']
need = policy.need


def backend(slot, destination):
    need(slot in ('ue1','ue2') and destination in ('core','edge'), 'Unknown backend mapping')
    return 'cnf-compose-' + destination + '-' + slot


def listener(slot, destination, *, idle_timeout_seconds=60):
    need(idle_timeout_seconds in (60,300),'Unsupported fixed control-channel timeout')
    base = yaml.safe_load(next(d for d in m1.config()[0] if d['kind']=='ConfigMap')['data']['envoy.yaml'])
    value = base['static_resources']['listeners'][0]
    value['name'] = 'compose-'+slot
    value['address']['socket_address']['port_value'] = policy.spec()['ingress'][slot]['listenerPort']
    tcp = value['filter_chains'][0]['filters'][0]['typed_config']
    tcp.update(cluster=backend(slot,destination),stat_prefix='compose_'+slot)
    tcp['idle_timeout']=str(idle_timeout_seconds)+'s'
    tcp['access_log'][0]['typed_config']['log_format']['json_format'].update(
        experiment=VERSION,listener='compose-'+slot,user_slot=slot,destination=destination,cluster='%UPSTREAM_CLUSTER%')
    return {'@type':'type.googleapis.com/envoy.config.listener.v3.Listener',**value}


def lds(destinations, version='baseline', *, idle_timeout_seconds=60):
    need(set(destinations)=={'ue1','ue2'}, 'Two routes required')
    return json.dumps({'version_info':version,'resources':[listener(slot,destinations[slot],idle_timeout_seconds=idle_timeout_seconds) for slot in ('ue1','ue2')]},sort_keys=True)


def render():
    originals = m1.config()[0]
    base_backend = next(d for d in originals if d['kind']=='Deployment' and d['metadata']['name']=='cnf-m1-backend')
    base_proxy = next(d for d in originals if d['kind']=='Deployment' and d['metadata']['name']=='cnf-m1-envoy')
    base_envoy = yaml.safe_load(next(d for d in originals if d['kind']=='ConfigMap')['data']['envoy.yaml'])
    image = m1.config()[1]['images']['backend']['image']
    labels = {'app.kubernetes.io/part-of':VERSION}
    def obj(kind,name,body):
        return {'apiVersion': 'apps/v1' if kind=='Deployment' else 'networking.k8s.io/v1' if kind=='NetworkPolicy' else 'v1',
                'kind':kind,'metadata':{'namespace':NS,'name':name,'labels':dict(labels)},'data' if kind=='ConfigMap' else 'spec':body}
    docs = [{'apiVersion':'v1','kind':'Namespace','metadata':{'name':NS,'labels':dict(labels)}}]
    clusters=[]
    for slot in ('ue1','ue2'):
        for destination in ('core','edge'):
            name = backend(slot,destination)
            body = copy.deepcopy(base_backend['spec'])
            body['selector']['matchLabels']={'app':name}
            body['template']['metadata']['labels']={'app':name,'role':'backend',**labels}
            body['template']['spec']['nodeSelector']={'5gc.free5gc.org/plane':'control'} if destination=='core' else {'5gc.free5gc.org/role':'ran-test'}
            docs += [obj('Deployment',name,body),obj('Service',name,{'selector':{'app':name},'ports':[{'name':'iperf','port':5201,'targetPort':'iperf','protocol':'TCP'}]})]
            cluster=copy.deepcopy(base_envoy['static_resources']['clusters'][0])
            cluster['name']=cluster['load_assignment']['cluster_name']=name
            cluster['load_assignment']['endpoints'][0]['lb_endpoints'][0]['endpoint']['address']['socket_address']['address']=name+'.'+NS+'.svc.cluster.local.'
            clusters.append(cluster)
    bootstrap=copy.deepcopy(base_envoy)
    bootstrap['node']={'id':PROXY,'cluster':'cnf-compose'}
    bootstrap['static_resources']={'clusters':clusters}
    bootstrap['dynamic_resources']={'lds_config':{'resource_api_version':'V3','path_config_source':{
        'path':'/runtime/lds.json','watched_directory':{'path':'/runtime'}}}}
    bootstrap['admin']['access_log_path']='/tmp/admin.log'
    body=copy.deepcopy(base_proxy['spec'])
    body['selector']['matchLabels']={'app':PROXY}
    body['template']['metadata']['labels']={'app':PROXY,**labels}
    pod=body['template']['spec']
    pod['volumes']=[{'name':'config','configMap':{'name':PROXY}},{'name':'runtime','emptyDir':{}},{'name':'scratch','emptyDir':{'medium':'Memory','sizeLimit':'16Mi'}}]
    envoy=pod['containers'][0]
    envoy['volumeMounts']=[{'name':'config','mountPath':'/etc/envoy','readOnly':True},{'name':'runtime','mountPath':'/runtime'},{'name':'scratch','mountPath':'/tmp'}]
    envoy['ports']=[{'name':slot,'containerPort':policy.spec()['ingress'][slot]['listenerPort'],'protocol':'TCP'} for slot in ('ue1','ue2')]
    # Always replace the directory entry atomically, including recovery from
    # historical root-owned LDS files. Routing requires no network capability.
    initialize_routes = '\n'.join([
        'initial_routes=$(mktemp /runtime/initial-lds.XXXXXX)',
        'trap \'rm -f "$initial_routes"\' EXIT',
        'cp /etc/envoy/initial-lds.json "$initial_routes"',
        'chmod 644 "$initial_routes"',
        'mv -f "$initial_routes" /runtime/lds.json',
    ])
    pod['initContainers']=[{'name':'initial-routes','image':image,'imagePullPolicy':'Never',
        'command':['sh','-ec',initialize_routes],
        'volumeMounts':[{'name':'config','mountPath':'/etc/envoy','readOnly':True},{'name':'runtime','mountPath':'/runtime'}],
        'securityContext':{'runAsUser':65532,'runAsNonRoot':True,'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}},
        'resources':{'requests':{'cpu':'10m','memory':'16Mi'},'limits':{'cpu':'100m','memory':'64Mi'}}}]
    body['strategy']={'type':'Recreate'}
    pod['containers'].append({'name':'route-manager','image':image,'imagePullPolicy':'Never','command':['sh','-ec','exec sleep infinity'],
        'volumeMounts':[{'name':'runtime','mountPath':'/runtime'}],
        'securityContext':{'runAsUser':65532,'runAsNonRoot':True,'readOnlyRootFilesystem':True,'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}},
        'resources':{'requests':{'cpu':'50m','memory':'32Mi'},'limits':{'cpu':'200m','memory':'64Mi'}}})
    docs += [obj('ConfigMap',PROXY,{'envoy.yaml':yaml.safe_dump(bootstrap,sort_keys=False),'initial-lds.json':lds(policy.spec()['baselineDestinations'])}),
             obj('Deployment',PROXY,body),obj('Service',PROXY,{'type':'NodePort','externalTrafficPolicy':'Local','selector':{'app':PROXY},
                 'ports':[{'name':slot,'port':v['listenerPort'],'targetPort':v['listenerPort'],'nodePort':v['nodePort'],'protocol':'TCP'} for slot,v in policy.spec()['ingress'].items()]})]
    docs += [obj('NetworkPolicy','compose-backends',{'podSelector':{'matchLabels':{'role':'backend'}},'policyTypes':['Ingress'],
        'ingress':[{'from':[{'podSelector':{'matchLabels':{'app':PROXY}}}],'ports':[{'protocol':'TCP','port':5201}]}]}),
        obj('NetworkPolicy','compose-proxy',{'podSelector':{'matchLabels':{'app':PROXY}},'policyTypes':['Ingress','Egress'],
        'ingress':[{'ports':[{'protocol':'TCP','port':v['listenerPort']} for v in policy.spec()['ingress'].values()]}],
        'egress':[{'to':[{'podSelector':{'matchLabels':{'role':'backend'}}}],'ports':[{'protocol':'TCP','port':5201}]},
          {'to':[{'namespaceSelector':{'matchLabels':{'kubernetes.io/metadata.name':'kube-system'}},'podSelector':{'matchLabels':{'k8s-app':'kube-dns'}}}],
           'ports':[{'protocol':proto,'port':53} for proto in ('TCP','UDP')]}]})]
    return docs


def resources():
    value=json.loads(m1.kube('-n',NS,'get','deployments,services,configmaps,networkpolicies','-o','json').stdout)['items']
    return sorted([{'kind':o['kind'],'name':o['metadata']['name'],'uid':o['metadata']['uid'],
                    'hash':policy.digest(o.get('spec',o.get('data',{})))} for o in value if o['metadata']['name']!='kube-root-ca.crt'],key=lambda x:(x['kind'],x['name']))


def pods():
    values=json.loads(m1.kube('-n',NS,'get','pods','-o','json').stdout)['items']
    state={NS:{}}
    for p in values:
        need(not p['metadata'].get('deletionTimestamp'),'Compose Pod terminating')
        state[NS][p['metadata']['name']]={'uid':p['metadata']['uid'],'ip':p['status'].get('podIP'),'node':p['spec']['nodeName'],
            'phase':p['status']['phase'],'containers':[{k:c.get(k) for k in ('name','containerID','restartCount','ready','state','imageID')}
                                                   for c in p['status'].get('containerStatuses',[])]}
    m1.assert_steady(state,state)
    return state


def verify():
    expected=render()
    actual=json.loads(m1.kube('-n',NS,'get','deployments,services,configmaps,networkpolicies','-o','json').stdout)['items']
    actual=[o for o in actual if o['metadata']['name']!='kube-root-ca.crt']
    need({(o['kind'],o['metadata']['name']) for o in actual}=={(o['kind'],o['metadata']['name']) for o in expected[1:]},'Compose resource set differs')
    for desired in expected[1:]:
        value=next(o for o in actual if (o['kind'],o['metadata']['name'])==(desired['kind'],desired['metadata']['name']))
        field='data' if desired['kind']=='ConfigMap' else 'spec'
        a.m3.require_subset(desired[field],value[field])
    state=pods()
    need(len(state[NS])==5,'Expected five dedicated Pods')
    for slot in ('ue1','ue2'):
        for target in ('core','edge'):
            _,p=m1.one_pod(state,NS,backend(slot,target))
            need(p['node']==('lhm-virtual-machine' if target=='core' else 'ran-test'),'Wrong backend placement')
            need(p['containers'][0]['imageID'].endswith(m1.config()[1]['images']['backend']['image'].split('@')[1]),'Wrong backend digest')
    name,proxy=m1.one_pod(state,NS,PROXY)
    need(proxy['node']=='lhm-virtual-machine' and len(proxy['containers'])==2,'Wrong proxy placement/container set')
    controller=next(o for o in actual if o['kind']=='Deployment' and o['metadata']['name']==PROXY)
    containers=controller['spec']['template']['spec']['containers']
    need({c['name'] for c in containers}=={'envoy','route-manager'},'Retired queue container remains')
    manager=next(c for c in containers if c['name']=='route-manager')
    security=manager['securityContext']
    need(security['runAsUser']==65532 and security['runAsNonRoot'] is True and
         not security.get('privileged',False) and not security['capabilities'].get('add') and
         security['capabilities']['drop']==['ALL'],'Route manager has unexpected privileges')
    for container in proxy['containers']:
        image=m1.config()[1]['images']['envoy' if container['name']=='envoy' else 'backend']['image']
        need(container['imageID'].endswith(image.split('@')[1]),'Wrong proxy/queue image digest')
    endpoints={}
    for slot in ('ue1','ue2'):
        for target in ('core','edge'):
            back=backend(slot,target)
            ep=json.loads(m1.kube('-n',NS,'get','endpoints',back,'-o','json').stdout)
            _,p=m1.one_pod(state,NS,back)
            need([x['ip'] for s in ep['subsets'] for x in s['addresses']]==[p['ip']],'Wrong backend endpoint')
            endpoints[back]=p['ip']
    return {'pods':state,'resources':resources(),'proxy_pod':name,'backends':endpoints,'fixture_ref':policy.digest({'pods':state,'resources':resources()})}


def deploy(folder):
    folder.mkdir(parents=True,exist_ok=False)
    with Backend() as guard:
        before=guard.full(folder/'protected-before')
        need(not m1.kube('get','namespace',NS,'--ignore-not-found','-o','name').stdout.strip(),'Namespace exists; inspect instead of overwrite')
        used=json.loads(m1.kube('get','services','-A','-o','json').stdout)['items']
        need(not {v['nodePort'] for v in policy.spec()['ingress'].values()}.intersection(p.get('nodePort') for s in used for p in s['spec'].get('ports',[])),'NodePort collision')
        docs=render()
        m1.save(folder,'manifest.yaml',yaml.safe_dump_all(docs,sort_keys=False))
        # Create the dedicated namespace before validating namespaced resources.
        m1.save(folder,'namespace.yaml',yaml.safe_dump(docs[0],sort_keys=False))
        m1.save(folder,'namespace-apply.txt',m1.kube('apply','-f',folder/'namespace.yaml').stdout)
        m1.save(folder,'dry-run.txt',m1.kube('apply','--dry-run=server','-f',folder/'manifest.yaml').stdout)
        m1.save(folder,'apply.txt',m1.kube('apply','-f',folder/'manifest.yaml').stdout)
        for d in docs:
            if d['kind']=='Deployment':
                m1.save(folder,d['metadata']['name']+'-rollout.txt',m1.kube('-n',NS,'rollout','status','deployment/'+d['metadata']['name'],'--timeout=100s',timeout=110).stdout)
        fixture=verify()
        after=guard.full(folder/'protected-after')
        need(before==after,'Protected baseline changed during fixture deployment')
        m1.save(folder,'fixture.json',fixture)
        return fixture


def route_exec(pod,*args,required=True):
    return m1.kube('-n',NS,'exec',pod,'-c','route-manager','--',*args,required=required)


def admin(pod,path):
    need(path in ('/ready','/config_dump','/stats?format=json'),'Unsupported admin read')
    script='exec 3<>/dev/tcp/127.0.0.1/9901; printf "GET '+path+' HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n" >&3; cat <&3'
    run=subprocess.run(['kubectl','-n',NS,'exec',pod,'-c','route-manager','--','bash','-ec',script],capture_output=True,timeout=15)
    need(run.returncode==0,'Envoy admin transport failed')
    class Reply:
        def makefile(self,*args,**kwargs):return io.BytesIO(run.stdout)
    response=http.client.HTTPResponse(Reply());response.begin()
    need(response.status==200,'Envoy admin failed: '+str(response.status))
    body=response.read().decode('utf-8')
    return body if path=='/ready' else json.loads(body)


def routing_state(pod):
    dump=admin(pod,'/config_dump')
    entries=[c for c in dump['configs'] if c['@type'].endswith('ListenersConfigDump')]
    need(len(entries)==1,'Missing listener dump')
    values=entries[0].get('dynamic_listeners',[])
    need(len(values)==2 and all('active_state' in v and 'error_state' not in v for v in values),'Rejected/pending listener update')
    result={};timeouts={}
    for value in values:
        listener=value['active_state']['listener']
        slot=listener['name'].removeprefix('compose-')
        need(slot in ('ue1','ue2'),'Unknown listener')
        tcp=listener['filter_chains'][0]['filters'][0]['typed_config']
        targets=[d for d in ('core','edge') if backend(slot,d)==tcp['cluster']]
        need(len(targets)==1 and listener['address']['socket_address']['port_value']==policy.spec()['ingress'][slot]['listenerPort'],'Wrong active routing')
        result[slot]=targets[0]
        timeouts[slot]=tcp['idle_timeout']
    return {'routes':result,'idle_timeout':timeouts}


def routes(pod):
    state=routing_state(pod)
    need(all(v=='60s' for v in state['idle_timeout'].values()),'Unexpected baseline listener timeout')
    return state['routes']


def set_routes(pod,destinations,folder,*,idle_timeout_seconds=60):
    folder.mkdir(parents=True,exist_ok=False)
    value=lds(destinations,policy.digest({'destinations':destinations,'idle_timeout_seconds':idle_timeout_seconds}),idle_timeout_seconds=idle_timeout_seconds)
    m1.save(folder,'lds.json',value)
    command=['kubectl','-n',NS,'exec','-i',pod,'-c','route-manager','--','sh','-ec','cat > /runtime/lds.new; chmod 644 /runtime/lds.new; mv /runtime/lds.new /runtime/lds.json']
    result=subprocess.run(command,input=value,text=True,capture_output=True,timeout=15)
    m1.save(folder,'command.json',{'args':command,'returncode':result.returncode,'stdout':result.stdout,'stderr':result.stderr})
    need(result.returncode==0,'LDS write failed')
    for _ in range(25):
        actual=routing_state(pod)
        if actual['routes']==destinations and all(v==str(idle_timeout_seconds)+'s' for v in actual['idle_timeout'].values()):
            m1.save(folder,'active-routes.json',actual['routes'])
            m1.save(folder,'active-listeners.json',actual)
            return
        time.sleep(.2)
    raise ValueError('Envoy routes did not converge')
