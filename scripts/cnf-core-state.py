#!/usr/bin/env python3
"""Core-network and UE guards independent of historical CNF experiment resources."""
import importlib.util
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    specification = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


m1 = load('core_state_m1', 'scripts/cnf-m1.py')
live = load('core_state_sessions', 'scripts/cnf-planner-live.py')
upf_runtime = load('core_upf_runtime', 'scripts/upf-runtime.py')


def snapshot():
    pods = json.loads(m1.kube('-n', 'free5gc', 'get', 'pods', '-o', 'json').stdout)['items']
    state = {'free5gc': {}}
    for pod in pods:
        if pod['metadata'].get('deletionTimestamp'):
            raise RuntimeError('Core-network Pod is terminating')
        state['free5gc'][pod['metadata']['name']] = {
            'uid': pod['metadata']['uid'], 'node': pod['spec']['nodeName'],
            'ip': pod['status'].get('podIP'), 'phase': pod['status']['phase'],
            'containers': [{key: container.get(key) for key in
                            ('name', 'containerID', 'restartCount', 'ready', 'state', 'imageID')}
                           for container in pod['status'].get('containerStatuses', [])],
        }
    m1.assert_steady(state, state)
    return state


def bindings(state):
    result = {}
    for slot, deployment in [('ue1', 'ueransim-ue'), ('ue2', 'cnf-a-ue2')]:
        subscriber = json.loads((ROOT / ('infra/free5gc-test-subscriber-' + slot + '.json')).read_text())
        supi = subscriber['ueId']
        name, pod = m1.one_pod(state, 'free5gc', deployment)
        prefix = ['-n', 'free5gc', 'exec', name, '--']
        addresses = json.loads(m1.kube(*prefix, 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0').stdout)
        ips = [address['local'] for interface in addresses for address in interface.get('addr_info', [])
               if address.get('family') == 'inet']
        if len(ips) != 1:
            raise RuntimeError('Expected one UE tunnel address')
        status = m1.kube(*prefix, './nr-cli', supi, '-e', 'status').stdout
        if 'rm-state: RM-REGISTERED' not in status:
            raise RuntimeError('UE is not registered')
        sessions = m1.kube(*prefix, './nr-cli', supi, '-e', 'ps-list').stdout
        identity = {'pod': name, 'podUID': pod['uid'], 'ip': ips[0]}
        result[slot] = live.session_record(supi, identity, sessions)
        for process in ('iperf3', 'ping'):
            check = m1.kube(*prefix, 'pgrep', '-x', process, required=False)
            if check.returncode != 1:
                raise RuntimeError('UE has an active test process or process inspection failed')
    return result


def resources():
    objects = json.loads(m1.kube('-n', 'free5gc', 'get',
                                 'deployments,statefulsets,services,configmaps,networkpolicies',
                                 '-o', 'json').stdout)['items']
    return sorted([
        {'namespace': 'free5gc', 'kind': item['kind'], 'name': item['metadata']['name'],
         'uid': item['metadata']['uid'], 'bodyHash': live.digest(item.get('spec', item.get('data', {})))}
        for item in objects
    ], key=lambda item: (item['kind'], item['name']))


def strict_baseline(folder, prefix):
    report = folder / prefix
    result = m1.run([sys.executable, ROOT / 'scripts/free5gc-profile.py', 'verify', '--out', report],
                    timeout=180, required=False)
    m1.save(folder, prefix + '.stdout.txt', result.stdout)
    m1.save(folder, prefix + '.stderr.txt', result.stderr)
    if result.returncode:
        raise RuntimeError('Strict 5GC verify failed; see saved baseline output')
    state = snapshot()
    m1.save(folder, prefix + '-pods.json', state)
    return state


class Backend:
    def __enter__(self):
        import fcntl
        path = Path.home() / '.work/cnf-planner-live.lock'
        path.parent.mkdir(exist_ok=True)
        self.descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (Path.home() / '.work/cnf-native-qos/window.json').exists():
                raise RuntimeError('QoS snapshot/restore window is active; composition execution is suspended')
        except BaseException:
            os.close(self.descriptor)
            raise
        self.topology = {'coreOnly': True}
        return self

    def __exit__(self, *args):
        os.close(self.descriptor)

    def full(self, folder):
        folder.mkdir(parents=True, exist_ok=False)
        strict_baseline(folder, 'strict-before')
        return self.observe(folder / 'observed')

    def observe(self, folder):
        folder.mkdir(parents=True, exist_ok=False)
        state = snapshot()
        sessions = bindings(state)
        upf, _ = m1.one_pod(state, 'free5gc', 'free5gc-helm-free5gc-upf-upf')
        runtime = upf_runtime.observe(lambda *args: m1.kube(*args).stdout)
        qos = runtime['signature']
        memory = upf_runtime.memory_bytes(lambda *a:m1.kube(*a).stdout,upf,host_view=runtime['kind']=='oai-native')
        if memory >= 536870912:
            raise RuntimeError('UPF memory guard exceeded')
        nodes = json.loads(m1.kube('get', 'nodes', '-o', 'json').stdout)['items']
        if len(nodes) != 3 or not all(any(condition['type'] == 'Ready' and condition['status'] == 'True'
                                         for condition in node['status'].get('conditions', [])) for node in nodes):
            raise RuntimeError('Expected three Ready nodes')
        observation = {'pods': state, 'resources': resources(), 'bindings': sessions, 'nativeQos': qos,
                       'upfRuntime': runtime}
        m1.save(folder, 'observation.json', observation)
        return observation
