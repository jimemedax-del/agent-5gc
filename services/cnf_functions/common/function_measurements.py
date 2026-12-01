"""Read-only video-output measurement over actual completed tool evidence."""
from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import now
from services.cnf_functions.common.function_json import object_schema

MEDIA_CHECKS = ['input_unchanged', 'complete_decode', 'dimensions', 'h264', 'video_frame_count',
                'frame_rate', 'pixel_format', 'duration', 'audio_tracks', 'decoded_audio_unchanged']


def video_output(store, request, profile, media_ref, evidence, window):
    checks = evidence['content']['analysis']['checks']
    if set(checks) != set(MEDIA_CHECKS) or any(type(v) is not bool for v in checks.values()):
        raise ValueError('Media analysis does not contain every required actual check')
    method = private_record(store, 'r3-video-output-measurement-method-v1', {
        'implementation_ref': profile['implementation_ref'],
        'method': 'complete_video_audio_decode_and_exact_profile_checks',
        'checks': MEDIA_CHECKS, 'actual_evidence_ref': evidence['ref']}, [evidence['ref']])
    string = {'type': 'string', 'minLength': 1}
    optional = {'anyOf': [string, {'type': 'null'}]}
    date = {'type': 'string', 'format': 'date-time'}
    # This fixed request schema belongs to the measurement rule; it never
    # treats a formula or program supplied in referenced JSON as executable.
    definition = {'profile_ref': request['profile_ref'], 'input_media_ref': request['input_media_ref'],
                  'output_slot_ref': request['output_slot_ref']}
    contract_schema = object_schema({'version': {'const': 'r3-measurement-contract-v1'}, 'ref': string,
        'metric': {'const': 'video_output'}, 'definition': object_schema({k: string for k in definition}),
        'method_ref': optional, 'criterion_rule_ref': optional})
    input_contract = store.put({'version': 'r3-message-contract-v1', 'message_version': 'r3-measurement-request-v1',
        'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **object_schema({
            'version': {'const': 'r3-measurement-request-v1'}, 'ref': string, 'task_id': string,
            'operation_id': optional, 'service_id': optional, 'execution_context_ref': optional,
            'subject_refs': {'type': 'array', 'items': string, 'minItems': 1, 'uniqueItems': True},
            'targets': {'type': 'array', 'items': object_schema({'document_ref': string, 'path': string})},
            'contract_ref': string, 'contract': contract_schema,
            'window': object_schema({'start_at': date, 'end_at': date})})}})
    parameters = {'required_checks': MEDIA_CHECKS, 'decision': 'all_exact_checks_true'}
    rule = store.put({'version': 'r3-controlled-rule-v1', 'kind': 'measurement',
        'implementation_ref': profile['implementation_ref'], 'input_contract_ref': input_contract['ref'],
        'parameters_schema': object_schema({k: {'const': v} for k, v in parameters.items()}),
        'parameters': parameters, 'evidence_refs': [evidence['ref']]})
    contract = store.put({'version': 'r3-measurement-contract-v1', 'metric': 'video_output',
        'definition': definition, 'method_ref': method['ref'], 'criterion_rule_ref': rule['ref']})
    target = {'document_ref': profile['configuration_ref'], 'path': '/content'}
    measured = store.put({'version': 'r3-measurement-request-v1', 'task_id': request['task_id'] + '-output-check',
        'operation_id': request['operation_id'], 'service_id': request['service_id'], 'execution_context_ref': None,
        'subject_refs': [request['input_media_ref'], media_ref], 'targets': [target],
        'contract_ref': contract['ref'], 'contract': contract, 'window': window})
    passed = all(checks.values())
    return store.put({'version': 'r3-measurement-result-v1', 'request_ref': measured['ref'],
        'task_id': measured['task_id'], 'process_status': 'completed', 'conclusion': 'met' if passed else 'not_met',
        'actual_window': window, 'metrics': [{'name': 'check_passed', 'value': int(passed), 'unit': 'boolean', 'sample_count': 1}],
        'comparisons': [{'target': target, 'conclusion': 'met' if passed else 'not_met', 'reason': 'Complete actual decode and profile checks'}],
        'evidence_refs': [evidence['ref'], method['ref']], 'error': None, 'recorded_at': now()})
