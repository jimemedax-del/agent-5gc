#!/usr/bin/env python3
"""Controlled formal-interface dual-UE QoS validation with owned cleanup.

Every experimental rate and window is explicit. This exercises the independent
function, not automatic Agent dispatch, formal two-gate acceptance or user SLA.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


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


def save(path, value):
    with path.open('x', encoding='utf-8') as stream:json.dump(value, stream, indent=2, allow_nan=False)


def worker(config_path):
    """Keep the actual lock on VM1 even when the controller connection drops."""
    import fcntl
    config = json.loads(config_path.read_text());root = Path(config['root'])
    lock_path = Path.home() / '.work/cnf-planner-live.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (Path.home() / '.work/cnf-native-qos/window.json').exists():
            raise ValueError('An incompatible native maintenance window is active')
        window = {'pid': os.getpid(), 'start_ticks': Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
                  'lock': str(lock_path), 'held': True, 'ownership': 'detached_verification_worker'}
        save(root / 'worker-window.json', window)
        _worker(config_path, window)
    except Exception as error:
        if not (root / 'terminal.json').exists():
            save(root / 'terminal.json', {'passed': False, 'native_class_baseline_restored': False,
                'cleanup_status': 'unknown', 'errors': [str(error)], 'traceback': traceback.format_exc()})
        raise
    finally:os.close(fd)


def _worker(config_path, owned_window):
    config = json.loads(config_path.read_text());root = Path(config['root'])
    config['window'] = owned_window
    expected = Path.home() / '.work/r3-functions/assure/validation' / config['run_id']
    if root.resolve() != expected.resolve():raise ValueError('Unexpected validation root')
    deployment = config['deployment'];release = Path(deployment['release']).resolve()
    release.relative_to(Path.home() / '.work/r3-functions/assure/releases')
    sys.path.insert(0, str(release))
    _module = _release_module(release, 'assure', 'assure_instance')
    load = _module.load
    _module = _release_module(release, 'assure', 'assure_targets')
    numeric_targets = _module.numeric_targets
    _module = _release_module(release, 'common', 'function_host')
    private_record = _module.private_record
    _module = _release_module(release, 'common', 'function_instance')
    PROFILE = _module.PROFILE
    now = _module.now
    _module = _release_module(release, 'common', 'function_json')
    object_schema = _module.object_schema
    _module = _release_module(release, 'common', 'function_mutations')
    authorize_test_change = _module.authorize_test_change
    _module = _release_module(release, 'assure', 'native_qos_backend')
    require_window = _module.require_window

    store, descriptor, profile, engine = load(Path(deployment['state']))
    url = deployment['control_url'];pairs, cases, measurements, cleanup, errors = [], [], [], [], []
    started = datetime.now(timezone.utc);expiry = (started + timedelta(seconds=config['window_seconds'])).isoformat()
    basis = store.put({'version': 'r3-assure-function-validation-plan-v1', 'mode': 'observed',
        'scope': 'Explicit controlled two-UE TCP downlink experiment; not user SLA', 'window': config['window'],
        'run_id': config['run_id'], 'started_at': started.isoformat(), 'expires_at': expiry,
        'minimum_mbps': config['minimum_mbps'], 'maximum_mbps': config['maximum_mbps'],
        'cap_only_mbps': config['cap_only_mbps'], 'min_only_mbps': config['min_only_mbps'],
        'measurement_seconds': config['measurement_seconds'],
        'verification_source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    save(root / 'basis.json', basis)
    rules = {store.get(ref)['kind']: ref for ref in store.get(profile['capability_contract_ref'])['preconditions']}

    def phase(name):
        temp = root / 'phase.next';temp.write_text(json.dumps({'phase': name, 'observed_at': now()}));temp.replace(root / 'phase.json')
    def query(path, body=None):
        request = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:return json.load(response)
        except urllib.error.HTTPError as error:raise RuntimeError('Function management request failed: ' + error.read(5000).decode()) from error
    def identities():
        pods = json.loads(engine.backend.kube('-n', 'free5gc', 'get', 'pods', '-o', 'json'))['items']
        return {p['metadata']['name']: {'uid': p['metadata']['uid'], 'containers': [
            [c['containerID'], c['restartCount'], c['ready']] for c in p['status'].get('containerStatuses', [])]} for p in pods}
    def snapshot(case):return query('/state', {'binding_ref': case['binding']['ref'], 'service_id': case['service_id']})
    def dispatch(projection, case, state, effect):
        missing = {'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [],
                   'issues': ['Not collected by the independent native adapter; exact native inventory is referenced separately']}
        observation = store.put({'version': 'r3-observation-v1', 'mode': 'observed',
            'observed_at': state['state']['observed_at'], 'expires_at': expiry,
            **{k: missing for k in ['nodes', 'instances', 'ue_sessions', 'service_bindings', 'policies', 'capacity']},
            'issues': ['Scoped native resource dispatch, not a complete general cluster observation']})
        resource = store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': None, 'observation_ref': observation['ref'],
            'impact_service_ids': [case['service_id']], 'evidence_refs': [state['inventory']['ref']],
            'resources': [{'resource_ref': case['binding']['content']['policy_resource_ref'], 'kind': 'native_policy',
                'base_state': state['state']['state'], 'state_ref': state['state']['ref'],
                'owner_service_ids': [case['service_id']], 'dependent_service_ids': [],
                'allowed_actions': ['create', 'update', 'read', 'probe'], 'rule_refs': rules,
                'evidence_refs': [state['inventory']['ref']]}]})
        boundary = store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'], 'purpose': 'capability',
            'deferred_steps': ['automatic_agent_planning', 'formal_two_gates', 'radio_sla'], 'allowed_requests': [projection],
            'resource_scope_ref': resource['ref'], 'impact_service_ids': [case['service_id']], 'expires_at': expiry,
            'evidence_refs': [basis['ref'], state['inventory']['ref']]})
        context = store.put({'version': 'r3-dispatch-context-v1', 'operation_id': projection['operation_id'],
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': projection['task_id'],
            'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', effect],
            'resource_scope_ref': resource['ref'], 'impact_service_ids': [case['service_id']], 'expires_at': expiry})
        return store.put({**projection, 'execution_context_ref': context['ref']})
    def request(case, label, minimum, maximum, mode='apply', latency=None, selected=True, kind='selector_aggregate'):
        state = snapshot(case)
        source = store.put({'version': 'r3-assure-test-targets-v1', 'basis_ref': basis['ref'],
            'bandwidth_targets': [{'direction': 'downlink', 'min_mbps': minimum, 'max_mbps': maximum}],
            'latency_target': latency, 'packet_loss_target': None})
        target_list = numeric_targets(source, '')
        projection = {'version': 'r3-assure-request-v1', 'task_id': config['run_id'] + '-' + case['slot'] + '-' + label,
            'operation_id': 'assure-live-' + config['run_id'], 'service_id': case['service_id'], 'mode': mode,
            'binding_ref': case['binding']['ref'], 'scope': {'kind': kind, 'session_refs': [case['session']['session_ref']],
                'flow_ids': None, 'selector_ref': state['selector']['ref']},
            'target_source': {'kind': 'controlled_test', 'ref': source['ref'], 'intent_key': None},
            'targets': [{'path': path, 'capability_id': 'native-dl-gbr' if target['kind'] == 'min_mbps'
                else 'native-dl-mbr' if target['kind'] == 'max_mbps' else None} for path, target in target_list.items()],
            'backend_ref': state['backend_ref'] if selected else None, 'backend': state['backend'] if selected else None,
            'profile_ref': profile['ref'] if selected else None,
            'profile': {k: profile[k] for k in sorted(PROFILE | {'mapping_contract_ref'})} if selected else None,
            'policy_base_state': state['state']['state'], 'expected_policy_refs': state['expected_policy_refs']}
        call = dispatch(projection, case, state, 'install_policy') if mode == 'apply' else store.put({**projection, 'execution_context_ref': None})
        receipt = query('/invoke', call);pairs.append({'request': call, 'response': receipt})
        save(root / (case['slot'] + '-' + label + '.json'), pairs[-1])
        return call, receipt

    def measure(case, label, parallel):
        state = snapshot(case);policy = store.get(state['expected_policy_refs'][0])
        policy_config = store.get(policy['configuration_ref'])['content']
        source = store.get(policy_config['target_source']['ref'])
        receiver = private_record(store, 'r3-assure-test-receiver-v1', {'service_id': case['service_id'],
            'binding_ref': case['binding']['ref'], 'session_ref': case['session']['session_ref'],
            'ue_deployment': case['deployment'], 'local_ip': case['session']['body']['PDUAddress'],
            'source_ipv4': '192.168.244.128', 'server_port': case['port'], 'parallel_streams': parallel,
            'business_association': 'All payload streams created by this exact controlled test process; no unrelated UE flows included'},
            [case['binding']['ref'], basis['ref']])
        method = private_record(store, 'r3-assure-received-payload-method-v1', {
            'tool': 'iperf3 TCP reverse JSON', 'source_sha256': basis['verification_source_sha256'],
            'aggregate': 'sum_received.bytes over sum_received.seconds; sender statistics never substitute',
            'receiver_ref': receiver['ref'], 'single_business_controlled_process': True})
        string = {'type': 'string', 'minLength': 1};optional = {'anyOf': [string, {'type': 'null'}]}
        date = {'type': 'string', 'format': 'date-time'}
        target_schema = object_schema({'document_ref': string, 'path': string})
        contract_schema = object_schema({'version': {'const': 'r3-measurement-contract-v1'}, 'ref': string,
            'metric': {'const': 'bandwidth'}, 'definition': object_schema({'direction': {'const': 'downlink'},
                'aggregation': {'const': 'business_aggregate'}, 'byte_basis': {'const': 'received_payload'},
                'receiver_refs': {'type': 'array', 'items': string, 'minItems': 1, 'uniqueItems': True}}),
            'method_ref': optional, 'criterion_rule_ref': optional})
        input_contract = store.put({'version': 'r3-message-contract-v1', 'message_version': 'r3-measurement-request-v1',
            'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **object_schema({
                'version': {'const': 'r3-measurement-request-v1'}, 'ref': string, 'task_id': string,
                'operation_id': optional, 'service_id': optional, 'execution_context_ref': optional,
                'subject_refs': {'type': 'array', 'items': string, 'minItems': 1, 'uniqueItems': True},
                'targets': {'type': 'array', 'items': target_schema}, 'contract_ref': string,
                'contract': contract_schema, 'window': object_schema({'start_at': date, 'end_at': date})})}})
        values = {'comparison': 'each_explicit_lower_le_received_payload_le_upper', 'rate_formula': 'bytes_times_8_over_seconds_over_1000000',
                  'target_source_ref': source['ref'], 'tolerance': 'none'}
        rule = store.put({'version': 'r3-controlled-rule-v1', 'kind': 'measurement', 'implementation_ref': profile['implementation_ref'],
            'input_contract_ref': input_contract['ref'], 'parameters_schema': object_schema({k: {'const': v} for k, v in values.items()}),
            'parameters': values, 'evidence_refs': [basis['ref']]})
        contract = store.put({'version': 'r3-measurement-contract-v1', 'metric': 'bandwidth',
            'definition': {'direction': 'downlink', 'aggregation': 'business_aggregate', 'byte_basis': 'received_payload', 'receiver_refs': [receiver['ref']]},
            'method_ref': method['ref'], 'criterion_rule_ref': rule['ref']})
        target_list = [{'document_ref': source['ref'], 'path': path} for path in numeric_targets(source, '')]
        start = now();planned = {'start_at': start, 'end_at': (datetime.fromisoformat(start) + timedelta(seconds=config['measurement_seconds'] + 25)).isoformat()}
        projection = {'version': 'r3-measurement-request-v1', 'task_id': config['run_id'] + '-' + case['slot'] + '-' + label + '-measure',
            'operation_id': 'assure-live-' + config['run_id'], 'service_id': case['service_id'],
            'subject_refs': [case['binding']['ref'], policy['ref'], receiver['ref']], 'targets': target_list,
            'contract_ref': contract['ref'], 'contract': contract, 'window': planned}
        call = dispatch(projection, case, state, 'probe_traffic')
        authorize_test_change(store, call, 'probe_traffic', case['binding']['content']['policy_resource_ref']);require_window(config['window'])
        data = json.loads(engine.backend.kube('-n', 'free5gc', 'exec', 'deploy/' + case['deployment'], '--',
            'iperf3', '-c', '192.168.244.128', '-p', str(case['port']), '-B', case['session']['body']['PDUAddress'],
            '-R', '-P', str(parallel), '-t', str(config['measurement_seconds']), '-b', '20M', '-J', '--connect-timeout', '3000',
            timeout=config['measurement_seconds'] + 25))
        end = now()
        if data.get('error') or data['start']['test_start']['omit'] != 0 or data['start']['test_start']['reverse'] != 1:
            raise RuntimeError('Actual receiver acquisition failed')
        receiver_sum = data['end']['sum_received'];streams = data['end']['streams']
        if receiver_sum['seconds'] <= 0 or receiver_sum['bytes'] <= 0 or len(streams) != parallel:
            raise ValueError('Missing complete receiver window or expected payload streams')
        if sum(s['receiver']['bytes'] for s in streams) != receiver_sum['bytes']:
            raise ValueError('Aggregate receiver bytes do not equal exactly the distinct actual payload streams')
        connections = data['start']['connected']
        if len(connections) != parallel or any(c['local_host'] != case['session']['body']['PDUAddress'] or c['remote_host'] != '192.168.244.128' for c in connections):
            raise ValueError('Actual payload transport does not match the qualified source/session selector')
        after = snapshot(case)
        if after['expected_policy_refs'] != state['expected_policy_refs']:raise ValueError('Policy changed during the measurement')
        mbps = receiver_sum['bytes'] * 8 / receiver_sum['seconds'] / 1000000
        evidence = private_record(store, 'r3-assure-receiver-measurement-evidence-v1', {
            'request_ref': call['ref'], 'receiver_ref': receiver['ref'], 'iperf': data,
            'actual_wall_window': {'start_at': start, 'end_at': end},
            'payload_window_seconds': receiver_sum['seconds'], 'received_payload_bytes': receiver_sum['bytes'],
            'before_inventory_ref': state['inventory']['ref'], 'after_inventory_ref': after['inventory']['ref'],
            'session_evidence_refs': [state['session_evidence_ref'], after['session_evidence_ref']]},
            [call['ref'], receiver['ref'], state['inventory']['ref'], after['inventory']['ref']])
        comparisons = []
        for target, value in zip(target_list, numeric_targets(source, '').values()):
            met = mbps >= value['value'] if value['kind'] == 'min_mbps' else mbps <= value['value']
            comparisons.append({'target': target, 'conclusion': 'met' if met else 'not_met',
                'reason': 'Exact received payload bytes divided by the actual iperf receiver interval; no added tolerance'})
        conclusion = 'met' if all(c['conclusion'] == 'met' for c in comparisons) else 'not_met'
        result = store.put({'version': 'r3-measurement-result-v1', 'request_ref': call['ref'], 'task_id': call['task_id'],
            'process_status': 'completed', 'conclusion': conclusion, 'actual_window': {'start_at': start, 'end_at': end},
            'metrics': [{'name': 'goodput_mbps', 'value': mbps, 'unit': 'Mbps', 'sample_count': parallel},
                        {'name': 'received_bytes', 'value': receiver_sum['bytes'], 'unit': 'bytes', 'sample_count': parallel}],
            'comparisons': comparisons, 'evidence_refs': [evidence['ref'], method['ref']], 'error': None, 'recorded_at': now()})
        report = {'request': call, 'response': result, 'received_mbps': mbps, 'parallel_streams': parallel}
        save(root / (case['slot'] + '-' + label + '-measurement.json'), report)
        return report

    try:
        require_window(config['window']);phase('preflight')
        initial = identities();before = engine.observe();engine.inventory(before)
        save(root / 'before.json', before);save(root / 'core-before.json', initial)
        if not all(c[2] for p in initial.values() for c in p['containers']):raise ValueError('A core/access container is not ready')
        sessions = engine.backend.discover(before)['sessions']
        for index, (slot, ue, supi, port) in enumerate([('ue1', 'ueransim-ue', 'imsi-208930000000001', 31601),
                ('ue2', 'cnf-a-ue2', 'imsi-208930000000002', 31602)]):
            matching = [s for s in sessions if s['body']['Supi'] == supi]
            if len(matching) != 1:raise ValueError('Current active SMF PDU lifetime is missing/ambiguous')
            session = matching[0]
            addresses = json.loads(engine.backend.kube('-n', 'free5gc', 'exec', 'deploy/' + ue, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))
            if addresses[0]['addr_info'][0]['local'] != session['body']['PDUAddress']:raise ValueError('UE tunnel and exact SMF context disagree')
            service = 'assure-live-' + config['run_id'] + '-' + slot
            binding = query('/binding', {'service_id': service, 'sm_context_urn': session['sm_context_urn'], 'basis_ref': basis['ref']})
            case = {'slot': slot, 'deployment': ue, 'port': port, 'session': session, 'service_id': service,
                    'binding': binding, 'minimum': config['minimum_mbps'][index]};cases.append(case)
            phase('assess_and_install_' + slot)
            _, assessed = request(case, 'assess', case['minimum'], config['maximum_mbps'], mode='assess')
            if assessed['status'] != 'completed' or assessed['change_state'] != 'none':raise ValueError('Read-only assess failed')
            call, receipt = request(case, 'install', case['minimum'], config['maximum_mbps'])
            if receipt['status'] != 'completed' or receipt['change_state'] != 'changed':raise ValueError('Formal apply did not complete: ' + json.dumps(receipt))
            if query('/invoke', call) != receipt:raise ValueError('Repeated apply changed its immutable original receipt')
            _, assessed = request(case, 'query', case['minimum'], config['maximum_mbps'], mode='assess')
            if len(assessed['result']['policies']) != 1 or assessed['result']['policies'][0]['state'] != 'installed':raise ValueError('Formal assess did not observe installed policy')
        phase('dual_ue_received_payload')
        with ThreadPoolExecutor(max_workers=2) as pool:measurements.extend(pool.map(lambda c: measure(c, 'reserved', 1), cases))
        if any(m['response']['conclusion'] != 'met' for m in measurements):raise ValueError('Explicit reserved/maximum targets were not all met')
        phase('maximum_only_updates')
        for case in cases:
            _, receipt = request(case, 'maximum-only-update', None, config['cap_only_mbps'])
            if receipt['status'] != 'completed':raise ValueError('Formal maximum-only update did not complete: ' + json.dumps(receipt))
            mapping = store.get(receipt['result']['policies'][0]['configuration_ref'])['content']['rates']
            if mapping['requested_minimum_kbps'] is not None or mapping['gbr_kbps'] != config['cap_only_mbps'] * 1000:
                raise ValueError('Maximum-only mapping hid or invented a target/reservation')
        with ThreadPoolExecutor(max_workers=2) as pool:
            measurements.extend(pool.map(lambda c: measure(c, 'maximum-only', 2 if c['slot'] == 'ue1' else 1), cases))
        phase('minimum_only_multi_stream')
        _, receipt = request(cases[0], 'minimum-only-update', config['min_only_mbps'], None)
        if receipt['status'] != 'completed':raise ValueError('Formal minimum-only update failed: ' + json.dumps(receipt))
        measurements.append(measure(cases[0], 'minimum-only-two-streams', 2))
        phase('unsupported_and_unselected_assessment')
        for label, mode, extra in [('unsupported-apply', 'apply', {'latency': {'limit_ms': 20, 'measurement': 'rtt', 'statistic': 'p95', 'path_ref': None}}),
                                   ('unselected-assess', 'assess', {'selected': False}),
                                   ('business-scope-assess', 'assess', {'kind': 'business_aggregate'})]:
            # 20 ms is an explicit negative-test input only, never a user SLA or supported delay claim.
            _, receipt = request(cases[0], label, config['min_only_mbps'], None, mode=mode, **extra)
            expected_status = 'not_executed' if mode == 'apply' else 'completed'
            if receipt['status'] != expected_status or receipt['change_state'] != 'none':raise ValueError('Unsupported/missing candidate was not handled without change')
        if any(m['response']['conclusion'] != 'met' for m in measurements):raise ValueError('Some explicit measured target was not met')
    except Exception as error:  # noqa: BLE001 -- retain every unexpected experiment fault before owned cleanup
        errors.append({'code': type(error).__name__, 'message': str(error), 'traceback': traceback.format_exc()})
    finally:
        phase('owned_policy_cleanup')
        for case in reversed(cases):
            try:
                head = engine.head(case['binding']['ref'])
                if head:
                    private = store.get(head[1])['content']
                    withdrawal = store.put({'version': 'r3-native-assure-withdraw-request-v1', 'task_id': config['run_id'] + '-withdraw-' + case['slot'],
                        'binding_ref': case['binding']['ref'], 'policy_ref': head[0], 'service_id': case['service_id'],
                        'backend_ref': engine.backend_ref, 'generation_ref': engine.generation_ref, 'owner_ref': private['owner_ref'],
                        'window': config['window'], 'rule_refs': rules})
                    response = query('/withdraw', withdrawal)
                    if query('/withdraw', withdrawal) != response:raise ValueError('Repeated withdrawal changed its original receipt')
                    cleanup.append(response)
            except Exception as error:errors.append({'phase': 'public_withdraw', 'code': type(error).__name__, 'message': str(error), 'traceback': traceback.format_exc()})  # noqa: BLE001
        with closing(store.connect()) as db:
            remaining = db.execute("SELECT attempt_ref FROM native_attempts WHERE stage IN ('posted','installed')").fetchall()
        for (ref,) in remaining:
            try:cleanup.append(engine.backend.withdraw_attempt(ref, config['window']))
            except Exception as error:errors.append({'phase': 'owned_attempt_recovery', 'attempt_ref': ref, 'message': str(error)})  # noqa: BLE001
        for case in cases:
            try:cleanup.append(query('/release-binding', {'binding_ref': case['binding']['ref'], 'service_id': case['service_id'], 'window': config['window']}))
            except Exception as error:errors.append({'phase': 'binding_release', 'message': str(error)})  # noqa: BLE001
    try:
        final = identities();after = engine.observe();engine.inventory(after);health = query('/healthz')
        with closing(store.connect()) as db:
            remaining = db.execute("SELECT attempt_ref,stage FROM native_attempts WHERE stage NOT IN ('withdrawn','rejected')").fetchall()
            heads = db.execute('SELECT * FROM assure_heads').fetchall();bindings = db.execute('SELECT * FROM assure_bindings').fetchall()
        canonical = lambda rows: sorted(rows, key=lambda c: c['class_id'])
        restored = canonical(before['classes']) == canonical(after['classes']) and not remaining and not heads and not bindings
        preserved = initial == final
        save(root / 'after.json', after);save(root / 'health-final.json', health)
    except Exception as error:  # noqa: BLE001 -- preserve an inconclusive final state without inventing restoration
        restored, preserved, remaining, heads, bindings = False, False, [], [], []
        errors.append({'phase': 'final_state', 'message': str(error), 'traceback': traceback.format_exc()})
    summary = {'version': 'r3-assure-function-verification-v1', 'passed': not errors and restored and preserved and len(measurements) == 5,
        'run_id': config['run_id'], 'basis_ref': basis['ref'], 'source_profile_ref': profile['ref'],
        'core_identity_unchanged': preserved, 'native_class_baseline_restored': restored, 'remaining_attempts': remaining,
        'remaining_heads': heads, 'remaining_bindings': bindings, 'function_pairs': len(pairs),
        'measurements': [{'ref': m['response']['ref'], 'received_mbps': m['received_mbps'],
            'parallel_streams': m['parallel_streams'], 'conclusion': m['response']['conclusion']} for m in measurements],
        'cleanup': cleanup, 'errors': errors, 'formal_two_gates_evaluated': False, 'user_sla_verified': False,
        'recorded_at': now()}
    save(root / 'summary.json', summary)
    with closing(store.connect()) as source, closing(sqlite3.connect(root / 'records.sqlite')) as target:source.backup(target)
    save(root / 'descriptor.json', descriptor);save(root / 'profile.json', profile)
    with zipfile.ZipFile(root / 'evidence.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob('*')):
            if path.is_file() and path.name not in ('evidence.zip', 'stdout.log', 'stderr.log'):archive.write(path, str(path.relative_to(root)))
        for blob in sorted((store.root / 'blobs').glob('*')):archive.write(blob, 'blobs/' + blob.name)
    save(root / 'terminal.json', {'passed': summary['passed'], 'errors': [e['message'] for e in errors],
        'native_class_baseline_restored': restored, 'archive': {'path': str(root / 'evidence.zip'),
        'sha256': hashlib.sha256((root / 'evidence.zip').read_bytes()).hexdigest(), 'bytes': (root / 'evidence.zip').stat().st_size}})


REMOTE = r'''
import base64,hashlib,json,os,pathlib,subprocess,sys
v=payload;os.umask(0o077)
root=pathlib.Path.home()/'.work/r3-functions/assure/validation'/v['run_id']
if v['action']=='start':
 root.mkdir(parents=True,exist_ok=False)
 raw=base64.b64decode(v['source'],validate=True)
 with (root/'verify.py').open('xb') as f:f.write(raw)
 with (root/'input.json').open('x') as f:json.dump({**v['configuration'],'run_id':v['run_id'],'root':str(root)},f,indent=2)
 with (root/'stdout.log').open('xb') as out,(root/'stderr.log').open('xb') as err:
  p=subprocess.Popen([sys.executable,str(root/'verify.py'),'--worker',str(root/'input.json')],stdin=subprocess.DEVNULL,
    stdout=out,stderr=err,start_new_session=True,close_fds=True,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
 ticks=pathlib.Path('/proc',str(p.pid),'stat').read_text().rsplit(')',1)[1].split()[19]
 handle={'pid':p.pid,'start_ticks':ticks,'root':str(root),'run_id':v['run_id'],'source_sha256':hashlib.sha256(raw).hexdigest()}
 with (root/'handle.json').open('x') as f:json.dump(handle,f)
 print(json.dumps(handle))
else:
 handle=json.loads((root/'handle.json').read_text())
 if (root/'terminal.json').exists():result={'state':'terminal',**handle,**json.loads((root/'terminal.json').read_text())}
 else:
  path=pathlib.Path('/proc',str(handle['pid']),'stat');stat=path.read_text().rsplit(')',1)[1].split() if path.exists() else None
  result={'state':'running' if stat and stat[19]==handle['start_ticks'] and stat[0]!='Z' else 'unknown',
     'same_live_process':bool(stat and stat[19]==handle['start_ticks'] and stat[0]!='Z'),
     'process_state':stat[0] if stat and stat[19]==handle['start_ticks'] else None,**handle}
  if (root/'phase.json').exists():result['phase']=json.loads((root/'phase.json').read_text())
 result['stderr_tail']=(root/'stderr.log').read_text()[-3500:]
 print(json.dumps(result))
'''


def rpc(payload):
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
        '-o', 'ServerAliveCountMax=2', 'free5gc-vm-1', 'python3', '-'], input='payload=' + repr(payload) + '\n' + REMOTE,
        text=True, encoding='utf-8', capture_output=True, timeout=45, check=False,
        **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if result.returncode:raise RuntimeError('Reconcile the same assurance validation run: ' + result.stderr[-3500:])
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__);parser.add_argument('--worker', type=Path)
    parser.add_argument('--action', choices=['start', 'status']);parser.add_argument('--run-id')
    parser.add_argument('--deployment', type=Path);parser.add_argument('--minimum-mbps', type=float, nargs=2)
    parser.add_argument('--maximum-mbps', type=float);parser.add_argument('--cap-only-mbps', type=float)
    parser.add_argument('--min-only-mbps', type=float);parser.add_argument('--measurement-seconds', type=int)
    parser.add_argument('--window-seconds', type=int);parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    if args.worker:worker(args.worker);return
    if not args.action or not args.out or args.out.exists():raise ValueError('Use an action and a new output')
    run_id = args.run_id or uuid4().hex
    if not re.fullmatch('[a-f0-9]{32}', run_id):raise ValueError('Use an exact unique validation identity')
    if args.action == 'status':
        result = rpc({'action': 'status', 'run_id': run_id});save(args.out, result);print(json.dumps(result));return
    if not args.deployment or not args.minimum_mbps or not args.maximum_mbps or not args.cap_only_mbps or not args.min_only_mbps:
        raise ValueError('All experimental rates and deployment must be supplied explicitly')
    if not args.measurement_seconds or not 5 <= args.measurement_seconds <= 30 or not args.window_seconds or not 120 <= args.window_seconds <= 540:
        raise ValueError('Supply explicit bounded acquisition and total window seconds')
    config = {k: getattr(args, k) for k in ['minimum_mbps', 'maximum_mbps', 'cap_only_mbps', 'min_only_mbps', 'measurement_seconds', 'window_seconds']}
    config.update(deployment=json.loads(args.deployment.read_text()))
    handle = rpc({'action': 'start', 'run_id': run_id, 'source': base64.b64encode(Path(__file__).read_bytes()).decode(), 'configuration': config})
    save(args.out.with_name(args.out.stem + '-handle.json'), handle)
    deadline = time.monotonic() + args.window_seconds
    while True:
        result = rpc({'action': 'status', 'run_id': run_id})
        if result['state'] == 'terminal':break
        if result['state'] == 'unknown' or time.monotonic() > deadline:
            raise RuntimeError('Reconcile this exact run; the remote worker retains its own window until it exits')
        time.sleep(2)
    save(args.out, result)
    print(json.dumps(result))
    if not result['passed']:raise SystemExit(1)


if __name__ == '__main__':main()
