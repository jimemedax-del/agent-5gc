#!/usr/bin/env python3
"""Read-only, pinned UPF development-baseline checks shared by current tools.

The old profile remains historical. Accepting an installed OAI runtime does not
declare a radio SLA or authorize legacy proxy queue mutations.
"""
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1] if '__file__' in globals() else None
UPF = 'free5gc-helm-free5gc-upf-upf'
ORIGINAL = 'docker.io/local/free5gc-upf@sha256:944074caece3b340988b8f5112702948099ebe672a45d8881dc4c9d7fe7e2ed3'


def memory_bytes(run, pod, host_view=False):
    prefix=['-n','free5gc','exec',pod,'--']
    if not host_view:
        try:
            raw=run(*prefix,'cat','/sys/fs/cgroup/memory.current')
        except RuntimeError:pass
        else:
            value=int(raw.strip())
            if value<0:raise ValueError('Invalid UPF memory counter')
            return value
    # A privileged container can see the host hierarchy. Resolve ONLY the
    # invoking process's cgroup, never use host-wide memory as container usage.
    source=r'''set -eu
relative=$(sed -n 's/^0:://p' /proc/self/cgroup)
case "$relative" in /*) ;; *) exit 2;; esac
case "$relative" in */../*|*/./*|*/..|*/.) exit 2;; esac
counter="/sys/fs/cgroup${relative%/}/memory.current"
test -r "$counter"
cat "$counter"
'''
    value=int(run(*prefix,'sh','-ec',source).strip())
    if value<0:raise ValueError('Invalid UPF memory counter')
    return value


def material():
    profile = json.loads((ROOT/'infra/upf/native-qos-development.json').read_text(encoding='utf-8'))
    for relative, expected in profile['fileHashesLF'].items():
        raw = (ROOT/relative).read_bytes().replace(b'\r\n', b'\n')
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('UPF baseline input changed: '+relative)
    config = json.loads((ROOT/'infra/upf/oai-testbed-config.json').read_text(encoding='utf-8'))
    config['log_level']['general'] = profile['logLevel']
    data = {'entrypoint.py':(ROOT/'infra/upf/oai-testbed-entrypoint.py').read_text(encoding='utf-8').replace('\r\n','\n'),
            'arping':(ROOT/'infra/upf/oai-testbed-arping.py').read_text(encoding='utf-8').replace('\r\n','\n'),
            'config.json':json.dumps(config,indent=2)+'\n'}
    return profile, data


def validate(profile, data, deployment, pod, configmap, runtime, links, classes):
    def need(condition, reason):
        if not condition: raise ValueError('Native UPF baseline: '+reason)
    spec = deployment['spec']['template']['spec']
    containers = spec['containers']
    need(len(containers)==1, 'unexpected containers')
    container = containers[0]
    need(container['image']==profile['image'], 'image differs from pin')
    need(pod['spec']['nodeName']==profile['node'], 'wrong node')
    need(deployment['spec'].get('replicas')==1 and not pod['metadata'].get('deletionTimestamp'), 'replicas/lifecycle')
    statuses = pod['status'].get('containerStatuses',[])
    need(len(statuses)==1 and statuses[0].get('ready') is True, 'container is not Ready')
    need(statuses[0].get('imageID','').split('@')[-1]==profile['image'].split('@')[-1], 'actual image differs')
    need(deployment['spec']['template'].get('metadata',{}).get('annotations',{}).get('r3-upf-baseline')==profile['profileId'], 'unregistered development baseline')
    env = {v['name']:v.get('value') for v in container.get('env',[])}
    need(env.get('OAI_QOS_TEST_CAPACITY_KBPS')==str(profile['sharedCapacityKbps']) and env.get('OAI_QOS_FLOW_FQ_CODEL')=='1', 'scheduler settings')
    need(container.get('command')==['python3','/r3/entrypoint.py'], 'entrypoint')
    volumes = {v['name']:v for v in spec.get('volumes',[])}
    mounts = [v for v in container.get('volumeMounts',[]) if v.get('mountPath')=='/r3']
    need(len(mounts)==1 and volumes[mounts[0]['name']].get('configMap',{}).get('name')==profile['configMap'], 'configuration mount')
    need(configmap['data']==data, 'installed config/source differs')
    expected = json.loads(data['config.json'].replace('__POD_IP__',pod['status']['podIP']))
    need(runtime==expected and runtime['upf']['support_features']['enable_qos'] is True and
         runtime['upf']['support_features']['enable_bpf_datapath'] is True, 'running configuration')
    interfaces = {v['ifname']:v for v in links}
    need({'eth0','upfn6','upfdata'}<=set(interfaces), 'N3/N6 interfaces missing')
    for name in ['eth0','upfn6']:
        xdp = interfaces[name].get('xdp',{})
        need(bool(xdp) and (xdp.get('prog',{}).get('id',0)>0 or xdp.get('prog_id',0)>0), 'BPF attachment missing on '+name)
    need(re.search(r'^class htb 1:fffe root rate 10Mbit ceil 10Mbit\b',classes,re.M), 'native shared parent differs')
    return {'kind':'oai-native','baselineId':profile['profileId'],'image':profile['image'],
            'sharedCapacityKbps':profile['sharedCapacityKbps'],'flowFqCodel':True,'operational':True,
            'signature':'OAI native QoS enabled: '+profile['profileId'],
            'delaySlaVerified':False,'policyUpdate':'delete_then_create','legacyProxyQosAllowed':False}


def observe(run, profile=None, data=None):
    if profile is None: profile, data = material()
    ns = ['-n','free5gc']
    deployment = json.loads(run(*ns,'get','deployment',UPF,'-o','json'))
    selector = ','.join(k+'='+v for k,v in deployment['spec']['selector']['matchLabels'].items())
    pods = json.loads(run(*ns,'get','pods','-l',selector,'-o','json'))['items']
    if len(pods)!=1: raise ValueError('Expected one live UPF Pod')
    pod = pods[0]; prefix = [*ns,'exec',pod['metadata']['name'],'--']
    image = deployment['spec']['template']['spec']['containers'][0]['image']
    if image==ORIGINAL:
        registered=run(*ns,'get','cm',profile['configMap'],'--ignore-not-found','-o','json')
        if registered.strip():
            raise ValueError('Native development baseline is registered but the original UPF is running')
        switch = run(*prefix,'cat','/proc/gtp5g/qos').strip()
        if switch!='QoS Enable: 0': raise ValueError('Original UPF QoS baseline differs')
        return {'kind':'free5gc-gtp5g','operational':True,'signature':switch,'legacyProxyQosAllowed':True}
    if image!=profile['image']: raise ValueError('Unapproved UPF image')
    cm = json.loads(run(*ns,'get','cm',profile['configMap'],'-o','json'))
    runtime = json.loads(run(*prefix,'cat','/tmp/oai-config.json'))
    links = json.loads(run(*prefix,'ip','-j','-d','link','show'))
    classes = run(*prefix,'tc','-s','class','show','dev','eth0')
    smf = json.loads(run(*ns,'get','cm','free5gc-helm-free5gc-smf-configmap','-o','json'))
    if '                dnaiList:\n                  - mec\n' in smf['data']['smfcfg.yaml']:
        raise ValueError('SMF still uses the incompatible DNAI list')
    return validate(profile,data,deployment,pod,cm,runtime,links,classes)
