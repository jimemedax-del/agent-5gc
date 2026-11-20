"""Fixed, credential-free R3 QoS inventory, sent over the existing SSH channel.

No UPF, policy, interface, queue or workload is changed by this collector.
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def command(args, timeout=15):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return {'ok': p.returncode == 0, 'code': p.returncode,
                'stdout': p.stdout.strip(), 'stderr': p.stderr.strip()[-600:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'ok': False, 'error': type(exc).__name__}


def kube(*args):
    value = command(['kubectl', '--request-timeout=8s', *args])
    if not value['ok']:
        raise RuntimeError(value.get('stderr', value.get('error')))
    return json.loads(value['stdout'])


def host():
    kernel = os.uname().release
    config = Path('/boot/config-' + kernel)
    wanted = {'CONFIG_BPF', 'CONFIG_BPF_SYSCALL', 'CONFIG_BPF_JIT',
              'CONFIG_DEBUG_INFO_BTF', 'CONFIG_NET_CLS_BPF', 'CONFIG_NET_ACT_BPF',
              'CONFIG_XDP_SOCKETS', 'CONFIG_CGROUP_BPF'}
    options = {}
    if config.is_file():
        for line in config.read_text().splitlines():
            key, _, value = line.partition('=')
            if key in wanted:
                options[key] = value
    modules = Path('/proc/modules').read_text().splitlines()
    links = command(['ip', '-j', '-d', 'link', 'show'])
    return {'hostname': os.uname().nodename, 'kernel': kernel, 'architecture': os.uname().machine,
            'bpfKernelOptions': options, 'kernelConfigReadable': config.is_file(),
            'btfAvailable': Path('/sys/kernel/btf/vmlinux').is_file(),
            'gtp5gLoaded': any(line.startswith('gtp5g ') for line in modules),
            'bpftoolVersion': command(['bpftool', 'version']),
            'bpffsMounted': any(line.split()[2] == 'bpf' for line in Path('/proc/mounts').read_text().splitlines()),
            'interfaces': [{k: item.get(k) for k in ('ifname', 'mtu', 'operstate', 'linkinfo')}
                           for item in json.loads(links['stdout'])] if links['ok'] else None}


def cluster():
    os.environ.setdefault('KUBECONFIG', str(Path.home() / '.kube/config'))
    resources = kube('get', 'nodes,namespaces,pods,services,deployments,statefulsets,configmaps,'
                     'networkpolicies,persistentvolumeclaims,persistentvolumes', '-A', '-o', 'json')['items']
    nodes, pods, state = [], [], []
    cluster_uid = None
    for item in resources:
        meta, kind = item['metadata'], item['kind']
        if kind == 'Namespace' and meta['name'] == 'kube-system':
            cluster_uid = meta['uid']
        if kind == 'Node':
            conditions = item['status'].get('conditions', [])
            nodes.append({'name': meta['name'], 'uid': meta['uid'],
                          'ready': any(c['type'] == 'Ready' and c['status'] == 'True' for c in conditions),
                          'pressure': [c['type'] for c in conditions if c['type'].endswith('Pressure') and c['status'] == 'True'],
                          'allocatable': item['status']['allocatable'], 'kernel': item['status']['nodeInfo']['kernelVersion']})
        elif kind == 'Pod':
            statuses = item['status'].get('containerStatuses', [])
            pods.append({'namespace': meta['namespace'], 'name': meta['name'], 'uid': meta['uid'],
                         'node': item['spec'].get('nodeName'), 'phase': item['status']['phase'],
                         'ready': bool(statuses) and all(c['ready'] for c in statuses),
                         'terminating': bool(meta.get('deletionTimestamp')),
                         'containers': [{k: c.get(k) for k in ('name', 'restartCount', 'imageID')} for c in statuses]})
        else:
            # Hash configuration; do not export arbitrary env values, certificates or user data.
            spec = item.get('spec', item.get('data', {}))
            state.append({'kind': kind, 'namespace': meta.get('namespace', ''), 'name': meta['name'],
                          'uid': meta['uid'], 'bodyHash': digest(spec)})
    sessions = {}
    for slot, label, supi in [('ue1', 'ueransim-ue-', 'imsi-208930000000001'),
                              ('ue2', 'cnf-a-ue2-', 'imsi-208930000000002')]:
        candidates = [p for p in pods if p['namespace'] == 'free5gc' and p['name'].startswith(label)]
        if len(candidates) != 1:
            raise RuntimeError('Expected one active Pod for ' + slot)
        p = candidates[0]
        base = ['kubectl', '--request-timeout=8s', '-n', 'free5gc', 'exec', p['name'], '--']
        registration = command(base + ['./nr-cli', supi, '-e', 'status'])
        session = command(base + ['./nr-cli', supi, '-e', 'ps-list'])
        addresses = command(base + ['ip', '-j', '-4', 'addr', 'show', 'uesimtun0'])
        ips = [a['local'] for link in json.loads(addresses['stdout']) for a in link.get('addr_info', [])] if addresses['ok'] else []
        running = {process: command(base + ['pgrep', '-x', process]) for process in ('iperf3', 'ping')}
        queries = {'registration': registration, 'sessions': session, 'addresses': addresses, **running}
        process_queries_ok = all(v.get('code') in (0, 1) for v in running.values())
        readable = all(v['ok'] for v in (registration, session, addresses)) and process_queries_ok
        errors = {key: v.get('stderr', v.get('error', 'query unavailable')) for key, v in queries.items()
                  if not v['ok'] and not (key in running and v.get('code') == 1)}
        sessions[slot] = {'podUid': p['uid'], 'queryStatus': 'complete' if readable else 'unavailable',
                          'registered': 'rm-state: RM-REGISTERED' in registration['stdout'] if registration['ok'] else None,
                          'active': 'state: PS-ACTIVE' in session['stdout'] if session['ok'] else None,
                          'addresses': ips if addresses['ok'] else None,
                          'idle': all(v.get('code') == 1 for v in running.values()) if process_queries_ok else None,
                          'errors': errors}
    upfs = [p for p in pods if p['namespace'] == 'free5gc' and p['name'].startswith('free5gc-helm-free5gc-upf-upf-')]
    upf = None
    if len(upfs) == 1:
        p = upfs[0]
        base = ['kubectl', '--request-timeout=8s', '-n', 'free5gc', 'exec', p['name'], '--']
        upf = {'pod': p, 'nativeSwitch': command(base + ['cat', '/proc/gtp5g/qos']),
               'interfaces': command(base + ['ip', '-j', '-4', 'addr', 'show'])}
        if 'UPF_RUNTIME_SOURCE' in globals():
            scope={};exec(UPF_RUNTIME_SOURCE,scope)
            def run_upf(*args):
                result=command(['kubectl','--request-timeout=8s',*args])
                if not result['ok']:raise RuntimeError(result.get('stderr',result.get('error')))
                return result['stdout']
            try:
                runtime=scope['observe'](run_upf,UPF_PROFILE,UPF_SUPPORT)
                upf['runtime']=runtime
                upf['nativeSwitch']={'ok':True,'code':0,'stdout':runtime['signature'],'stderr':''}
            except (ValueError,RuntimeError,KeyError) as error:
                upf['runtime']={'operational':False,'error':str(error)}
                upf['nativeSwitch']={'ok':False,'stdout':'','stderr':str(error)}
    return {'clusterUid': cluster_uid, 'maintenanceWindow': (Path.home() / '.work/cnf-native-qos/window.json').exists(),
            'nodes': sorted(nodes, key=lambda n: n['name']),
            'pods': sorted(pods, key=lambda p: (p['namespace'], p['name'])),
            'configuration': sorted(state, key=lambda s: (s['kind'], s['namespace'], s['name'])),
            'sessions': sessions, 'upf': upf}


def collect(mode):
    result = {'observedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'host': host()}
    if mode == 'cluster':
        result['cluster'] = cluster()
    return result
