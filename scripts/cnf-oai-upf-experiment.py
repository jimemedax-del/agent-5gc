#!/usr/bin/env python3
"""VM1 operator helpers for the explicitly authorized, reversible R3 UPF experiment.

Raw state stays under ~/.work/native-qos-validation. This is an experimental
maintenance tool, not an Agent execution API or a claim of QoS acceptance.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path.home() / '.work/native-qos-validation'
MARKER = '899212ebdbc04320af2141c512a8aef8'
UPF = 'free5gc-helm-free5gc-upf-upf'
UES = {'ue1': ('ueransim-ue', 'imsi-208930000000001'),
       'ue2': ('cnf-a-ue2', 'imsi-208930000000002')}


def kube(*args, required=True):
    env = dict(os.environ, KUBECONFIG=str(Path.home() / '.kube/config'))
    p = subprocess.run(['kubectl', '--request-timeout=15s', '-n', 'free5gc', *args],
                       capture_output=True, text=True, env=env, timeout=75)
    if required and p.returncode:
        raise RuntimeError(p.stderr[-1500:])
    return p


def mongo(code):
    return json.loads(kube('exec', 'mongodb-0', '--', 'mongosh', '--quiet', 'free5gc',
                          '--eval', code).stdout)


def window():
    guard = Path.home() / '.work/cnf-native-qos/window.json'
    assert json.loads(guard.read_text())['marker'] == MARKER, 'Exclusive window is absent'


def cleanup_probe_policies():
    window()
    cols = ['policyData.ues.qosFlow', 'policyData.ues.flowRule']
    ids = [x[1] for x in UES.values()]
    backup = ROOT / 'rollback/qos-policy-before.json'
    assert backup.exists(), 'No policy rollback journal'
    result = []
    for ue, (_, supi) in UES.items():
        for col, suffix in zip(cols, ['qos', 'rule']):
            query = {'_id': 'r3-native-qos-' + ue + '-' + suffix, 'ueId': supi}
            result.append(mongo('JSON.stringify(db.getCollection(' + json.dumps(col) +
                                ').deleteOne(' + json.dumps(query) + '))'))
    remaining = mongo('JSON.stringify(Object.fromEntries(' + json.dumps(cols) +
                      '.map(n=>[n,db.getCollection(n).find({ueId:{$in:' + json.dumps(ids) +
                      '}}).toArray()])))')
    assert remaining == json.loads(backup.read_text()), 'Policy rollback differs'
    return result


def renew():
    window()
    result = {}
    for ue, (deployment, supi) in UES.items():
        result[ue] = kube('exec', 'deploy/' + deployment, '--', './nr-cli', supi,
                          '-e', 'ps-release 1', required=False).stdout
    return result


def switch(image, test_capacity=None, flow_fq_codel=False, config_map='r3-oai-upf-candidate', baseline_id=None):
    window()
    assert image.startswith('docker.io/local/oai-upf@sha256:'), 'Use the imported immutable candidate'
    old = json.loads((ROOT / ('rollback/Deployment--' + UPF + '.json')).read_text())
    spec = old['spec']
    spec['strategy'] = {'type': 'Recreate'}
    pod = spec['template']['spec']
    original = pod['containers'][0]
    container = {'name': 'upf', 'image': image, 'imagePullPolicy': 'Never',
                 'command': ['python3', '/r3/entrypoint.py'],
                 'env': [{'name': 'POD_IP', 'valueFrom': {'fieldRef': {'fieldPath': 'status.podIP'}}},
                         {'name': 'PATH', 'value': '/r3:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'}],
                 'securityContext': {'privileged': True, 'runAsUser': 0},
                 'resources': original['resources'],
                 'ports': original['ports'],
                 'readinessProbe': original['readinessProbe'],
                 'livenessProbe': original['livenessProbe'],
                 'volumeMounts': [{'name': 'r3-candidate', 'mountPath': '/r3', 'readOnly': True}]}
    if test_capacity is not None:
        assert 100 <= test_capacity <= 10000000, 'Invalid administrative test-link capacity'
        container['env'].append({'name': 'OAI_QOS_TEST_CAPACITY_KBPS', 'value': str(test_capacity)})
    if flow_fq_codel:
        container['env'].append({'name': 'OAI_QOS_FLOW_FQ_CODEL', 'value': '1'})
    pod['containers'] = [container]
    pod['volumes'] = [{'name': 'r3-candidate', 'configMap': {'name': config_map, 'defaultMode': 365}}]
    spec['template'].setdefault('metadata', {}).setdefault('annotations', {})['r3-qos-window'] = MARKER
    if baseline_id:
        spec['template']['metadata']['annotations']['r3-upf-baseline'] = baseline_id
    patch = [{'op': 'replace', 'path': '/spec', 'value': spec}]
    return kube('patch', 'deployment', UPF, '--type=json', '-p', json.dumps(patch)).stdout


def restore(keep_access_stopped=False):
    window()
    current = json.loads(kube('get', 'deployment', UPF, '-o', 'json').stdout)
    old = json.loads((ROOT / ('rollback/Deployment--' + UPF + '.json')).read_text())
    marker = current['spec']['template'].get('metadata', {}).get('annotations', {}).get('r3-qos-window')
    assert marker == MARKER or current['spec'] == old['spec'], 'Candidate ownership changed'
    out = []
    if (ROOT / 'rollback/qos-policy-before.json').exists():
        out.append(cleanup_probe_policies())
    for name in ['free5gc-helm-free5gc-smf-configmap', 'free5gc-helm-free5gc-upf-upf-configmap']:
        saved = json.loads((ROOT / ('rollback/' + name + '.json')).read_text())
        live = json.loads(kube('get', 'cm', name, '-o', 'json').stdout)
        if live['data'] != saved['data']:
            out.append(kube('patch', 'cm', name, '--type=json', '-p', json.dumps([
                {'op': 'replace', 'path': '/data', 'value': saved['data']}])).stdout)
    out.append(kube('patch', 'deployment', UPF, '--type=json', '-p', json.dumps([
        {'op': 'replace', 'path': '/spec', 'value': old['spec']}])).stdout)
    for deployment in ['free5gc-helm-free5gc-smf-smf', 'ueransim-gnb', 'ueransim-ue', 'cnf-a-ue2']:
        original = json.loads((ROOT / ('rollback/Deployment--' + deployment + '.json')).read_text())
        if keep_access_stopped and deployment != 'ueransim-gnb':
            original['spec']['replicas'] = 0
        out.append(kube('patch', 'deployment', deployment, '--type=json', '-p', json.dumps([
            {'op': 'replace', 'path': '/spec', 'value': original['spec']}])).stdout)
    return out


def main():
    global ROOT, MARKER
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['cleanup-probe-policies', 'renew', 'switch', 'restore'])
    p.add_argument('--image')
    p.add_argument('--test-capacity-kbps', type=int)
    p.add_argument('--flow-fq-codel', action='store_true', help='Opt in to the candidate-owned QER leaf queues')
    p.add_argument('--keep-access-stopped', action='store_true', help='Restore configuration with SMF/UE replicas zero for ordered reconnection')
    p.add_argument('--root', type=Path, default=ROOT, help='Private backups from this maintenance window')
    p.add_argument('--marker', default=MARKER, help='Exact active maintenance-window owner')
    args = p.parse_args()
    ROOT = args.root.expanduser().resolve()
    MARKER = args.marker
    assert len(MARKER) == 32 and all(c in '0123456789abcdef' for c in MARKER)
    if args.action == 'cleanup-probe-policies':
        result = cleanup_probe_policies()
    elif args.action == 'renew':
        result = renew()
    elif args.action == 'switch':
        result = switch(args.image, args.test_capacity_kbps, args.flow_fq_codel)
    else:
        result = restore(args.keep_access_stopped)
    print(json.dumps({'action': args.action, 'at': time.time(), 'result': result}))


if __name__ == '__main__':
    main()
