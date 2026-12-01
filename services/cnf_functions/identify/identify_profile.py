"""Register the actual identifier implementation and its controlled profile."""
from services.cnf_functions.common.sources import source_hashes

from services.cnf_functions.common.function_instance import COMMON, PROFILE
from services.cnf_functions.common.traffic_capture import MAX_CAPTURE_BYTES
from services.cnf_functions.common.traffic_capture import reference
from services.cnf_functions.common.http_traffic_candidate import MAX_SAMPLE_BYTES


def object_schema(properties, *, required=None):
    return {'type': 'object', 'properties': properties,
            'required': list(properties) if required is None else required, 'additionalProperties': False}


def register(store):
    def private(version, content):
        return store.put({'version': version, 'schema': object_schema({
            key: {'const': value} for key, value in content.items()}),
            'content': content, 'evidence_refs': []})
    files = ['http_traffic_candidate.py', 'traffic_capture.py', 'function_instance.py',
             'identify_function.py', 'identify_profile.py', 'identify_instance.py', 'traffic_association.py']
    implementation = private('r3-identifier-implementation-v1', {
        'engine': 'http-content-structure-v1',
        'source_sha256': source_hashes(__file__, files),
        'protocols': ['IPv4/TCP', 'HTTP/1'], 'payload_types': ['MP4 with video handler', 'ZIP archive'],
        'limitations': ['No encrypted-content inference', 'No volume-based large-transfer classification',
                       'Connection lifetime only within the supplied capture and observed opening SYN',
                       'Business association requires matching client, capture and predeclared plan evidence',
                       'PDU-session lifecycle continuity is not inferred from an address or Pod']})
    config = private('r3-pcap-identification-config-v1', {
        'engine': 'http-content-structure-v1', 'max_capture_bytes': MAX_CAPTURE_BYTES,
        'max_sample_bytes': MAX_SAMPLE_BYTES})
    lifetime = private('r3-capture-lifetime-profile-v1', {
        'identity': 'capture_point_and_capture_hash_and_opening_syn', 'cross_capture_continuity': False})
    string = {'type': 'string', 'minLength': 1}
    nullable = {'anyOf': [string, {'type': 'null'}]}
    array = {'type': 'array', 'items': string, 'uniqueItems': True}
    projection = object_schema({key: string for key in sorted(PROFILE | {'lifetime_profile_ref'})})
    request = object_schema({
        **{key: nullable if key in ('operation_id', 'service_id', 'execution_context_ref') else string for key in sorted(COMMON)},
        'scope': object_schema({'mode': {'enum': ['known_flows', 'samples']}, 'flow_ids': array}),
        'traffic_refs': {**array, 'minItems': 1}, 'profile_ref': string, 'profile': projection})
    request['properties']['version'] = {'const': 'r3-identify-request-v1'}
    date = {'type': 'string', 'format': 'date-time'}
    optional_array = {'anyOf': [array, {'type': 'null'}]}
    node = {'anyOf': [object_schema({'name': string, 'uid': string}), {'type': 'null'}]}
    point = object_schema({'cluster_ref': nullable, 'node_binding': node, 'path_stage': nullable})
    capture = object_schema({'point_ref': string, 'point': point, 'window_start': date, 'window_end': date})
    transport = object_schema({'protocol': {'enum': ['TCP', 'UDP']}, 'src_ip': string, 'dst_ip': string,
        'src_port': {'type': 'integer', 'minimum': 0, 'maximum': 65535},
        'dst_port': {'type': 'integer', 'minimum': 0, 'maximum': 65535}})
    classification = object_schema({'ref': string, 'flow_id': string,
        'process_status': {'enum': ['completed', 'failed']}, 'request_ref': string,
        'detected_type': {'enum': ['video', 'file_transfer', 'large_transfer', 'unknown', None]},
        'evidence_ref': string, 'classified_at': {'anyOf': [date, {'type': 'null'}]},
        'recorded_at': date, 'classifier_ref': string, 'configuration_ref': string,
        'error': {'anyOf': [object_schema({'code': string, 'message': string}), {'type': 'null'}]}})
    flow = object_schema({'flow_id': string, 'session_refs': optional_array, 'service_ids': optional_array,
        'capture': capture, 'transport_tuple': {'anyOf': [transport, {'type': 'null'}]},
        'lifetime_profile_ref': string, 'first_seen_at': date, 'last_seen_at': date, 'observed_at': date,
        'evidence_refs': {**array, 'minItems': 1},
        'classifications': {'type': 'array', 'items': classification}})
    result = object_schema({'profile_ref': string,
        'flow_records': {'type': 'object', 'additionalProperties': flow},
        'unresolved_samples': {'type': 'array', 'items': object_schema({
            'sample_ref': string, 'reason': string, 'evidence_ref': string})},
        'unresolved_flows': {'type': 'array', 'items': object_schema({
            'flow_id': string, 'reason': string, 'evidence_ref': string})}})
    response = object_schema({
        'version': {'const': 'r3-identify-result-v1'}, 'ref': string, 'request_ref': string,
        'task_id': string, 'operation_id': nullable, 'service_id': nullable,
        'status': {'enum': ['not_executed', 'completed', 'failed', 'unknown']},
        'change_state': {'enum': ['none', 'changed', 'unknown']},
        'result': {'anyOf': [result, {'type': 'null'}]},
        'error': {'anyOf': [object_schema({'code': string, 'message': string}), {'type': 'null'}]},
        'recorded_at': {'type': 'string', 'format': 'date-time'}, 'evidence_refs': {**array, 'minItems': 1}})
    def contract(schema, message):
        schema = {'$schema': 'https://json-schema.org/draft/2020-12/schema', **schema}
        return store.put({'version': 'r3-message-contract-v1', 'message_version': message, 'schema': schema})['ref']
    input_ref = contract(request, 'r3-identify-request-v1')
    output_ref = contract(response, 'r3-identify-result-v1')
    profile_name = 'r3:identify-profile:' + reference({'implementation_ref': implementation['ref'],
        'configuration_ref': config['ref'], 'input_contract_ref': input_ref,
        'output_contract_ref': output_ref, 'lifetime_profile_ref': lifetime['ref']}).split(':')[1]
    selector = store.put({'version': 'r3-profile-selector-contract-v1',
        'profile_schema': object_schema({'profile_ref': {'const': profile_name}}),
        'allowed_profile_refs': [profile_name]})
    scope = {'protocols': ['IPv4/TCP', 'HTTP/1'], 'payload_types': ['video', 'file_transfer', 'unknown'],
             'flow_identity': 'opening_syn_within_capture', 'business_association': 'verified_client_and_capture_evidence'}
    capability = store.put({'version': 'r3-capability-contract-v1',
        'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
        'configuration_contract_ref': selector['ref'],
        'scope_schema': object_schema({k: {'const': v} for k, v in scope.items()}),
        'scope': scope, 'preconditions': [], 'verification_refs': []})
    profile = store.bind(profile_name, {'version': 'r3-function-profile-v1', 'kind': 'identify',
        'implementation_ref': implementation['ref'], 'configuration_ref': config['ref'],
        'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
        'configuration_contract_ref': selector['ref'], 'capability_contract_ref': capability['ref'],
        'lifetime_profile_ref': lifetime['ref']})
    return profile
