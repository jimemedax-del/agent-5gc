"""Closed R3 steering message schemas and the two supported content profiles."""
from services.cnf_functions.common.sources import source_hashes

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import COMMON, PROFILE
from services.cnf_functions.common.function_json import object_schema
from services.cnf_functions.common.traffic_capture import reference


def register(store, max_body_bytes):
    files = ['http_traffic_candidate.py', 'function_instance.py', 'function_mutations.py',
             'function_host.py', 'traffic_capture.py', 'function_json.py', 'http_steering.py',
             'steer_function.py', 'steer_profile.py', 'steer_instance.py']
    implementation = private_record(store, 'r3-http-steer-implementation-v1', {
        'engine': 'business-and-content-gated-http-v1',
        'source_sha256': source_hashes(__file__, files),
        'limitations': ['HTTP/1 POST payloads only', 'Changes affect newly accepted requests',
                       'Existing TCP connections and PDU-session matchers are not migrated',
                       'Independent controlled-test dispatch; automatic Agent planning is deferred']})
    string = {'type': 'string', 'minLength': 1}
    null = {'type': 'null'}
    optional = {'anyOf': [string, null]}
    array = {'type': 'array', 'items': string, 'uniqueItems': True}
    optional_array = {'anyOf': [array, null]}
    date = {'type': 'string', 'format': 'date-time'}
    runtime = {'anyOf': [object_schema({'type': {'const': 'host_worker'}, 'host_ref': string,
                            'worker_ref': string, 'release_ref': string}),
        object_schema({'type': {'const': 'kubernetes'}, 'api_version': string, 'kind': string,
                       'name': string, 'uid': string, 'namespace': optional})]}
    endpoint = object_schema({'instance_id': optional, 'location': optional, 'protocol': optional,
        'address': optional, 'port': {'anyOf': [{'type': 'integer', 'minimum': 1, 'maximum': 65535}, null]},
        'runtime_bindings': {'anyOf': [{'type': 'array', 'items': runtime}, null]},
        'state': {'enum': ['ready', 'not_ready', 'unknown']}, 'observed_at': {'anyOf': [date, null]},
        'evidence_refs': array})
    selector = object_schema({'mode': {'enum': ['known_flows', 'classification_rule']},
        'service_id': string, 'binding_ref': string, 'session_refs': optional_array,
        'flow_ids': array, 'backend_ref': string, 'generation_ref': string})
    request = object_schema({
        **{k: optional if k in ('operation_id', 'service_id', 'execution_context_ref') else string for k in sorted(COMMON)},
        'binding_ref': string, 'flow_ids': array, 'classification_refs': array, 'selector_ref': string,
        'selector': selector, 'target_endpoint_ref': string, 'target_endpoint': endpoint,
        'profile_ref': string, 'profile': object_schema({k: string for k in sorted(PROFILE)}),
        'route_base_state': {'enum': ['present', 'absent', 'unknown']}, 'expected_route_ref': optional})
    request['properties']['version'] = {'const': 'r3-steer-request-v1'}
    policy = object_schema({'policy_id': string, 'ref': string, 'kind': {'const': 'route'},
        'backend_ref': string, 'service_ids': array, 'session_refs': optional_array, 'flow_ids': optional_array,
        'instance_ids': optional_array, 'configuration_ref': optional,
        'state': {'enum': ['installed', 'partial', 'absent', 'unknown']}, 'operation_ref': optional,
        'observed_at': date, 'evidence_refs': array})
    forwarding = object_schema({'status': {'enum': ['verified', 'not_verified', 'not_matched', 'unknown']},
        'flow_ids': array, 'endpoint_ref': string, 'measurement_ref': optional, 'evidence_refs': array})
    result = object_schema({'route': {'anyOf': [policy, null]}, 'target_endpoint_ref': string, 'forwarding': forwarding})
    response = object_schema({'version': {'const': 'r3-steer-result-v1'}, 'ref': string, 'request_ref': string,
        'task_id': string, 'operation_id': optional, 'service_id': optional,
        'status': {'enum': ['not_executed', 'completed', 'failed', 'unknown']},
        'change_state': {'enum': ['none', 'changed', 'unknown']}, 'result': {'anyOf': [result, null]},
        'error': {'anyOf': [object_schema({'code': string, 'message': string}), null]},
        'recorded_at': date, 'evidence_refs': {**array, 'minItems': 1}})
    def message(schema, version):
        return store.put({'version': 'r3-message-contract-v1', 'message_version': version,
            'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **schema}})['ref']
    input_ref = message(request, 'r3-steer-request-v1')
    output_ref = message(response, 'r3-steer-result-v1')
    rule_parameters = {
        'compatibility': {'selector_mode': 'classification_rule', 'protocol': 'HTTP',
                          'effective_for': 'subsequently_accepted_http_requests'},
        'isolation': {'identity_domain': 'authenticated_http_business', 'cross_business_update': False},
        'capacity': {'allocation': 'existing_authenticated_ingress_binding', 'creates_compute_instance': False}}
    rule_refs = []
    for kind, parameters in rule_parameters.items():
        rule_refs.append(store.put({'version': 'r3-controlled-rule-v1', 'kind': kind,
            'implementation_ref': implementation['ref'], 'input_contract_ref': input_ref,
            'parameters_schema': object_schema({k: {'const': v} for k, v in parameters.items()}),
            'parameters': parameters, 'evidence_refs': []})['ref'])
    profiles = {}
    for detected in ('video', 'file_transfer'):
        config = private_record(store, 'r3-http-steer-configuration-v1', {
            'mode': 'classification_rule', 'identity_domain': 'authenticated_http_business',
            'detected_types': [detected], 'max_body_bytes': max_body_bytes,
            'effective_for': 'subsequently_accepted_http_requests'})
        name = 'r3:steer-profile:' + reference({'implementation_ref': implementation['ref'],
            'configuration_ref': config['ref'], 'input_contract_ref': input_ref, 'output_contract_ref': output_ref}).split(':')[1]
        selection = store.put({'version': 'r3-profile-selector-contract-v1',
            'profile_schema': object_schema({'profile_ref': {'const': name}}), 'allowed_profile_refs': [name]})
        scope = {'selector_mode': 'classification_rule', 'identity_domain': 'authenticated_http_business',
                 'detected_types': [detected], 'protocol': 'HTTP/1_POST',
                 'effective_for': 'subsequently_accepted_http_requests', 'pdu_matcher': False}
        capability = store.put({'version': 'r3-capability-contract-v1',
            'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
            'configuration_contract_ref': selection['ref'],
            'scope_schema': object_schema({k: {'const': v} for k, v in scope.items()}),
            'scope': scope, 'preconditions': rule_refs, 'verification_refs': []})
        profiles[detected] = store.bind(name, {'version': 'r3-function-profile-v1', 'kind': 'steer',
            'implementation_ref': implementation['ref'], 'configuration_ref': config['ref'],
            'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
            'configuration_contract_ref': selection['ref'], 'capability_contract_ref': capability['ref']})
    return profiles
