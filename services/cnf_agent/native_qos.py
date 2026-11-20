"""R3 native-QoS preparation and restoration evidence; no implicit UPF switch."""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
NODES = {'lhm-virtual-machine', 'worker-upf', 'ran-test'}
COLLECTOR = Path(__file__).with_name('native_qos_collect.py')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def snapshot_evidence(value):
    """Accept actual references or the operator's explicit confirmation, without inventing names."""
    if isinstance(value, dict) and set(value) == NODES and all(isinstance(v, str) and v.strip() for v in value.values()):
        return {'source': 'operator_snapshot_references', 'references': value, 'hypervisorVerified': False}
    expected = {'version', 'source', 'statement', 'reportedAt', 'coveredNodes', 'references'}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError('Provide snapshot references or an explicit three-VM operator confirmation')
    if value['version'] != 'r3-snapshot-confirmation-v1' or value['source'] != 'user_confirmation':
        raise ValueError('Unknown snapshot confirmation source')
    if not isinstance(value['statement'], str) or not value['statement'].strip():
        raise ValueError('Preserve the actual operator confirmation')
    at = dt.datetime.fromisoformat(value['reportedAt'])
    if at.utcoffset() is None or at > dt.datetime.now(dt.timezone.utc):
        raise ValueError('Snapshot confirmation requires a valid timezone-aware report time')
    if not isinstance(value['coveredNodes'], list) or len(value['coveredNodes']) != 3 or set(value['coveredNodes']) != NODES:
        raise ValueError('Snapshot confirmation must cover all three project VMs')
    refs = value['references']
    if not isinstance(refs, dict) or set(refs) != NODES or any(v is not None and (not isinstance(v, str) or not v.strip()) for v in refs.values()):
        raise ValueError('Unknown snapshot names must remain null')
    return {**value, 'hypervisorVerified': False}


def remote(host, source):
    if host not in ('free5gc-vm-1', 'free5gc-vm-2'):
        raise ValueError('Only the project cluster hosts are supported')
    flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    process = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                              '-o', 'ServerAliveInterval=8', '-o', 'ServerAliveCountMax=2',
                              host, 'python3', '-'], input=source, capture_output=True,
                             text=True, encoding='utf-8', timeout=90, **flags)
    if process.returncode:
        raise RuntimeError('QoS read/restore probe failed: ' + process.stderr[-600:])
    return json.loads(process.stdout)


def capture():
    source = COLLECTOR.read_text(encoding='utf-8')
    runtime_path=ROOT/'scripts/upf-runtime.py'
    spec=importlib.util.spec_from_file_location('qos_capture_runtime',runtime_path)
    runtime=importlib.util.module_from_spec(spec);spec.loader.exec_module(runtime)
    profile,data=runtime.material()
    prefix=('UPF_RUNTIME_SOURCE='+repr(runtime_path.read_text(encoding='utf-8'))+'\nUPF_PROFILE='+repr(profile)+
            '\nUPF_SUPPORT='+repr(data)+'\n')
    cluster = remote('free5gc-vm-1', prefix + source + "\nprint(json.dumps(collect('cluster')))\n")
    upf_host = remote('free5gc-vm-2', source + "\nprint(json.dumps(collect('host')))\n")
    report = {'version': 'r3-native-qos-inventory-v1', 'mode': 'observed', 'captureId': uuid4().hex,
              'cluster': cluster, 'upfHost': upf_host}
    report['ref'] = digest(report)
    return report


def validate_inventory(report):
    if report.get('version') != 'r3-native-qos-inventory-v1' or report.get('mode') != 'observed':
        raise ValueError('Expected a real R3 QoS inventory')
    if report.get('ref') != digest({k: v for k, v in report.items() if k != 'ref'}):
        raise ValueError('QoS inventory hash mismatch')
    cluster = report['cluster']['cluster']
    if {n['name'] for n in cluster['nodes']} != NODES or not cluster['clusterUid']:
        raise ValueError('Unexpected cluster identity')
    return cluster


