#!/usr/bin/env python3
"""VM1 controlled UE uploads, actual core/edge receipts and N6 forwarding proof.

Owns the shared experiment lock. Uses only its own temporary business bindings;
withdraws their routes and revokes their credentials even when a check fails.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4
import zipfile

CLIENT = r'''
use strict;
my ($server,$port,$local,$out)=@ARGV;
$SIG{ALRM}=sub { die "transfer deadline exceeded\n" }; alarm(15);
my $credential=<STDIN>; chomp($credential); binmode(STDIN);
my $payload; { local $/; $payload=<STDIN>; }
socket(my $sock,2,1,6) or die "socket";
bind($sock,pack('S n a4 x8',2,0,pack('C4',split(/\./,$local)))) or die "bind";
connect($sock,pack('S n a4 x8',2,$port,pack('C4',split(/\./,$server)))) or die "connect";
my ($family,$localport)=unpack('S n',getsockname($sock));
my $request="POST /data HTTP/1.1\r\nHost: test-ingress\r\nContent-Type: application/octet-stream\r\nContent-Length: ".length($payload)."\r\nX-R3-Business-Credential: $credential\r\nConnection: close\r\n\r\n".$payload;
my $sent=0;
while($sent<length($request)) { my $n=syswrite($sock,$request,length($request)-$sent,$sent); die "write" unless $n; $sent+=$n; }
my $header='';
while($header!~/\r\n\r\n$/) { my $b; my $n=sysread($sock,$b,1); die "header" unless $n; $header.=$b; die "header bound" if length($header)>16384; }
my ($status)=$header=~/^HTTP\/1\.[01] (\d+) /;
my ($length)=$header=~/\r\nContent-Length:\s*(\d+)\r\n/i;
my ($event)=$header=~/\r\nX-R3-Forwarding-Event:\s*([a-f0-9]+)\r\n/i;
die "response framing" unless defined($status) && defined($length) && defined($event) && $length<=16777216;
open(my $file,'>',$out) or die "output"; binmode($file);
my $received=0;
while($received<$length) { my $b; my $want=$length-$received; $want=65536 if $want>65536; my $n=sysread($sock,$b,$want); die "incomplete" unless $n; print $file $b or die "output write"; $received+=$n; }
close($file) or die "close"; close($sock); alarm(0);
print "{\"status\":$status,\"event_id\":\"$event\",\"received_bytes\":$received,\"local_ip\":\"$local\",\"local_port\":$localport}";
'''


def _release_module(release, group, name):
    """Load matching function code from current or already-deployed layouts."""
    import importlib
    root = Path(release)
    candidates = [
        (root / 'services/cnf_functions' / group / (name + '.py'), 'services.cnf_functions.' + group),
        (root / 'services/cnf_agent/runtime' / (name + '.py'), 'services.cnf_agent.runtime'),
        (root / 'services/cnf_agent' / (name + '.py'), 'services.cnf_agent'),
    ]
    package = next((package for path, package in candidates if path.is_file()), None)
    if package is None:
        raise RuntimeError('Function module missing from selected release: ' + name)
    return importlib.import_module(package + '.' + name)


def kube(*args, data=None, timeout=30):
    result = subprocess.run(['kubectl', '--request-timeout=8s', '-n', 'free5gc', *args],
        input=data, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Controlled UE command failed: ' + result.stderr.decode(errors='replace')[-1000:])
    return result.stdout.decode()


def query(url, value=None):
    request = urllib.request.Request(url, data=json.dumps(value).encode() if value is not None else None,
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def identities():
    return {p['metadata']['name']: [p['metadata']['uid'],
        [[c['containerID'], c['restartCount']] for c in p['status'].get('containerStatuses', [])]]
        for p in json.loads(kube('get', 'pods', '-o', 'json'))['items']}


def save(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)


def correlate_capture(decoded, transfers):
    """Match an actual response across NAT by its event ID and complete body."""
    for item in transfers:
        if item['expected_target_ref'] is None:
            continue
        token = ('X-R3-Forwarding-Event: ' + item['client']['event_id']).lower().encode()
        matched = {}
        for flow in decoded['connections']:
            for stream, gap in flow['streams'].values():
                if not gap and not flow['truncated_prefix'] and token in stream.lower() and any(
                    framing in ('content_length', 'chunked') and hashlib.sha256(body).hexdigest() == item['received_sha256']
                    for body, framing in http_bodies_for_analysis(stream)):
                    matched[flow['flow_id']] = list(flow['tuple'])
        item['captured_flow_ids'] = sorted(matched)
        item['capture_to_ingress_mapping'] = {'method': 'unique_response_event_id_and_complete_payload_sha256',
            'captured_transport_tuples': matched, 'ingress_peer': item['event']['ingress_peer'],
            'ingress_local': item['event']['ingress_local'], 'pdu_session_continuity_asserted': False}
        item['passed'] = item['passed'] and len(matched) == 1


def http_bodies_for_analysis(stream):
    from services.cnf_functions.common.traffic_capture import http_bodies
    return http_bodies(stream)


def reanalyze(source, output):
    """Read the completed run; neither route changes nor probe traffic is issued."""
    import sqlite3
    from services.cnf_functions.common.traffic_capture import decode_capture
    basis = json.loads((source / 'basis.json').read_text())
    point = json.loads((source / 'capture-point.json').read_text())
    transfers = [json.loads(p.read_text()) for p in sorted(source.glob('transfer-*.json'))]
    pairs = [v for p in sorted(source.glob('*.json')) if isinstance(v := json.loads(p.read_text()), dict) and set(v) == {'request', 'response'}]
    with closing(sqlite3.connect((source / 'records.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        baseline = json.loads(db.execute('SELECT body FROM records WHERE ref=?', (basis['core_identity_ref'],)).fetchone()[0])
    cleanup = json.loads((source / 'cleanup.json').read_text())
    decoded = decode_capture((source / 'n6.pcap').read_bytes(), point['ref'])
    correlate_capture(decoded, transfers)
    final = identities()
    ended = datetime.now(timezone.utc).isoformat()
    report = {'version': 'r3-steer-instance-verification-v1', 'started_at': basis['started_at'], 'ended_at': ended,
        'passed': all(v['passed'] for v in transfers) and len(transfers) == 10 and baseline['pods'] == final
                  and cleanup['routes_absent'] and cleanup['credentials_revoked'] == 2,
        'scope': 'Two simulated UEs; authenticated bounded POST MP4/ZIP; core then edge for new requests',
        'transfers': transfers, 'receipts': [v['response']['ref'] for v in pairs],
        'core_identity_unchanged': baseline['pods'] == final, 'core_checked_at': ended,
        'capture_sha256': decoded['sha256'], 'routes_withdrawn': cleanup['routes_absent'],
        'credentials_revoked': cleanup['credentials_revoked'] == 2,
        'session_continuity_verified': False, 'sla_verified': False, 'mid_connection_migration_verified': False,
        'analysis_mode': 'read_only_completed_capture', 'source_directory': str(source)}
    save(output / 'summary.json', report)
    return report


def main():
    os.umask(0o077)
    os.environ.setdefault('KUBECONFIG', str(Path.home() / '.kube/config'))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('--video', type=Path)
    parser.add_argument('--window-seconds', type=int)
    parser.add_argument('--analyze-existing', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if not args.analyze_existing and (not args.video or args.window_seconds is None or not 60 <= args.window_seconds <= 240):
        raise ValueError('Declare a bounded 60–240 second capability-test window')
    args.out.mkdir(parents=True, exist_ok=False)
    deployment = json.loads(args.deployment.read_text())
    sys.path.insert(0, deployment['release'])
    _module = _release_module(deployment['release'], 'common', 'function_host')
    private_record = _module.private_record
    _module = _release_module(deployment['release'], 'common', 'function_instance')
    PROFILE = _module.PROFILE
    RecordStore = _module.RecordStore
    now = _module.now
    _module = _release_module(deployment['release'], 'steer', 'http_steering')
    SteeringEngine = _module.SteeringEngine
    _module = _release_module(deployment['release'], 'common', 'traffic_capture')
    decode_capture = _module.decode_capture
    if args.analyze_existing:
        report = reanalyze(args.analyze_existing.resolve(strict=True), args.out)
        print(json.dumps({'passed': report['passed'], 'analysis_mode': report['analysis_mode']}))
        return 0 if report['passed'] else 1
    store = RecordStore(deployment['state'])
    lock = os.open(Path.home() / '.work/cnf-planner-live.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if (Path.home() / '.work/cnf-native-qos/window.json').exists():
        raise RuntimeError('Native maintenance window is active')
    start, run_id = now(), uuid4().hex
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=args.window_seconds)).isoformat()
    initial = identities()
    api = 'http://127.0.0.1:' + str(deployment['port'])
    health = query(api + '/healthz')
    settings = json.loads((Path(deployment['state']) / 'instance.json').read_text())['settings']
    engine = SteeringEngine(store, health['generation_ref'], settings['allowed_networks'],
                            settings['allowed_ports'], max_body_bytes=settings['max_body_bytes'])
    cluster = json.loads(subprocess.check_output(['kubectl', 'get', 'namespace', 'kube-system', '-o', 'json']))
    cluster_record = store.put({'version': 'r3-live-cluster-identity-v1', 'uid': cluster['metadata']['uid']})
    baseline = store.put({'version': 'r3-steer-live-baseline-v1', 'pods': initial, 'health': health, 'observed_at': start})
    basis = store.put({'version': 'r3-steer-live-test-plan-v1', 'mode': 'observed', 'run_id': run_id,
        'purpose': 'Independent business/content-gated core/edge forwarding; no SLA or automatic planning',
        'source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'started_at': start,
        'expires_at': expiry, 'core_identity_ref': baseline['ref'], 'cluster_ref': cluster_record['ref']})
    save(args.out / 'basis.json', basis)
    targets = {}
    for name, address, port in [('core', '192.168.244.128', 18781), ('edge', '192.168.244.130', 18782)]:
        desc = query('http://' + address + ':' + str(port) + '/descriptor')
        for item in desc['records']:
            if item['ref'].startswith('sha256:'):
                store.put(item)
            else:
                store.bind(item['ref'], {k: v for k, v in item.items() if k != 'ref'})
        targets[name] = desc['target']
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_STORED) as z:
        z.writestr('payload.bin', bytes(range(256)) * 1024)
    samples = {'video': args.video.read_bytes(), 'file_transfer': archive.getvalue()}
    bindings, files, receipts, transfers, cleanup = [], [], [], [], []
    capture, capture_stream, capture_error = None, None, None
    capture_path = args.out / 'n6.pcap'
    try:
        upf = next(n for n in initial if n.startswith('free5gc-helm-free5gc-upf-upf-'))
        pod = json.loads(kube('get', 'pod', upf, '-o', 'json'))
        node = json.loads(subprocess.check_output(['kubectl', 'get', 'node', pod['spec']['nodeName'], '-o', 'json']))
        point = private_record(store, 'r3-steer-n6-capture-point-v1', {
            'cluster_ref': cluster_record['ref'], 'node_binding': {'name': node['metadata']['name'], 'uid': node['metadata']['uid']},
            'pod_name': upf, 'pod_uid': pod['metadata']['uid'], 'interface': 'upfdata', 'path_stage': 'upf_n6'}, [baseline['ref']])
        save(args.out / 'capture-point.json', point)
        capture_stream = capture_path.open('xb');capture_error = (args.out / 'capture.stderr').open('xb')
        capture = subprocess.Popen(['kubectl', '-n', 'free5gc', 'exec', upf, '--', 'timeout', '--signal=INT',
            str(args.window_seconds), 'tcpdump', '-U', '-n', '-s', '0', '-i', 'upfdata', '-w', '-',
            'tcp and host ' + settings['data_address'] + ' and port ' + str(settings['data_port'])],
            stdout=capture_stream, stderr=capture_error)
        deadline = time.monotonic() + 8
        while capture_path.stat().st_size < 24:
            if capture.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('N6 capture did not become ready')
            time.sleep(.05)

        def request(binding, profile, target_name, task, prior=None):
            target = targets[target_name]
            selected = {'mode': 'classification_rule', 'service_id': binding['service_id'],
                'binding_ref': binding['ref'], 'session_refs': None, 'flow_ids': [],
                'backend_ref': health['backend_ref'], 'generation_ref': health['generation_ref']}
            selector = private_record(store, 'r3-http-steering-selector-v1', selected)
            projection = {'version': 'r3-steer-request-v1', 'task_id': task + '-' + run_id,
                'operation_id': 'steer-capability-' + run_id, 'service_id': binding['service_id'],
                'binding_ref': binding['ref'], 'flow_ids': [], 'classification_refs': [],
                'selector_ref': selector['ref'], 'selector': selected, 'target_endpoint_ref': target['ref'],
                'target_endpoint': target['content']['endpoint'], 'profile_ref': profile['ref'],
                'profile': {k: profile[k] for k in PROFILE},
                'route_base_state': 'present' if prior else 'absent', 'expected_route_ref': prior['ref'] if prior else None}
            current = engine.current(binding['ref'])
            state_evidence = store.put({'version': 'r3-steer-route-state-observation-v1',
                'binding_ref': binding['ref'], 'actual_route_ref': current['ref'] if current else None,
                'backend_ref': health['backend_ref'], 'generation_ref': health['generation_ref'], 'observed_at': now()})
            actual_policy = None
            if current:
                for old in reversed(receipts):
                    if old['response']['status'] == 'completed':
                        candidate = old['response']['result']['route']
                        configured = store.get(candidate['configuration_ref'])['content']['runtime_route_ref']
                        if configured == current['ref']:
                            actual_policy = candidate
                            break
                if actual_policy is None:
                    raise RuntimeError('Cannot prove the current route policy identity')
            state = store.put({'state': 'present' if current else 'absent',
                'configuration_ref': actual_policy['configuration_ref'] if actual_policy else None,
                'runtime_identity_ref': health['generation_ref'], 'observed_at': now(), 'evidence_refs': [state_evidence['ref']]})
            observed = store.put({'version': 'r3-observation-v1', 'mode': 'observed', 'observed_at': now(), 'expires_at': expiry,
                **{k: {'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [], 'issues': ['not_required_for_owned_ingress_binding_test']}
                   for k in ['nodes', 'ue_sessions', 'service_bindings', 'capacity']},
                'instances': {'status': 'ok', 'scope': {'cluster_ref': cluster_record['ref'], 'function_ids': ['business-steering']},
                    'items': [health['instance']], 'evidence_refs': [baseline['ref']], 'issues': []},
                'policies': {'status': 'ok', 'scope': {'cluster_ref': cluster_record['ref'], 'backend_refs': [health['backend_ref']], 'kinds': ['route']},
                    'items': [actual_policy] if actual_policy else [], 'evidence_refs': [state_evidence['ref']], 'issues': []}, 'issues': []})
            rules = {kind: None for kind in ['compatibility', 'isolation', 'capacity', 'reclamation']}
            for ref in store.get(profile['capability_contract_ref'])['preconditions']:
                rules[store.get(ref)['kind']] = ref
            scope = store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': cluster_record['ref'],
                'observation_ref': observed['ref'], 'impact_service_ids': [binding['service_id']], 'evidence_refs': [basis['ref']],
                'resources': [{'resource_ref': binding['route_resource_ref'], 'kind': 'route',
                    'base_state': projection['route_base_state'], 'state_ref': state['ref'],
                    'owner_service_ids': [binding['service_id']], 'dependent_service_ids': [],
                    'allowed_actions': ['create', 'update'], 'rule_refs': rules, 'evidence_refs': [binding['ref'], state_evidence['ref']]}]})
            boundary = store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'],
                'purpose': 'capability', 'deferred_steps': [], 'allowed_requests': [projection],
                'resource_scope_ref': scope['ref'], 'impact_service_ids': [binding['service_id']],
                'expires_at': expiry, 'evidence_refs': [basis['ref'], state_evidence['ref']]})
            context = store.put({'version': 'r3-dispatch-context-v1', 'operation_id': projection['operation_id'],
                'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': projection['task_id'],
                'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', 'install_route'],
                'resource_scope_ref': scope['ref'], 'impact_service_ids': [binding['service_id']], 'expires_at': expiry})
            item = store.put({**projection, 'execution_context_ref': context['ref']})
            value = query(api + '/invoke', item)
            receipts.append({'request': item, 'response': value})
            save(args.out / (task + '.json'), {'request': item, 'response': value})
            return item, value

        def transfer(case, dep, credential, payload, expected_status, target_name=None):
            if datetime.now(timezone.utc) >= datetime.fromisoformat(expiry):
                raise RuntimeError('Declared probe window expired')
            local = json.loads(kube('exec', 'deploy/' + dep, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))[0]['addr_info'][0]['local']
            path = '/tmp/r3-steer-' + run_id + '-' + case
            files.append((dep, path))
            began = now()
            value = json.loads(kube('exec', '-i', 'deploy/' + dep, '--', 'perl', '-e', CLIENT,
                settings['data_address'], str(settings['data_port']), local, path,
                data=credential.encode() + b'\n' + payload, timeout=22))
            received_hash = kube('exec', 'deploy/' + dep, '--', 'sha256sum', path).split()[0]
            event = query(api + '/events/' + value['event_id'])
            good = value['status'] == expected_status
            backend = None
            if target_name:
                endpoint = targets[target_name]['content']['endpoint']
                backend = query('http://' + endpoint['address'] + ':' + str(endpoint['port']) + '/events/' + value['event_id'])
                digest = hashlib.sha256(payload).hexdigest()
                good = good and value['received_bytes'] == len(payload) and received_hash == digest
                good = good and event['request_sha256'] == event['response_sha256'] == digest
                good = good and event['downstream_peer'] == [endpoint['address'], endpoint['port']]
                good = good and backend['content']['request_sha256'] == digest and backend['content']['request_bytes'] == len(payload)
            else:
                good = good and event['downstream_attempted'] is False
            transfers.append({'case': case, 'passed': good, 'client': value, 'received_sha256': received_hash,
                'started_at': began, 'ended_at': now(), 'event': event, 'backend_receive': backend,
                'expected_target_ref': targets[target_name]['ref'] if target_name else None})
            save(args.out / ('transfer-' + case + '.json'), transfers[-1])
            if not good:
                raise RuntimeError('Actual forwarding check failed: ' + case)

        for category, dep in [('video', 'ueransim-ue'), ('file_transfer', 'cnf-a-ue2')]:
            service = 'steer-test-' + category + '-' + run_id
            pod_name = next(n for n in initial if n.startswith(dep + '-'))
            owner = store.put({'version': 'r3-steer-test-business-owner-v1', 'service_id': service,
                'basis_ref': basis['ref'], 'ue_pod_name': pod_name, 'ue_pod_uid': initial[pod_name][0]})
            resource = store.put({'version': 'r3-owned-http-route-resource-v1', 'service_id': service, 'owner_ref': owner['ref']})
            binding = store.put({'version': 'r3-http-business-binding-v1', 'service_id': service,
                'state': 'active', 'owner_evidence_ref': owner['ref'], 'route_resource_ref': resource['ref']})
            credential = secrets.token_hex(32)
            engine.register_binding(service, binding['ref'], credential);bindings.append(binding)
            profile = health['profiles'][category]
            first_request, first = request(binding, profile, 'core', category + '-core')
            if first['status'] != 'completed' or first['change_state'] != 'changed':
                raise RuntimeError('Core route installation failed: ' + str(first['error']))
            assert query(api + '/invoke', first_request) == first, 'Duplicate receipt changed'
            transfer(category + '-core', dep, credential, samples[category], 200, 'core')
            _, second = request(binding, profile, 'edge', category + '-edge', first['result']['route'])
            assert second['status'] == 'completed' and second['change_state'] == 'changed', second
            transfer(category + '-edge', dep, credential, samples[category], 200, 'edge')
            _, stale = request(binding, profile, 'core', category + '-stale', first['result']['route'])
            assert (stale['status'], stale['change_state']) == ('not_executed', 'none'), stale
            transfer(category + '-wrong-content', dep, credential, b'opaque unsupported media', 422)
            # Authentication/absent-route rejection precedes body consumption.
            # Keep those negative probes short instead of racing a large upload
            # against the server's deliberately early HTTP close.
            transfer(category + '-wrong-owner', dep, secrets.token_hex(32), b'authentication rejection probe', 401)
            current = engine.current(binding['ref'])
            cleanup.append(engine.remove(binding['ref'], current['ref']))
            transfer(category + '-withdrawn', dep, credential, b'withdrawn-route rejection probe', 409)
    finally:
        for binding in bindings:
            current = engine.current(binding['ref'])
            if current:
                cleanup.append(engine.remove(binding['ref'], current['ref']))
            with closing(store.connect()) as db:
                db.execute('DELETE FROM steering_bindings WHERE binding_ref=? AND service_id=?', (binding['ref'], binding['service_id']))
                db.commit()
            cleanup.append(store.put({'version': 'r3-test-ingress-credential-revocation-v1',
                'binding_ref': binding['ref'], 'service_id': binding['service_id'], 'observed_at': now()}))
        for dep, path in files:
            kube('exec', 'deploy/' + dep, '--', 'rm', '-f', path)
        if capture:
            # The container's own bounded timeout flushes this capture. Never
            # search/kill other capture processes by command or process name.
            capture.wait(timeout=args.window_seconds + 12)
        if capture_stream:
            capture_stream.close();capture_error.close()
        save(args.out / 'cleanup.json', {'records': cleanup, 'routes_absent': all(engine.current(b['ref']) is None for b in bindings),
            'credentials_revoked': len(bindings), 'client_artifacts_removed': len(files), 'finished_at': now()})
        import sqlite3
        with closing(store.connect()) as source, closing(sqlite3.connect(args.out / 'records.sqlite')) as destination:
            source.backup(destination)

    decoded = decode_capture(capture_path.read_bytes(), point['ref'])
    correlate_capture(decoded, transfers)
    final = identities()
    report = {'version': 'r3-steer-instance-verification-v1', 'started_at': start, 'ended_at': now(),
        'passed': all(v['passed'] for v in transfers) and len(transfers) == 10 and initial == final,
        'scope': 'Two simulated UEs; authenticated bounded POST MP4/ZIP; core then edge for new requests',
        'transfers': transfers, 'receipts': [v['response']['ref'] for v in receipts],
        'core_identity_unchanged': initial == final, 'capture_sha256': decoded['sha256'],
        'routes_withdrawn': True, 'credentials_revoked': True, 'session_continuity_verified': False,
        'sla_verified': False, 'mid_connection_migration_verified': False}
    save(args.out / 'summary.json', report)
    print(json.dumps({'passed': report['passed'], 'transfers': len(transfers), 'out': str(args.out)}))
    os.close(lock)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
