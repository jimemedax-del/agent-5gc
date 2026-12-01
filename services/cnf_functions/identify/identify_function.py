"""R3 identify request/result adapter over real, immutable PCAP captures."""
import hashlib
from services.cnf_functions.common.function_instance import check_profile, exact, instant, now, strings, validate_request
from services.cnf_functions.common.http_traffic_candidate import MAX_SAMPLE_BYTES, classify_http_payload
from services.cnf_functions.common.traffic_capture import MAX_CAPTURE_BYTES, decode_capture, http_bodies, timestamp
from services.cnf_functions.identify.traffic_association import apply_associations, check_read_context


class IdentifyFunction:
    @staticmethod
    def validate(request):
        validate_request(request, 'identify', {'scope', 'traffic_refs', 'profile_ref', 'profile'})
        exact(request['scope'], {'mode', 'flow_ids'})
        if request['scope']['mode'] not in ('known_flows', 'samples'):
            raise ValueError('Unsupported identification scope')
        strings(request['scope']['flow_ids'], nonempty=request['scope']['mode'] == 'known_flows')
        if request['scope']['mode'] == 'samples' and request['scope']['flow_ids']:
            raise ValueError('Sample mode does not supply invented flow identities')
        strings(request['traffic_refs'], nonempty=True)
        if not isinstance(request['profile_ref'], str) or not request['profile_ref']:
            raise ValueError('Missing selected profile reference')

    @staticmethod
    def execute(request, store, implementation_ref):
        profile = check_profile(store, request, 'identify', ['lifetime_profile_ref'])
        if profile['implementation_ref'] != implementation_ref:
            raise ValueError('This instance does not implement the selected profile')
        configuration = store.get(profile['configuration_ref'], 'r3-pcap-identification-config-v1')
        exact(configuration, {'version', 'ref', 'schema', 'content', 'evidence_refs'})
        configuration = configuration['content']
        exact(configuration, {'engine', 'max_capture_bytes', 'max_sample_bytes'})
        if configuration['engine'] != 'http-content-structure-v1' or configuration['max_capture_bytes'] != MAX_CAPTURE_BYTES or configuration['max_sample_bytes'] != MAX_SAMPLE_BYTES:
            raise ValueError('Unknown or changed identifier configuration')
        lifetime = store.get(profile['lifetime_profile_ref'], 'r3-capture-lifetime-profile-v1')['content']
        if lifetime.get('identity') != 'capture_point_and_capture_hash_and_opening_syn' or lifetime.get('cross_capture_continuity') is not False:
            raise ValueError('Unregistered flow lifetime rule')
        check_read_context(store, request)
        records, unresolved, evidence_refs = {}, [], []
        for sample_ref in request['traffic_refs']:
            sample_flows, flow_analyses = {}, {}
            sample = store.get(sample_ref, 'r3-pcap-traffic-sample-v1')
            exact(sample, {'version', 'ref', 'blob_ref', 'point_ref', 'window_start', 'window_end', 'evidence_refs'})
            strings(sample['evidence_refs'], nonempty=True)
            for ref in sample['evidence_refs']:
                store.get(ref)
            point = store.get(sample['point_ref'], 'r3-capture-point-v1')
            data = store.read_blob(sample['blob_ref'], MAX_CAPTURE_BYTES)
            decoded = decode_capture(data, sample['point_ref'])
            begin, end = instant(sample['window_start']), instant(sample['window_end'])
            observed_at = now()
            if end < begin or end > instant(observed_at):
                raise ValueError('Capture window is reversed or lies in the future')
            if decoded['start_at'] is not None and not (begin <= instant(decoded['start_at']) <= instant(decoded['end_at']) <= end):
                raise ValueError('Captured packet times lie outside the recorded collection window')
            for connection in decoded['connections']:
                analyses = []
                for direction, (stream, gap) in connection['streams'].items():
                    for body, framing in http_bodies(stream):
                        result = classify_http_payload(body[:MAX_SAMPLE_BYTES], len(body))
                        analyses.append({'direction': list(direction), 'framing': framing,
                            'stream_gap': gap, 'classification': result,
                            'body_sha256': hashlib.sha256(body).hexdigest(),
                            'body_complete': not gap and framing in ('content_length', 'chunked')})
                categories = {a['classification']['category'] for a in analyses}
                detected = next(iter(categories)) if len(categories) == 1 else 'unknown'
                evidence = store.put({'version': 'r3-identification-evidence-v1',
                    'sample_ref': sample_ref, 'flow_id': connection['flow_id'],
                    'capture_sha256': decoded['sha256'], 'analyses': analyses,
                    'reason': 'consistent_observed_content' if len(categories) == 1 else
                              'mixed_content' if categories else 'no_supported_content_observed',
                    'prefix_bounded': connection['truncated_prefix'],
                    'business_identity_inferred': False, 'recorded_at': observed_at})
                evidence_refs.append(evidence['ref'])
                classification = store.put({'flow_id': connection['flow_id'], 'process_status': 'completed',
                    'request_ref': request['ref'], 'detected_type': detected,
                    'evidence_ref': evidence['ref'], 'classified_at': observed_at, 'recorded_at': observed_at,
                    'classifier_ref': implementation_ref, 'configuration_ref': profile['configuration_ref'], 'error': None})
                protocol, src, dst, sport, dport = connection['tuple']
                flow = {'flow_id': connection['flow_id'], 'session_refs': None, 'service_ids': None,
                    'capture': {'point_ref': sample['point_ref'], 'point': {
                        k: point[k] for k in ['cluster_ref', 'node_binding', 'path_stage']},
                        'window_start': sample['window_start'], 'window_end': sample['window_end']},
                    'transport_tuple': {'protocol': protocol, 'src_ip': src, 'dst_ip': dst,
                                        'src_port': sport, 'dst_port': dport},
                    'lifetime_profile_ref': profile['lifetime_profile_ref'],
                    'first_seen_at': timestamp(connection['first']), 'last_seen_at': timestamp(connection['last']),
                    'observed_at': observed_at, 'evidence_refs': [sample_ref, evidence['ref']],
                    'classifications': [classification]}
                sample_flows[flow['flow_id']] = flow
                flow_analyses[flow['flow_id']] = analyses
            unresolved.extend(apply_associations(store, sample, sample_flows, flow_analyses))
            for flow in sample_flows.values():
                if flow['flow_id'] in records:
                    records[flow['flow_id']]['classifications'].extend(flow['classifications'])
                    records[flow['flow_id']]['evidence_refs'] = list(dict.fromkeys(
                        records[flow['flow_id']]['evidence_refs'] + flow['evidence_refs']))
                else:
                    records[flow['flow_id']] = flow
            if decoded['unresolved']:
                item = store.put({'version': 'r3-unresolved-capture-evidence-v1', 'sample_ref': sample_ref,
                                  'observations': decoded['unresolved'], 'recorded_at': observed_at})
                evidence_refs.append(item['ref'])
                unresolved.append({'sample_ref': sample_ref, 'reason': 'some_tcp_lifetimes_unresolved', 'evidence_ref': item['ref']})
            if not decoded['connections'] and not decoded['unresolved']:
                item = store.put({'version': 'r3-empty-capture-evidence-v1', 'sample_ref': sample_ref,
                                  'reason': 'no_supported_ipv4_tcp_connection', 'recorded_at': observed_at})
                evidence_refs.append(item['ref'])
                unresolved.append({'sample_ref': sample_ref, 'reason': 'no_supported_tcp_flow_observed', 'evidence_ref': item['ref']})
        missing = []
        if request['scope']['mode'] == 'known_flows':
            wanted = request['scope']['flow_ids']
            missing = [{'flow_id': flow, 'reason': 'requested_lifetime_not_observed_in_supplied_captures',
                        'evidence_ref': store.put({'version': 'r3-unresolved-flow-evidence-v1',
                            'request_ref': request['ref'], 'flow_id': flow, 'traffic_refs': request['traffic_refs']})['ref']}
                       for flow in wanted if flow not in records]
            records = {flow: records[flow] for flow in wanted if flow in records}
        evidence_refs.extend(v['evidence_ref'] for v in missing)
        return {'profile_ref': request['profile_ref'], 'flow_records': records,
                'unresolved_samples': unresolved, 'unresolved_flows': missing}, list(dict.fromkeys(evidence_refs))