def preflight(report, now=None):
    cluster = validate_inventory(report)
    now = now or dt.datetime.now(dt.timezone.utc)
    at = dt.datetime.fromisoformat(report['cluster']['observedAt'])
    checks = {'freshInventory': 0 <= (now - at).total_seconds() <= 120,
              'nodesReady': all(n['ready'] and not n['pressure'] for n in cluster['nodes']),
              'podsReady': bool(cluster['pods']) and all(p['ready'] and not p['terminating'] for p in cluster['pods']),
              'sessionQueriesAvailable': set(cluster['sessions']) == {'ue1', 'ue2'} and all(
                  s.get('queryStatus', 'complete') == 'complete' for s in cluster['sessions'].values()),
              'sessionsActive': set(cluster['sessions']) == {'ue1', 'ue2'} and all(
                  s['registered'] is True and s['active'] is True and isinstance(s['addresses'], list)
                  and len(s['addresses']) == 1 for s in cluster['sessions'].values()),
              'trafficIdle': all(s['idle'] is True for s in cluster['sessions'].values()),
              'noMaintenanceWindow': not cluster.get('maintenanceWindow', False),
              'acceptedUpf': bool(cluster['upf']) and cluster['upf']['pod']['node'] == 'worker-upf',
              'nativeBaseline': bool(cluster['upf']) and cluster['upf']['nativeSwitch'].get('ok') is True and (
                  cluster['upf']['nativeSwitch'].get('stdout') == 'QoS Enable: 0' or (
                      cluster['upf'].get('runtime',{}).get('kind')=='oai-native' and
                      cluster['upf']['runtime'].get('operational') is True))}
    host = report['upfHost']['host']
    adopted=bool(cluster['upf']) and cluster['upf'].get('runtime',{}).get('kind')=='oai-native' and checks['nativeBaseline']
    return {'version': 'r3-qos-preflight-v1', 'inventoryRef': report['ref'], 'checks': checks,
            'readyForSnapshotDrill': all(checks.values()), 'readyForUpfSwap': False,
            'adoptedDevelopmentBaseline':adopted,'readyForDevelopment':all(checks.values()),
            'candidatePrerequisites': {'btfAvailable': host['btfAvailable'],
                'bpfKernelOptions': host['bpfKernelOptions'], 'bpftoolAvailable': host['bpftoolVersion']['ok']},
            'pending': ['operator_vm_snapshots_and_restore_drill', 'aligned_gate1_gate2_criteria']+(
                [] if adopted else ['pinned_oai_build_and_interface_adaptation']),
            'gate1': 'not_tested', 'gate2': 'not_tested', 'nativeGuaranteeVerified': False}


def restore_comparison(before, after):
    old, new = validate_inventory(before), validate_inventory(after)
    def configs(value):
        return {(r['kind'], r['namespace'], r['name']): (r['uid'], r['bodyHash']) for r in value['configuration']}
    def images(value):
        return sorted((c.get('name', ''), c['imageID']) for c in value['upf']['pod']['containers'])
    checks = {'clusterIdentity': old['clusterUid'] == new['clusterUid'],
              'maintenanceWindowRestored': not new.get('maintenanceWindow', False),
              'nodeIdentities': {(n['name'], n['uid']) for n in old['nodes']} == {(n['name'], n['uid']) for n in new['nodes']},
              'configurationRestored': configs(old) == configs(new),
              'upfImagesRestored': bool(old['upf'] and new['upf']) and
                  images(old) == images(new),
              'nativeSwitchRestored': bool(old['upf'] and new['upf']) and
                  old['upf']['nativeSwitch'] == new['upf']['nativeSwitch'],
              'kernelRestored': before['upfHost']['host']['kernel'] == after['upfHost']['host']['kernel']}
    readiness = preflight(after)
    checks['livePreflight'] = readiness['readyForSnapshotDrill']
    return {'checks': checks, 'configurationRestored': all(checks.values()),
            'podLifecycleChanged': old['pods'] != new['pods'],
            'businessRegressionRequired': True, 'snapshotDrillPassed': False,
            'note': 'Configuration comparison alone does not prove a VM restore or end-to-end business recovery.'}


