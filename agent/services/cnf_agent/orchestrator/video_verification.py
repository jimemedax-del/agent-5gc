#!/usr/bin/env python3
"""Desktop-controlled real UE → gateway → edge processing → UE verification.

Uses the existing shared VM1 lock. The desktop's existing SSH connections reach
each VM; no new cross-VM credentials or host administrator settings are needed.
"""
import argparse
import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4

CLIENT = r'''
use strict;
my ($server,$port,$local,$out,$method,$path)=@ARGV;
$SIG{ALRM}=sub { die "HTTP deadline\n" }; alarm(20);
my $credential=<STDIN>; chomp($credential); binmode(STDIN);
my $payload; { local $/; $payload=<STDIN>; } $payload='' unless defined($payload);
socket(my $sock,2,1,6) or die "socket";
bind($sock,pack('S n a4 x8',2,0,pack('C4',split(/\./,$local)))) or die "bind";
connect($sock,pack('S n a4 x8',2,$port,pack('C4',split(/\./,$server)))) or die "connect";
my ($family,$localport)=unpack('S n',getsockname($sock));
my $request="$method $path HTTP/1.1\r\nHost: controlled-video\r\nContent-Type: application/octet-stream\r\nContent-Length: ".length($payload)."\r\nX-R3-Business-Credential: $credential\r\nConnection: close\r\n\r\n".$payload;
my $sent=0; while($sent<length($request)) { my $n=syswrite($sock,$request,length($request)-$sent,$sent);die "write" unless $n;$sent+=$n; }
my $header=''; while($header!~/\r\n\r\n$/) { my $b;my $n=sysread($sock,$b,1);die "header" unless $n;$header.=$b;die "header bound" if length($header)>16384; }
my ($status)=$header=~/^HTTP\/1\.[01] (\d+) /;
my ($length)=$header=~/\r\nContent-Length:\s*(\d+)\r\n/i;
my ($event)=$header=~/\r\nX-R3-(?:Forwarding|Delivery)-Event:\s*([a-f0-9]+)\r\n/i;
$event='' unless defined($event);
die "framing" unless defined($status) && defined($length) && $length<=16777216;
open(my $file,'>',$out) or die "output";binmode($file);
my $received=0; while($received<$length) { my $b;my $want=$length-$received;$want=65536 if $want>65536;my $n=sysread($sock,$b,$want);die "incomplete" unless $n;print $file $b or die "write output";$received+=$n; }
close($file) or die "close";close($sock);alarm(0);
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


def query(url, value=None, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(value).encode() if value is not None else None,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def saved(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)


def remote_worker(v):
    """Fixed trusted harness operations, never a function's JSON execution API."""
    os.umask(0o077)
    os.environ.setdefault('KUBECONFIG', str(Path.home() / '.kube/config'))
    if not re.fullmatch('[a-f0-9]{32}', v['run_id']):
        raise ValueError('Invalid verification namespace')
    deployment = v['deployment']
    sys.path.insert(0, deployment['release'])
    _module = _release_module(deployment['release'], 'common', 'function_host')
    private_record = _module.private_record
    _module = _release_module(deployment['release'], 'common', 'function_instance')
    PROFILE = _module.PROFILE
    RecordStore = _module.RecordStore
    now = _module.now
    _module = _release_module(deployment['release'], 'common', 'function_json')
    object_schema = _module.object_schema
    root = Path.home() / '.work/r3-functions/video/validation' / v['run_id']
    store = RecordStore(deployment['state'])
    runtime = v['runtime']
    cluster = runtime['cluster']
    video_settings = runtime['video']
    ue_deployment = runtime['live']['ue_map']['ue1'][0]
    params = v.get('params', {})
    operation = v['operation']
    service = 'video-test-' + v['run_id']

    def kube(*args, data=None):
        p = subprocess.run(['kubectl', '--request-timeout=8s', '-n', cluster['namespace'], *args],
            input=data, capture_output=True, timeout=35)
        if p.returncode:
            raise RuntimeError('Controlled cluster command failed: ' + p.stderr.decode(errors='replace')[-1000:])
        return p.stdout

    def core():
        return {p['metadata']['name']: [p['metadata']['uid'],
            [[c['containerID'], c['restartCount']] for c in p['status'].get('containerStatuses', [])]]
            for p in json.loads(kube('get', 'pods', '-o', 'json'))['items']}

    def import_records(values):
        for value in values:
            if value['ref'].startswith('sha256:'):
                store.put(value)
            else:
                store.bind(value['ref'], {k: val for k, val in value.items() if k != 'ref'})

    def closure(refs):
        found, queue = {}, list(refs)
        def walk(item):
            if isinstance(item, dict):
                for val in item.values():walk(val)
            elif isinstance(item, list):
                for val in item:walk(val)
            elif isinstance(item, str) and item.startswith(('sha256:', 'r3:')) and item not in found:
                queue.append(item)
        while queue:
            ref = queue.pop()
            if ref in found:
                continue
            item = store.get(ref)
            found[ref] = item;walk(item)
        return list(found.values())

    def observation(health, expiry, evidence_ref):
        return store.put({'version': 'r3-observation-v1', 'mode': 'observed', 'observed_at': now(), 'expires_at': expiry,
            **{key: {'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [],
                     'issues': ['not_a_node_admission_or_full_cluster_observation']}
                for key in ['nodes', 'ue_sessions', 'service_bindings', 'policies', 'capacity']},
            'instances': {'status': 'partial', 'scope': {'cluster_ref': None, 'function_ids': [health['instance']['function_id']]},
                'items': [health['instance']], 'evidence_refs': [evidence_ref], 'issues': ['only_selected_worker_observed']}, 'issues': []})

    def controlled(projection, health, basis, resource_ref, state_ref, rules, effect):
        observed = observation(health, basis['expires_at'], basis['ref'])
        scope = store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': None, 'observation_ref': observed['ref'],
            'resources': [{'resource_ref': resource_ref, 'kind': 'route' if effect == 'install_route' else 'media_output',
                'base_state': 'absent', 'state_ref': state_ref, 'owner_service_ids': [service], 'dependent_service_ids': [],
                'allowed_actions': ['create'], 'rule_refs': rules, 'evidence_refs': [basis['ref'], state_ref]}],
            'impact_service_ids': [service], 'evidence_refs': [basis['ref']]})
        boundary = store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'], 'purpose': 'capability',
            'deferred_steps': [], 'allowed_requests': [projection], 'resource_scope_ref': scope['ref'],
            'impact_service_ids': [service], 'expires_at': basis['expires_at'], 'evidence_refs': [basis['ref'], state_ref]})
        context = store.put({'version': 'r3-dispatch-context-v1', 'operation_id': projection['operation_id'],
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': projection['task_id'],
            'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', effect],
            'resource_scope_ref': scope['ref'], 'impact_service_ids': [service], 'expires_at': basis['expires_at']})
        return store.put({**projection, 'execution_context_ref': context['ref']})

    def state_evidence(resource_ref, generation, absence):
        evidence = private_record(store, 'r3-video-test-resource-observation-v1',
            {'resource_ref': resource_ref, 'absence_checks': absence, 'observed_at': now()})
        if not absence or not all(absence.values()):
            raise ValueError('The exact owned resource baseline is not absent')
        return store.put({'state': 'absent', 'configuration_ref': None, 'runtime_identity_ref': generation,
            'observed_at': now(), 'evidence_refs': [evidence['ref']]})

    def engine():
        _module = _release_module(deployment['release'], 'steer', 'http_steering')
        SteeringEngine = _module.SteeringEngine
        health = query('http://127.0.0.1:' + str(deployment['port']) + '/healthz')
        settings = json.loads((store.root / 'instance.json').read_text())['settings']
        return SteeringEngine(store, health['generation_ref'], settings['allowed_networks'],
            settings['allowed_ports'], max_body_bytes=settings['max_body_bytes']), health

    if operation == 'edge_info':
        health = query('http://127.0.0.1:' + str(deployment['control_port']) + '/healthz')
        desc = query('http://' + health['data_address'] + ':' + str(health['data_port']) + '/descriptor')
        return {'health': health, 'descriptor': desc}
    if operation == 'gateway_prepare':
        root.mkdir(parents=True, exist_ok=False)
        initial = core()
        saved(root / 'initial-core.json', initial)
        source = base64.b64decode(params['source_media'], validate=True)
        (root / 'source.mp4').write_bytes(source)
        eng, health = engine()
        import_records(params['target']['records'])
        pod = next(name for name in initial if name.startswith(ue_deployment + '-'))
        basis = store.put({'version': 'r3-video-live-test-plan-v1', 'mode': 'observed', 'service_id': service,
            'purpose': 'Independent bounded video function with actual ingress and business receipt; no SLA',
            'source_sha256': params['verification_source_sha256'], 'source_media_sha256': hashlib.sha256(source).hexdigest(),
            'ue_runtime_binding': {'type': 'kubernetes', 'api_version': 'v1', 'kind': 'Pod', 'namespace': cluster['namespace'],
                                  'name': pod, 'uid': initial[pod][0]},
            'started_at': now(), 'expires_at': params['expires_at']})
        route_resource = store.put({'version': 'r3-owned-video-test-route-v1', 'service_id': service, 'owner_ref': basis['ref']})
        binding = store.put({'version': 'r3-http-business-binding-v1', 'service_id': service, 'state': 'active',
            'owner_evidence_ref': basis['ref'], 'route_resource_ref': route_resource['ref']})
        eng.register_binding(service, binding['ref'], params['credential'])
        saved(root / 'binding.json', binding);saved(root / 'basis.json', basis)
        selected = {'mode': 'classification_rule', 'service_id': service, 'binding_ref': binding['ref'], 'session_refs': None,
            'flow_ids': [], 'backend_ref': health['backend_ref'], 'generation_ref': health['generation_ref']}
        selector = private_record(store, 'r3-http-steering-selector-v1', selected)
        profile = health['profiles']['video'];target = params['target']['target']
        projection = {'version': 'r3-steer-request-v1', 'task_id': 'video-route-' + v['run_id'],
            'operation_id': 'video-capability-' + v['run_id'], 'service_id': service, 'binding_ref': binding['ref'],
            'flow_ids': [], 'classification_refs': [], 'selector_ref': selector['ref'], 'selector': selected,
            'target_endpoint_ref': target['ref'], 'target_endpoint': target['content']['endpoint'],
            'profile_ref': profile['ref'], 'profile': {k: profile[k] for k in PROFILE},
            'route_base_state': 'absent', 'expected_route_ref': None}
        before = state_evidence(route_resource['ref'], health['generation_ref'], {'binding_route_absent': eng.current(binding['ref']) is None})
        rules = {key: None for key in ['compatibility', 'isolation', 'capacity', 'reclamation']}
        for ref in store.get(profile['capability_contract_ref'])['preconditions']:rules[store.get(ref)['kind']] = ref
        request = controlled(projection, health, basis, route_resource['ref'], before['ref'], rules, 'install_route')
        receipt = query('http://127.0.0.1:' + str(deployment['port']) + '/invoke', request)
        saved(root / 'route-request.json', request);saved(root / 'route-receipt.json', receipt)
        assert receipt['status'] == 'completed', receipt
        saved(root / 'route.json', receipt['result']['route'])
        upf = next(name for name in initial if name.startswith('free5gc-helm-free5gc-upf-upf-'))
        upf_pod = json.loads(kube('get', 'pod', upf, '-o', 'json'))
        node = json.loads(kube('get', 'node', upf_pod['spec']['nodeName'], '-o', 'json'))
        point = private_record(store, 'r3-video-n6-capture-point-v1', {'node_binding': {
            'name': node['metadata']['name'], 'uid': node['metadata']['uid']}, 'pod_name': upf,
            'pod_uid': upf_pod['metadata']['uid'], 'interface': 'upfdata', 'path_stage': 'upf_n6'})
        saved(root / 'capture-point.json', point)
        command = ['kubectl', '-n', cluster['namespace'], 'exec', upf, '--', 'timeout', '--signal=INT', str(params['window_seconds']),
            'tcpdump', '-U', '-n', '-s', '0', '-i', 'upfdata', '-w', '-',
            f"tcp and ((host {video_settings['gateway_ip']} and port {video_settings['gateway_data_port']}) or (host {video_settings['edge_ip']} and port {video_settings['edge_data_port']}))"]
        runner = 'import json,pathlib,subprocess,time\nr=pathlib.Path(__file__).parent\nwith (r/"n6.pcap").open("xb") as out,(r/"capture.stderr").open("xb") as err:\n p=subprocess.run(' + repr(command) + ',stdout=out,stderr=err,stdin=subprocess.DEVNULL)\nwith (r/"capture-terminal.json").open("x") as f:json.dump({"exit_code":p.returncode,"finished_unix":time.time()},f)\n'
        (root / 'capture-runner.py').write_text(runner)
        with (root / 'capture-runner.log').open('xb') as log:
            process = subprocess.Popen([sys.executable, str(root / 'capture-runner.py')], stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, start_new_session=True, close_fds=True)
        ticks = Path('/proc', str(process.pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]
        saved(root / 'capture-handle.json', {'pid': process.pid, 'start_ticks': ticks})
        deadline = time.monotonic() + 8
        while not (root / 'n6.pcap').exists() or (root / 'n6.pcap').stat().st_size < 24:
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('Video N6 capture did not become ready')
            time.sleep(.05)
        return {'root': str(root), 'basis': basis, 'binding_ref': binding['ref'], 'route': receipt['result']['route']}
    if operation in ('upload', 'download'):
        basis = json.loads((root / 'basis.json').read_text())
        if datetime.now(timezone.utc) >= datetime.fromisoformat(basis['expires_at']):
            raise ValueError('Declared video probe window expired')
        assert core()[basis['ue_runtime_binding']['name']][0] == basis['ue_runtime_binding']['uid']
        local = json.loads(kube('exec', 'deploy/' + ue_deployment, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))[0]['addr_info'][0]['local']
        path = '/tmp/r3-video-' + v['run_id'] + '-' + operation
        saved(root / (operation + '-intent.json'), {'client_path': path, 'started_at': now()})
        payload = (root / 'source.mp4').read_bytes() if operation == 'upload' else b''
        address, port, method, target = (video_settings['gateway_ip'], video_settings['gateway_data_port'], 'POST', '/data') if operation == 'upload' else (
            video_settings['edge_ip'], video_settings['edge_data_port'], 'GET', '/outputs/' + params['slot_id'])
        started = now()
        client = json.loads(kube('exec', '-i', 'deploy/' + ue_deployment, '--', 'perl', '-e', CLIENT,
            address, str(port), local, path, method, target, data=params['credential'].encode() + b'\n' + payload))
        digest = kube('exec', 'deploy/' + ue_deployment, '--', 'sha256sum', path).decode().split()[0]
        raw = kube('exec', 'deploy/' + ue_deployment, '--', 'cat', path)
        assert hashlib.sha256(raw).hexdigest() == digest and len(raw) == client['received_bytes']
        result = {'client': client, 'sha256': digest, 'bytes': len(raw), 'started_at': started, 'ended_at': now(),
            'ue_runtime_binding': basis['ue_runtime_binding']}
        assert client['status'] == 200, result
        if operation == 'upload':
            ingress = json.loads(raw)
            gateway = query('http://127.0.0.1:' + str(deployment['port']) + '/events/' + client['event_id'])
            route = json.loads((root / 'route.json').read_text())
            assert gateway['request_sha256'] == basis['source_media_sha256'] == ingress['sha256']
            assert gateway['response_sha256'] == digest and gateway['service_id'] == service and gateway['backend_status'] == 200
            result.update(ingress=ingress, gateway_event=gateway, route=route)
            result['records'] = closure([basis['ref'], route['ref'], gateway['ref']])
        else:
            (root / 'received.mp4').write_bytes(raw)
        saved(root / (operation + '.json'), result)
        return result
    if operation == 'edge_process':
        root.mkdir(parents=True, exist_ok=False)
        import_records(params['upload']['records'])
        health = query('http://127.0.0.1:' + str(deployment['control_port']) + '/healthz')
        upload = params['upload'];basis = store.get(params['basis_ref'])
        ingress = store.get(upload['ingress']['ingress_ref'], 'r3-video-ingress-v1')['content']
        assert ingress['sha256'] == upload['gateway_event']['request_sha256'] == basis['source_media_sha256']
        association = private_record(store, 'r3-video-input-association-v1', {'service_id': service,
            'binding_ref': upload['gateway_event']['binding_ref'], 'route_ref': upload['route']['ref'],
            'instance_id': deployment['instance_id'], 'ingress_ref': upload['ingress']['ingress_ref'],
            'gateway_event_ref': upload['gateway_event']['ref'], 'basis_ref': basis['ref']})
        media = private_record(store, 'r3-video-media-v1', {'blob_ref': ingress['blob_ref'], 'service_id': service,
            'bytes': ingress['bytes'], 'sha256': ingress['sha256'], 'origin': 'business_ingress', 'association_ref': association['ref']})
        slot = private_record(store, 'r3-video-output-slot-v1', {'slot_id': params['slot_id'], 'service_id': service,
            'instance_id': deployment['instance_id'], 'owner_evidence_ref': basis['ref']})
        endpoint = private_record(store, 'r3-video-output-endpoint-v1', {'slot_ref': slot['ref'], 'service_id': service,
            'generation_ref': health['generation_ref'], 'instance_id': deployment['instance_id'], 'protocol': 'HTTP',
            'address': health['data_address'], 'port': health['data_port'], 'path': '/outputs/' + params['slot_id']})
        with closing(store.connect()) as db:
            db.execute('INSERT INTO video_access VALUES(?,?,?,?,?,?)', (params['slot_id'], service,
                hashlib.sha256(params['credential'].encode()).hexdigest(), endpoint['ref'],
                upload['gateway_event']['binding_ref'], health['generation_ref']));db.commit()
        saved(root / 'access.json', {'slot_id': params['slot_id'], 'service_id': service, 'endpoint_ref': endpoint['ref']})
        delivery = {'mode': 'business_endpoint', 'output_endpoint_ref': endpoint['ref'], 'consumer_service_id': service,
                    'binding_ref': upload['gateway_event']['binding_ref']}
        plan = private_record(store, 'r3-video-delivery-plan-v1', {'service_id': service, 'output_slot_ref': slot['ref'], 'delivery': delivery})
        profile = health['profile']
        projection = {'version': 'r3-video-process-request-v1', 'task_id': 'video-process-' + v['run_id'],
            'operation_id': 'video-capability-' + v['run_id'], 'service_id': service, 'input_media_ref': media['ref'],
            'output_slot_ref': slot['ref'], 'instance_id': deployment['instance_id'], 'route_ref': upload['route']['ref'],
            'profile_ref': profile['ref'], 'profile': {k: profile[k] for k in PROFILE | {'resource_contract_ref'}},
            'delivery_ref': plan['ref'], 'delivery': delivery}
        with closing(store.connect()) as db:
            row = db.execute('SELECT 1 FROM video_outputs WHERE slot_ref=?', (slot['ref'],)).fetchone()
        before = state_evidence(slot['ref'], health['generation_ref'], {'output_file_absent': not (store.root / 'outputs' / (params['slot_id'] + '.mp4')).exists(), 'output_claim_absent': row is None})
        rules = {store.get(ref)['kind']: ref for ref in store.get(profile['capability_contract_ref'])['preconditions']}
        request = controlled(projection, health, basis, slot['ref'], before['ref'], rules, 'create_output')
        saved(root / 'request.json', request)
        api = 'http://127.0.0.1:' + str(deployment['control_port']) + '/invoke'
        receipt = query(api, request)
        saved(root / 'receipt.json', receipt)
        assert receipt['status'] == 'completed' and receipt['result']['verification']['status'] == 'verified', receipt
        assert query(api, request) == receipt, 'Duplicate video task changed its receipt'
        assert receipt['result']['delivery']['status'] == 'not_verified', 'No receiver proof exists at invocation time'
        return {'request': request, 'receipt': receipt, 'records': closure([request['ref'], receipt['ref']])}
    if operation == 'edge_facts':
        request = json.loads((root / 'request.json').read_text())
        receipt = json.loads((root / 'receipt.json').read_text())
        event = query('http://127.0.0.1:' + str(deployment['control_port']) + '/events/' + params['event_id'])
        media = store.get(receipt['result']['output_media_ref'], 'r3-video-media-v1')
        assert event['content']['output_media_ref'] == media['ref'] and event['content']['endpoint_ref'] == request['delivery']['output_endpoint_ref']
        return {'event': event, 'output_media': media, 'records': closure([event['ref'], media['ref']])}
    if operation == 'capture_status':
        if (root / 'capture-terminal.json').exists():
            return {'state': 'terminal', **json.loads((root / 'capture-terminal.json').read_text())}
        return {'state': 'running', 'bytes': (root / 'n6.pcap').stat().st_size}
    if operation == 'gateway_cleanup':
        eng, _ = engine()
        with closing(store.connect()) as db:
            rows = db.execute('SELECT binding_ref FROM steering_bindings WHERE service_id=?', (service,)).fetchall()
        if not rows:
            return {'route_absent': True, 'credential_revoked': True, 'client_artifacts_removed': True,
                    'reason': 'No ingress binding in this unique controlled-test namespace'}
        assert len(rows) == 1, 'Ambiguous test binding ownership'
        binding = store.get(rows[0][0], 'r3-http-business-binding-v1')
        route = json.loads((root / 'route.json').read_text()) if (root / 'route.json').exists() else None
        current = eng.current(binding['ref'])
        removed = None
        if current:
            owner = store.get(current['owner_ref'], 'r3-dispatch-context-v1')
            assert current['service_id'] == service and owner['task_id'] == 'video-route-' + v['run_id'], 'Route ownership drift'
            if route:
                assert store.get(route['configuration_ref'])['content']['runtime_route_ref'] == current['ref'], 'Route configuration drift'
            removed = eng.remove(binding['ref'], current['ref'])
        with closing(store.connect()) as db:
            db.execute('DELETE FROM steering_bindings WHERE binding_ref=? AND service_id=?', (binding['ref'], service));db.commit()
        for name in ('upload', 'download'):
            path = '/tmp/r3-video-' + v['run_id'] + '-' + name
            kube('exec', 'deploy/' + ue_deployment, '--', 'rm', '-f', path)
        result = {'route_absent': eng.current(binding['ref']) is None, 'credential_revoked': True,
                  'client_artifacts_removed': True, 'withdrawal': removed}
        saved(root / 'cleanup.json', result)
        return result
    if operation == 'edge_cleanup':
        with closing(store.connect()) as db:
            owned = db.execute('SELECT slot_id,endpoint_ref FROM video_access WHERE service_id=?', (service,)).fetchall()
            for slot_id, endpoint_ref in owned:
                db.execute('DELETE FROM video_access WHERE slot_id=? AND service_id=? AND endpoint_ref=?', (slot_id, service, endpoint_ref))
            db.commit()
            absent = db.execute('SELECT 1 FROM video_access WHERE service_id=?', (service,)).fetchone() is None
        result = {'access_absent': absent, 'outputs_retained': True}
        if root.exists():saved(root / 'cleanup.json', result)
        return result
    if operation == 'finish':
        _module = _release_module(deployment['release'], 'common', 'traffic_capture')
        decode_capture = _module.decode_capture
        http_bodies = _module.http_bodies
        import_records(params['video']['records']);import_records(params['facts']['records'])
        point = json.loads((root / 'capture-point.json').read_text())
        capture = decode_capture((root / 'n6.pcap').read_bytes(), point['ref'])
        upload = json.loads((root / 'upload.json').read_text());download = json.loads((root / 'download.json').read_text())
        mappings = {}
        for label, client, header in [('upload', upload, 'X-R3-Forwarding-Event'), ('download', download, 'X-R3-Delivery-Event')]:
            token = (header + ': ' + client['client']['event_id']).lower().encode()
            flows = []
            for flow in capture['connections']:
                for stream, gap in flow['streams'].values():
                    if not gap and not flow['truncated_prefix'] and token in stream.lower() and any(
                        framing in ('content_length', 'chunked') and hashlib.sha256(raw).hexdigest() == client['sha256']
                        for raw, framing in http_bodies(stream)):
                        flows.append({'flow_id': flow['flow_id'], 'transport_tuple': list(flow['tuple'])})
            assert len(flows) == 1, (label, flows)
            mappings[label] = flows[0]
        video = params['video'];facts = params['facts'];media = facts['output_media']['content'];event = facts['event']['content']
        assert download['sha256'] == media['sha256'] == event['sha256'] and download['bytes'] == media['bytes'] == event['bytes']
        request = video['request'];receipt = video['receipt']
        delivery_definition = {'delivery_ref': request['delivery_ref'], 'output_media_ref': receipt['result']['output_media_ref'],
            'endpoint_ref': request['delivery']['output_endpoint_ref'], 'binding_ref': request['delivery']['binding_ref'],
            'flow_ids': [mappings['download']['flow_id']]}
        evidence = private_record(store, 'r3-video-business-receipt-evidence-v1', {'definition': delivery_definition,
            'actual_client': download, 'edge_event_ref': facts['event']['ref'], 'capture_sha256': capture['sha256'],
            'point_ref': point['ref'], 'flow_mappings': mappings, 'business_source_ref': json.loads((root / 'basis.json').read_text())['ref']},
            [request['delivery_ref'], receipt['result']['output_media_ref'], facts['event']['ref'], point['ref']])
        method = private_record(store, 'r3-media-delivery-measurement-method-v1', {'source_sha256': params['verification_source_sha256'],
            'method': 'exact_receiver_bytes_sha256_and_n6_response_event_connection', 'evidence_ref': evidence['ref']}, [evidence['ref']])
        # The method evaluates a completed acquisition; it does not issue more traffic.
        string = {'type': 'string', 'minLength': 1};optional = {'anyOf': [string, {'type': 'null'}]}
        definition_schema = object_schema({key: {'type': 'array', 'items': string, 'minItems': 1} if key == 'flow_ids' else string for key in delivery_definition})
        contract_schema = object_schema({'version': {'const': 'r3-measurement-contract-v1'}, 'ref': string,
            'metric': {'const': 'media_delivery'}, 'definition': definition_schema, 'method_ref': optional, 'criterion_rule_ref': optional})
        schema = object_schema({'version': {'const': 'r3-measurement-request-v1'}, 'ref': string, 'task_id': string,
            'operation_id': optional, 'service_id': optional, 'execution_context_ref': optional,
            'subject_refs': {'type': 'array', 'items': string, 'minItems': 1},
            'targets': {'type': 'array', 'items': object_schema({'document_ref': string, 'path': string})},
            'contract_ref': string, 'contract': contract_schema,
            'window': object_schema({'start_at': {'type': 'string', 'format': 'date-time'}, 'end_at': {'type': 'string', 'format': 'date-time'}})})
        input_contract = store.put({'version': 'r3-message-contract-v1', 'message_version': 'r3-measurement-request-v1',
            'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **schema}})
        parameters = {'checks': ['exact_business_media_endpoint', 'complete_receiver_bytes_and_sha256', 'unique_syn_scoped_n6_response']}
        rule = store.put({'version': 'r3-controlled-rule-v1', 'kind': 'measurement', 'implementation_ref': method['ref'],
            'input_contract_ref': input_contract['ref'], 'parameters_schema': object_schema({k: {'const': val} for k, val in parameters.items()}),
            'parameters': parameters, 'evidence_refs': [evidence['ref']]})
        contract = store.put({'version': 'r3-measurement-contract-v1', 'metric': 'media_delivery', 'definition': delivery_definition,
            'method_ref': method['ref'], 'criterion_rule_ref': rule['ref']})
        target = {'document_ref': request['delivery_ref'], 'path': '/content'}
        measured = store.put({'version': 'r3-measurement-request-v1', 'task_id': 'video-delivery-' + v['run_id'],
            'operation_id': request['operation_id'], 'service_id': service, 'execution_context_ref': None,
            'subject_refs': [receipt['result']['output_media_ref'], request['delivery']['output_endpoint_ref']],
            'targets': [target], 'contract_ref': contract['ref'], 'contract': contract,
            'window': {'start_at': download['started_at'], 'end_at': download['ended_at']}})
        measurement = store.put({'version': 'r3-measurement-result-v1', 'request_ref': measured['ref'], 'task_id': measured['task_id'],
            'process_status': 'completed', 'conclusion': 'met', 'actual_window': measured['window'],
            'metrics': [{'name': 'check_passed', 'value': 1, 'unit': 'boolean', 'sample_count': 1}],
            'comparisons': [{'target': target, 'conclusion': 'met', 'reason': 'Actual business receiver, exact processed object, complete N6 response'}],
            'evidence_refs': [evidence['ref']], 'error': None, 'recorded_at': now()})
        same = core() == json.loads((root / 'initial-core.json').read_text())
        result = {'version': 'r3-video-instance-verification-v1', 'passed': same and params['cleanup']['route_absent'] and params['edge_cleanup']['access_absent'],
            'core_identity_unchanged': same, 'request': request, 'receipt': receipt, 'delivery_measurement': measurement,
            'flow_mappings': mappings, 'capture_sha256': capture['sha256'], 'output_sha256': download['sha256'],
            'cleanup': params['cleanup'], 'edge_cleanup': params['edge_cleanup'], 'sla_verified': False,
            'automatic_planning_verified': False, 'video_output_verified': True, 'business_receipt_verified': True}
        saved(root / 'summary.json', result)
        import sqlite3
        with closing(store.connect()) as source, closing(sqlite3.connect(root / 'records.sqlite')) as destination:source.backup(destination)
        import zipfile
        with zipfile.ZipFile(root / 'evidence.zip', 'x', zipfile.ZIP_DEFLATED) as z:
            for path in sorted(root.iterdir()):
                if path.is_file() and path.name != 'evidence.zip':z.write(path, path.name)
        return {'passed': result['passed'], 'core_identity_unchanged': same, 'root': str(root),
            'archive': {'path': str(root / 'evidence.zip'), 'bytes': (root / 'evidence.zip').stat().st_size,
                        'sha256': hashlib.sha256((root / 'evidence.zip').read_bytes()).hexdigest()},
            'delivery_measurement_ref': measurement['ref']}
    raise ValueError('Unknown fixed video verification operation')


def rpc(host, deployment, run_id, operation, params=None):
    from services.cnf_agent.runtime.configuration import runtime_configuration
    runtime = runtime_configuration()
    payload = {'deployment': deployment, 'run_id': run_id, 'operation': operation, 'params': params or {},
               'runtime': {name: runtime.section(name) for name in ('cluster', 'video', 'live')}}
    source = 'RPC_ARGS=' + repr(payload) + '\n' + Path(__file__).read_text(encoding='utf-8')
    p = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
        '-o', 'ServerAliveCountMax=2', host, 'python3', '-'], input=source, text=True, encoding='utf-8',
        capture_output=True, timeout=120, **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if p.returncode:
        raise RuntimeError(operation + ' failed; reconcile the same run namespace: ' + p.stderr[-2400:])
    return json.loads(p.stdout)


def main():
    if 'RPC_ARGS' in globals():
        print(json.dumps(remote_worker(globals()['RPC_ARGS'])));return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-config', type=Path, help='Agent runtime configuration')
    parser.add_argument('--deployment', type=Path, help='Explicit video deployment override')
    parser.add_argument('--gateway-deployment', type=Path, help='Explicit gateway deployment override')
    parser.add_argument('--video', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--window-seconds', type=int, required=True)
    args = parser.parse_args()
    if not re.fullmatch('[a-f0-9]{32}', args.run_id) or not 120 <= args.window_seconds <= 420:
        raise ValueError('Use an exact new run identity and explicit bounded test window')
    args.out.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from services.cnf_agent.runtime.experiment_window import ExperimentWindow
    from services.cnf_agent.runtime.configuration import RuntimeConfiguration
    runtime = RuntimeConfiguration(args.runtime_config)
    os.environ['CNF_AGENT_CONFIG'] = str(runtime.path)
    video = json.loads(args.deployment.read_text(encoding='utf-8')) if args.deployment else runtime.section('video')['deployment']
    gateway = json.loads(args.gateway_deployment.read_text(encoding='utf-8')) if args.gateway_deployment else runtime.section('video')['gateway_deployment']
    core_host = runtime.section('cluster')['ssh_host']
    edge_host = runtime.section('cluster')['edge_ssh_host']
    source_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    ingress_token, output_token = secrets.token_hex(32), secrets.token_hex(32)
    prepared = processing = upload = download = facts = None
    cleanup, edge_cleanup = {}, {}
    with ExperimentWindow(host=core_host) as window:
        saved(args.out / 'window.json', window.evidence)
        info = rpc(edge_host, video, args.run_id, 'edge_info')
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=args.window_seconds)).isoformat()
        try:
            prepared = rpc(core_host, gateway, args.run_id, 'gateway_prepare', {
                'source_media': base64.b64encode(args.video.read_bytes()).decode(), 'target': info['descriptor'],
                'verification_source_sha256': source_sha, 'credential': ingress_token, 'expires_at': expiry,
                'window_seconds': args.window_seconds})
            saved(args.out / 'prepared.json', prepared)
            print('Real edge ingress route and bounded N6 capture ready', flush=True)
            upload = rpc(core_host, gateway, args.run_id, 'upload', {'credential': ingress_token})
            saved(args.out / 'upload.json', upload)
            processing = rpc(edge_host, video, args.run_id, 'edge_process', {'upload': upload,
                'basis_ref': prepared['basis']['ref'], 'slot_id': uuid4().hex, 'credential': output_token})
            saved(args.out / 'processing.json', processing)
            endpoint = next(r for r in processing['records'] if r['ref'] == processing['request']['delivery']['output_endpoint_ref'])
            slot_id = endpoint['content']['path'].rsplit('/', 1)[1]
            print('Real edge processing and complete video/audio checks passed', flush=True)
            download = rpc(core_host, gateway, args.run_id, 'download', {'credential': output_token, 'slot_id': slot_id})
            saved(args.out / 'download.json', download)
            facts = rpc(edge_host, video, args.run_id, 'edge_facts', {'event_id': download['client']['event_id']})
            saved(args.out / 'edge-receipt.json', facts)
        finally:
            cleanup_errors = []
            try:
                cleanup = rpc(core_host, gateway, args.run_id, 'gateway_cleanup')
                saved(args.out / 'gateway-cleanup.json', cleanup)
            except Exception as error:
                cleanup_errors.append(str(error));saved(args.out / 'gateway-cleanup-error.json', {'error': str(error)})
            try:
                edge_cleanup = rpc(edge_host, video, args.run_id, 'edge_cleanup')
                saved(args.out / 'edge-cleanup.json', edge_cleanup)
            except Exception as error:
                cleanup_errors.append(str(error));saved(args.out / 'edge-cleanup-error.json', {'error': str(error)})
            if cleanup_errors:
                raise RuntimeError('Reconcile the original cleanup before another test: ' + repr(cleanup_errors))
        print('Business download completed; temporary bindings revoked; waiting for capture flush', flush=True)
        deadline = time.monotonic() + args.window_seconds + 15
        while True:
            capture = rpc(core_host, gateway, args.run_id, 'capture_status')
            if capture['state'] == 'terminal':
                assert capture['exit_code'] in (0, 124), capture
                break
            if time.monotonic() > deadline:
                raise RuntimeError('Capture did not finish; preserve its namespace for reconciliation')
            time.sleep(10)
        result = rpc(core_host, gateway, args.run_id, 'finish', {'video': processing, 'facts': facts,
            'cleanup': cleanup, 'edge_cleanup': edge_cleanup, 'verification_source_sha256': source_sha})
        saved(args.out / 'summary.json', result)
        print(json.dumps(result), flush=True)
        if not result['passed']:
            raise RuntimeError('Video independent capability checks did not pass')


if __name__ == '__main__':
    main()
