"""Registered native assurance contracts; no user SLA defaults are introduced."""
from services.cnf_functions.common.sources import source_hashes

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import COMMON, PROFILE
from services.cnf_functions.common.function_json import object_schema
from services.cnf_functions.common.traffic_capture import reference


def register(store, qualification_refs, control_images):
    names = ['assure_profile.py', 'assure_targets.py', 'assure_function.py', 'assure_instance.py',
        'native_qos_backend.py', 'native_pfcp.py', 'function_instance.py', 'function_mutations.py',
        'function_host.py', 'function_json.py', 'traffic_capture.py']
    implementation = private_record(store, 'r3-native-assure-implementation-v1', {
        'engine': 'pcf_smf_pfcp_native_upf_v1',
        'source_sha256': source_hashes(__file__, names),
        'control_images': control_images, 'limitations': ['IPv4 downlink through the registered source/session selector',
            'Shared native development capacity, not radio or strict latency/loss SLA',
            'No assertion of independent same-UE business guarantees',
            'Maximum-only targets consume an explicit reservation in this deployed PCF',
            'Controlled-test dispatch; automatic Agent planning remains deferred']})
    string = {'type': 'string', 'minLength': 1};null = {'type': 'null'}
    optional = {'anyOf': [string, null]}
    array = {'type': 'array', 'items': string, 'uniqueItems': True}
    optional_array = {'anyOf': [array, null]}
    date = {'type': 'string', 'format': 'date-time'}
    scope = object_schema({'kind': {'enum': ['business_aggregate', 'session_aggregate', 'selector_aggregate', 'flow']},
        'session_refs': optional_array, 'flow_ids': optional_array, 'selector_ref': optional})
    runtime = {'anyOf': [object_schema({'type': {'const': 'kubernetes'}, 'api_version': string,
        'kind': string, 'name': string, 'uid': string, 'namespace': optional}),
        object_schema({'type': {'const': 'host_worker'}, 'host_ref': string, 'worker_ref': string, 'release_ref': string})]}
    backend = object_schema({'runtime_bindings': {'anyOf': [{'type': 'array', 'items': runtime}, null]},
        'implementation_ref': optional, 'generation_ref': optional, 'observed_at': {'anyOf': [date, null]}, 'evidence_refs': array})
    profile_projection = object_schema({**{k: string for k in sorted(PROFILE)}, 'mapping_contract_ref': string})
    request = object_schema({**{k: optional if k in ('operation_id', 'service_id', 'execution_context_ref') else string for k in sorted(COMMON)},
        'mode': {'enum': ['assess', 'apply']}, 'binding_ref': optional, 'scope': scope,
        'target_source': object_schema({'kind': {'enum': ['business_intent', 'proposal_intent', 'controlled_test']},
                                      'ref': string, 'intent_key': optional}),
        'targets': {'type': 'array', 'items': object_schema({'path': string, 'capability_id': optional})},
        'backend_ref': optional, 'backend': {'anyOf': [backend, null]}, 'profile_ref': optional,
        'profile': {'anyOf': [profile_projection, null]},
        'policy_base_state': {'enum': ['present', 'absent', 'unknown']}, 'expected_policy_refs': optional_array})
    request['properties']['version'] = {'const': 'r3-assure-request-v1'}
    policy = object_schema({'policy_id': string, 'ref': string, 'kind': {'const': 'native_qos'},
        'backend_ref': string, 'service_ids': array, 'session_refs': optional_array, 'flow_ids': optional_array,
        'instance_ids': optional_array, 'configuration_ref': optional,
        'state': {'enum': ['installed', 'partial', 'absent', 'unknown']}, 'operation_ref': optional,
        'observed_at': date, 'evidence_refs': array})
    verification = object_schema({'path': string, 'status': {'enum': ['verified', 'not_verified', 'not_matched', 'unknown']},
        'measurement_ref': optional, 'evidence_refs': array})
    result = object_schema({'target_results': {'type': 'array', 'items': object_schema({'path': string,
        'support': {'enum': ['verified_supported', 'unverified', 'unsupported', 'conditions_missing']},
        'reason': string, 'capability_ref': optional, 'evidence_refs': array})},
        'policies': {'type': 'array', 'items': policy}, 'effective_scope': {'anyOf': [scope, null]},
        'verification': {'type': 'array', 'items': verification}})
    response = object_schema({'version': {'const': 'r3-assure-result-v1'}, 'ref': string, 'request_ref': string,
        'task_id': string, 'operation_id': optional, 'service_id': optional,
        'status': {'enum': ['not_executed', 'completed', 'failed', 'unknown']},
        'change_state': {'enum': ['none', 'changed', 'unknown']}, 'result': {'anyOf': [result, null]},
        'error': {'anyOf': [object_schema({'code': string, 'message': string}), null]},
        'recorded_at': date, 'evidence_refs': {**array, 'minItems': 1}})
    def message(schema, version):
        return store.put({'version': 'r3-message-contract-v1', 'message_version': version,
            'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **schema}})['ref']
    input_ref = message(request, 'r3-assure-request-v1');output_ref = message(response, 'r3-assure-result-v1')
    parameters = {
        'compatibility': {'selector': 'source_to_session_downlink', 'source_ipv4': '192.168.244.128', 'rate_quantum_kbps': 1},
        'isolation': {'one_owner_per_selector_session': True, 'implicit_business_equivalence': False},
        'capacity': {'source': 'native_shared_parent_and_immediate_pdu_classes', 'count_leaf_again': False,
            'maximum_only_reservation': 'equal_to_effective_ceiling', 'minimum_only_ceiling': 'existing_shared_capacity'},
        'reclamation': {'ownership': 'exact_pcf_application_and_generation', 'verify': 'pcf_pdr_queue_and_budget'}}
    rules = {}
    for kind, values in parameters.items():
        rules[kind] = store.put({'version': 'r3-controlled-rule-v1', 'kind': kind,
            'implementation_ref': implementation['ref'], 'input_contract_ref': input_ref,
            'parameters_schema': object_schema({k: {'const': v} for k, v in values.items()}),
            'parameters': values, 'evidence_refs': sorted(qualification_refs)})['ref']
    install_rule = store.put({'version': 'r3-controlled-rule-v1', 'kind': 'measurement',
        'implementation_ref': implementation['ref'], 'input_contract_ref': input_ref,
        'parameters_schema': object_schema({'checks': {'const': ['owned_pcf_context', 'accepted_current_pdr_qer', 'actual_native_queue']}}),
        'parameters': {'checks': ['owned_pcf_context', 'accepted_current_pdr_qer', 'actual_native_queue']},
        'evidence_refs': sorted(qualification_refs)})
    mapping = private_record(store, 'r3-native-qos-mapping-v1', {'control_path': ['PCF', 'SMF', 'PFCP PDR/QER', 'adopted native UPF'],
        'session_identity_fields': ['SMF context UUID resource', 'SMF container generation'],
        'selector_schema': object_schema({'mode': {'const': 'source_to_session_downlink'}, 'session_ref': string,
            'sm_context_urn': string, 'source_ipv4': {'const': '192.168.244.128'}, 'protocol': {'const': 'ip'},
            'direction': {'const': 'downlink'}, 'backend_generation_ref': string}),
        'aggregate_scope': 'selector_aggregate', 'installation_rule_ref': install_rule['ref'],
        'update_mode': 'delete_then_create', 'maximum_only_allocation': 'explicitly_accounted_reservation_equal_to_ceiling'},
        sorted(qualification_refs))
    config = private_record(store, 'r3-native-assure-configuration-v1', {'accepted_origins': ['controlled_test'],
        'selector_mode': 'source_to_session_downlink', 'implicit_user_targets': False,
        'maximum_only_allocation': 'reserve_effective_ceiling_without_adding_an_intent_minimum',
        'minimum_only_ceiling': 'inherit_existing_shared_capacity', 'control_images': control_images})
    name = 'r3:assure-profile:' + reference({'implementation_ref': implementation['ref'],
        'configuration_ref': config['ref'], 'mapping_contract_ref': mapping['ref']}).split(':')[1]
    selection = store.put({'version': 'r3-profile-selector-contract-v1',
        'profile_schema': object_schema({'profile_ref': {'const': name}}), 'allowed_profile_refs': [name]})
    capability_scope = {'direction': 'downlink', 'aggregate_scope': 'selector_aggregate',
        'capability_ids': {'minimum': 'native-dl-gbr', 'maximum': 'native-dl-mbr'},
        'rate_quantum_kbps': 1, 'capacity_source': 'observed_native_shared_budget',
        'maximum_only_reserves_budget': True, 'latency_sla': False, 'packet_loss_sla': False,
        'radio_sla': False, 'same_ue_business_isolation': False}
    capability = store.put({'version': 'r3-capability-contract-v1', 'input_contract_ref': input_ref,
        'output_contract_ref': output_ref, 'configuration_contract_ref': selection['ref'],
        'scope_schema': object_schema({k: {'const': v} for k, v in capability_scope.items()}),
        'scope': capability_scope, 'preconditions': list(rules.values()), 'verification_refs': sorted(qualification_refs)})
    return store.bind(name, {'version': 'r3-function-profile-v1', 'kind': 'assure',
        'implementation_ref': implementation['ref'], 'configuration_ref': config['ref'],
        'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
        'configuration_contract_ref': selection['ref'], 'capability_contract_ref': capability['ref'], 'mapping_contract_ref': mapping['ref']})