def marker_source(action, marker):
    # A caller can only create/read one harmless ConfigMap. Never remove it to fake a restore.
    if action not in ('create', 'read') or not isinstance(marker, str) or len(marker) != 32 or any(c not in '0123456789abcdef' for c in marker):
        raise ValueError('Invalid restoration marker')
    return """import fcntl,json,os,subprocess,sys
from pathlib import Path
os.environ.setdefault('KUBECONFIG',str(Path.home()/'.kube/config'))
marker=MARKER
name='r3-qos-restore-'+marker
args=['kubectl','--request-timeout=8s','-n','default']
if ACTION=='create':
 lock_path=Path.home()/'.work/cnf-planner-live.lock'
 lock_path.parent.mkdir(exist_ok=True)
 fd=os.open(lock_path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
 fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 guard=Path.home()/'.work/cnf-native-qos/window.json'
 guard.parent.mkdir(exist_ok=True)
 with guard.open('x') as stream: json.dump({'marker':marker,'purpose':'snapshot_restore_drill'},stream)
 # Retain the same open-file-description lock after this SSH request ends.
 # The process and guard disappear when the operator restores VM1's snapshot.
 holder='import json,time; from pathlib import Path; p=Path('+repr(str(guard))+'); marker='+repr(marker)+'; '+"\\nwhile p.exists() and json.loads(p.read_text()).get('marker')==marker: time.sleep(2)"
 child=subprocess.Popen([sys.executable,'-c',holder],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,pass_fds=(fd,),start_new_session=True)
 os.close(fd)
 p=subprocess.run(args+['create','configmap',name,'--from-literal=purpose=restore-drill','--from-literal=marker='+marker],capture_output=True,text=True,timeout=15)
 if p.returncode: raise RuntimeError(p.stderr[-400:])
p=subprocess.run(args+['get','configmap',name,'--ignore-not-found','-o','json'],capture_output=True,text=True,timeout=15)
if p.returncode: raise RuntimeError(p.stderr[-400:])
print(json.dumps({'marker':marker,'exists':bool(p.stdout.strip())}))
""".replace('MARKER', repr(marker)).replace('ACTION', repr(action))


def main(argv=None):
    parser = argparse.ArgumentParser(description='R3 原生 QoS 只读准备、快照恢复演练证据')
    commands = parser.add_subparsers(dest='action', required=True)
    collect = commands.add_parser('capture'); collect.add_argument('--out', type=Path, required=True)
    check = commands.add_parser('preflight'); check.add_argument('--inventory', type=Path, required=True)
    for action in ('begin-drill', 'verify-drill'):
        item = commands.add_parser(action); item.add_argument('--journal', type=Path, required=True)
        item.add_argument('--out', type=Path, required=True)
        if action == 'begin-drill':
            item.add_argument('--baseline', type=Path, required=True)
            item.add_argument('--snapshots', type=Path, required=True,
                              help='User-recorded JSON mapping the three node names to VM snapshot references')
    args = parser.parse_args(argv)
    if args.action == 'capture':
        value = capture(); save(args.out, value)
        print(json.dumps(preflight(value), ensure_ascii=False, indent=2)); return 0
    if args.action == 'preflight':
        result = preflight(read(args.inventory)); print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['readyForSnapshotDrill'] else 1
    if args.action == 'begin-drill':
        baseline, snapshots = read(args.baseline), snapshot_evidence(read(args.snapshots))
        current = capture()
        if not restore_comparison(baseline, current)['configurationRestored']:
            raise ValueError('Current healthy configuration differs from the recorded snapshot baseline')
        marker = uuid4().hex
        journal = {'version': 'r3-qos-restore-drill-v1', 'baseline': baseline, 'snapshots': snapshots,
                   'marker': marker, 'createdAt': dt.datetime.now(dt.timezone.utc).isoformat()}
        # Persist intent first. An uncertain SSH result must be inspected, never blindly replayed.
        save(args.journal, journal)
        result = remote('free5gc-vm-1', marker_source('create', marker)); save(args.out, result)
        print('恢复演练标记已建立。请由用户恢复三台 VM 的快照，再运行 verify-drill。'); return 0
    journal = read(args.journal)
    if journal.get('version') != 'r3-qos-restore-drill-v1':
        raise ValueError('Unknown restoration journal')
    marker = remote('free5gc-vm-1', marker_source('read', journal['marker']))
    after = capture(); comparison = restore_comparison(journal['baseline'], after)
    result = {'journalRef': digest(journal), 'after': after, 'marker': marker, **comparison,
              'markerRestored': not marker['exists'], 'operatorBusinessRegression': 'pending'}
    save(args.out, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'after'}, ensure_ascii=False, indent=2))
    return 0 if result['markerRestored'] and result['configurationRestored'] else 1
