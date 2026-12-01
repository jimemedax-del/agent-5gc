"""Exact source coverage and parameter mapping for assurance, without defaults."""
import math
from decimal import Decimal

from services.cnf_functions.common.function_instance import exact


def selected_source(store, target_source, service_id):
    record = store.get(target_source['ref'])
    kind = target_source['kind'];key = target_source['intent_key']
    if kind == 'controlled_test':
        if key is not None:
            raise ValueError('Controlled targets do not have a proposal intent key')
        exact(record, {'version', 'ref', 'basis_ref', 'bandwidth_targets', 'latency_target', 'packet_loss_target'})
        if record['version'] != 'r3-assure-test-targets-v1':raise ValueError('Unknown controlled assurance target record')
        return record, record, ''
    if kind == 'business_intent':
        if key is not None or record.get('kind') != 'intent_snapshot':
            raise ValueError('Business target source must be its exact accepted snapshot')
        intent = record['intent']
        if service_id is not None and intent['service_id'] != service_id:
            raise ValueError('Accepted target snapshot belongs to another business')
        return record, intent, '/intent'
    if kind == 'proposal_intent':
        if not isinstance(key, str) or not key or record.get('version') != 'r3-normalized-proposal-v1':
            raise ValueError('Candidate targets require the exact normalized proposal and intent key')
        selected = [(index, entry) for index, entry in enumerate(record['requests']) if entry['intent_key'] == key]
        if len(selected) != 1:raise ValueError('Proposal intent key is missing or ambiguous')
        index, entry = selected[0]
        if service_id is not None and entry['request']['service_id'] != service_id:
            raise ValueError('Candidate target source belongs to another business')
        return record, entry['request'], '/requests/' + str(index) + '/request'
    raise ValueError('Unknown assurance target source kind')


def numeric_targets(intent, prefix):
    result = {}
    for index, target in enumerate(intent['bandwidth_targets']):
        exact(target, {'direction', 'min_mbps', 'max_mbps'})
        if target['direction'] not in (None, 'downlink', 'uplink'):
            raise ValueError('Invalid bandwidth direction')
        if target['min_mbps'] is None and target['max_mbps'] is None:raise ValueError('Empty bandwidth target')
        for name in ('min_mbps', 'max_mbps'):
            value = target[name]
            if value is None:continue
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError('Bandwidth targets must be explicit positive finite numbers')
            path = prefix + '/bandwidth_targets/' + str(index) + '/' + name
            result[path] = {'kind': name, 'direction': target['direction'], 'value': value}
        if target['min_mbps'] is not None and target['max_mbps'] is not None and target['min_mbps'] > target['max_mbps']:
            raise ValueError('The bandwidth lower bound exceeds its upper bound')
    for name, field in [('latency_target', 'limit_ms'), ('packet_loss_target', 'limit_percent')]:
        target = intent[name]
        if target is None:continue
        exact(target, {'limit_ms', 'measurement', 'statistic', 'path_ref'} if name == 'latency_target'
              else {'limit_percent', 'direction', 'path_ref'})
        if name == 'latency_target':
            if target['measurement'] not in (None, 'one_way', 'rtt', 'request_response') or target['statistic'] not in (None, 'mean', 'p95', 'p99', 'max'):
                raise ValueError('Invalid delay measurement/statistic')
        elif target['direction'] not in (None, 'uplink', 'downlink'):
            raise ValueError('Invalid loss direction')
        if target['path_ref'] is not None and (not isinstance(target['path_ref'], str) or not target['path_ref']):
            raise ValueError('Invalid target path reference')
        if target[field] is None:continue
        value = target[field]
        if type(value) not in (int, float) or not math.isfinite(value) or (value <= 0 if name == 'latency_target' else not 0 <= value <= 100):
            raise ValueError('Invalid explicit delay/loss target')
        result[prefix + '/' + name + '/' + field] = {'kind': name, 'direction': target.get('direction'), 'value': value}
    return result


def whole_kbps(value):
    amount = Decimal(str(value)) * 1000
    if amount != int(amount):raise ValueError('The native mapping requires exact whole kilobits/s; no rounding is applied')
    return int(amount)


def native_rates(targets, capacity_kbps):
    if type(capacity_kbps) is not int or capacity_kbps <= 0:
        raise ValueError('Native capacity must be observed as positive whole kbps')
    if any(t['kind'] not in ('min_mbps', 'max_mbps') for t in targets.values()):
        raise ValueError('This native mapping cannot partially apply non-bandwidth goals')
    bandwidth = [t for t in targets.values() if t['kind'] in ('min_mbps', 'max_mbps')]
    if not bandwidth or any(t['direction'] != 'downlink' for t in bandwidth):
        raise ValueError('This native profile requires explicit downlink targets')
    lows = [whole_kbps(t['value']) for t in bandwidth if t['kind'] == 'min_mbps']
    highs = [whole_kbps(t['value']) for t in bandwidth if t['kind'] == 'max_mbps']
    lower = max(lows) if lows else None
    ceiling = min([capacity_kbps, *highs])
    if lower is not None and lower > ceiling:raise ValueError('Requested minimum exceeds the complete native ceiling')
    # This deployed PCF does not retain zero GBR. A maximum-only implementation
    # therefore allocates its effective ceiling, without adding a user minimum.
    reservation = lower if lower is not None else ceiling
    return {'gbr_kbps': reservation, 'mbr_kbps': ceiling,
        'allocation_origin': 'explicit_minimum_target' if lower is not None else 'max_only_backend_requirement',
        'requested_minimum_kbps': lower, 'requested_maximum_kbps': min(highs) if highs else None}
