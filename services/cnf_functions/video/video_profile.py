"""Closed message contracts for bounded MP4 resize with AAC preservation."""
from services.cnf_functions.common.sources import source_hashes

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import COMMON, PROFILE
from services.cnf_functions.common.function_json import object_schema
from services.cnf_functions.common.traffic_capture import reference


def register(store, instance_id, settings, tools):
    files = ['media_tools.py', 'function_instance.py', 'function_mutations.py', 'function_host.py',
             'function_resources.py', 'function_measurements.py', 'function_json.py', 'traffic_capture.py', 'video_profile.py',
             'video_function.py', 'video_instance.py']
    implementation = private_record(store, 'r3-video-implementation-v1', {
        'engine': 'bounded_mp4_resize_preserve_aac_v1', 'tools': tools,
        'worker_cpu_control': 'single_logical_cpu_affinity',
        'source_sha256': source_hashes(__file__, files),
        'limitations': ['One H.264 video track; existing AAC tracks are preserved',
            'Explicit bounded MP4 objects, not continuous live-stream transcoding',
            'Provisioned worker limits do not establish node admission or business SLA',
            'Automatic Agent selection/placement/composition is deferred']})
    string = {'type': 'string', 'minLength': 1}
    null = {'type': 'null'}
    optional = {'anyOf': [string, null]}
    array = {'type': 'array', 'items': string, 'uniqueItems': True}
    number = {'type': 'number', 'minimum': 0}
    integer = {'type': 'integer', 'minimum': 0}
    date = {'type': 'string', 'format': 'date-time'}
    runtime = object_schema({'type': {'const': 'host_worker'}, 'host_ref': string, 'worker_ref': string, 'release_ref': string})
    nodes = {'anyOf': [{'type': 'array', 'items': object_schema({'name': string, 'uid': string})}, null]}
    video = object_schema({'index': integer, 'codec': optional, 'width': {'anyOf': [integer, null]},
        'height': {'anyOf': [integer, null]}, 'frame_rate': {'anyOf': [object_schema({
            'numerator': integer, 'denominator': {'type': 'integer', 'minimum': 1}}), null]},
        'frame_count': {'anyOf': [integer, null]}})
    audio = object_schema({'index': integer, 'codec': optional, 'sample_rate': {'anyOf': [integer, null]}, 'channels': {'anyOf': [integer, null]}})
    media = {'anyOf': [object_schema({'container': optional, 'duration_seconds': {'anyOf': [number, null]},
        'video_tracks': {'anyOf': [{'type': 'array', 'items': video}, null]},
        'audio_tracks': {'anyOf': [{'type': 'array', 'items': audio}, null]}}), null]}
    delivery_request = object_schema({'mode': {'enum': ['artifact', 'business_endpoint']},
        'output_endpoint_ref': optional, 'consumer_service_id': optional, 'binding_ref': optional})
    profile = object_schema({**{k: string for k in sorted(PROFILE)}, 'resource_contract_ref': optional})
    request = object_schema({**{k: optional if k in ('operation_id', 'service_id', 'execution_context_ref') else string for k in sorted(COMMON)},
        'input_media_ref': string, 'output_slot_ref': string, 'instance_id': optional, 'route_ref': optional,
        'profile_ref': string, 'profile': profile, 'delivery_ref': string, 'delivery': delivery_request})
    request['properties']['version'] = {'const': 'r3-video-process-request-v1'}
    verification = object_schema({'status': {'enum': ['verified', 'not_verified', 'not_matched', 'unknown']},
        'measurement_ref': optional, 'evidence_refs': array})
    delivery = object_schema({'status': {'enum': ['delivered', 'not_delivered', 'not_verified', 'not_required', 'unknown']},
        'output_media_ref': optional, 'endpoint_ref': optional, 'measurement_ref': optional, 'evidence_refs': array})
    result = object_schema({'profile_ref': string, 'input_media_ref': string, 'output_media_ref': optional,
        'output_state': {'enum': ['absent', 'partial', 'complete', 'unknown']},
        'input_info_ref': optional, 'output_info_ref': optional, 'input_info': media, 'output_info': media,
        'runtime_bindings': {'type': 'array', 'items': runtime, 'minItems': 1}, 'node_bindings': nodes,
        'verification': verification, 'delivery': delivery})
    response = object_schema({'version': {'const': 'r3-video-process-result-v1'}, 'ref': string, 'request_ref': string,
        'task_id': string, 'operation_id': optional, 'service_id': optional,
        'status': {'enum': ['not_executed', 'completed', 'failed', 'unknown']},
        'change_state': {'enum': ['none', 'changed', 'unknown']}, 'result': {'anyOf': [result, null]},
        'error': {'anyOf': [object_schema({'code': string, 'message': string}), null]},
        'recorded_at': date, 'evidence_refs': {**array, 'minItems': 1}})
    def message(schema, version):
        return store.put({'version': 'r3-message-contract-v1', 'message_version': version,
            'schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema', **schema}})['ref']
    input_ref = message(request, 'r3-video-process-request-v1')
    output_ref = message(response, 'r3-video-process-result-v1')
    parameters = {
        'compatibility': {'container': 'mp4', 'input_video_codec': 'h264', 'audio_mode': 'copy_aac', 'upscale': False},
        'isolation': {'output_slot_owner': 'exact_business', 'overwrite_existing_output': False},
        'capacity': {'mode': 'existing_worker_single_job', 'limits': settings['worker_limits'],
                     'cpu_control': 'single_logical_cpu_affinity', 'node_headroom_asserted': False},
        'reclamation': {'completed_artifacts': 'retain_until_explicit_owner_release', 'delete_inputs': False}}
    rules = {}
    for kind, value in parameters.items():
        rules[kind] = store.put({'version': 'r3-controlled-rule-v1', 'kind': kind,
            'implementation_ref': implementation['ref'], 'input_contract_ref': input_ref,
            'parameters_schema': object_schema({k: {'const': v} for k, v in value.items()}),
            'parameters': value, 'evidence_refs': []})['ref']
    pools = []
    for resource, unit, amount in [('cpu', 'millicores', settings['worker_limits']['cpu_millicores']),
                                   ('memory', 'bytes', settings['worker_limits']['memory_bytes'])]:
        pool = private_record(store, 'r3-existing-worker-execution-pool-v1', {'instance_id': instance_id,
            'implementation_ref': implementation['ref'], 'resource': resource, 'unit': unit,
            'configured_limit': amount, 'scope': 'existing_worker_only', 'node_headroom_asserted': False})
        pools.append({'pool_ref': pool['ref'], 'amount': amount})
    resource = store.put({'version': 'r3-resource-contract-v1', 'function_id': 'edge-video-processing',
        'implementation_ref': implementation['ref'], 'requirements': pools,
        'compatibility_rule_ref': rules['compatibility'], 'isolation_rule_ref': rules['isolation'],
        'reclamation_rule_ref': rules['reclamation']})
    config = private_record(store, 'r3-video-configuration-v1', settings['processing'])
    name = 'r3:video-profile:' + reference({'implementation_ref': implementation['ref'],
        'configuration_ref': config['ref'], 'resource_contract_ref': resource['ref']}).split(':')[1]
    selector = store.put({'version': 'r3-profile-selector-contract-v1',
        'profile_schema': object_schema({'profile_ref': {'const': name}}), 'allowed_profile_refs': [name]})
    scope = {'container': 'mp4', 'input_video_codec': 'h264', 'audio_mode': 'copy_aac',
        'max_input_bytes': settings['max_media_bytes'], 'max_output_bytes': settings['max_media_bytes'],
        'output_width': settings['processing']['width'], 'output_height': settings['processing']['height'],
        'continuous_streaming': False, 'business_sla_asserted': False}
    capability = store.put({'version': 'r3-capability-contract-v1', 'input_contract_ref': input_ref,
        'output_contract_ref': output_ref, 'configuration_contract_ref': selector['ref'],
        'scope_schema': object_schema({k: {'const': v} for k, v in scope.items()}),
        'scope': scope, 'preconditions': list(rules.values()), 'verification_refs': []})
    profile = store.bind(name, {'version': 'r3-function-profile-v1', 'kind': 'video_process',
        'implementation_ref': implementation['ref'], 'configuration_ref': config['ref'],
        'input_contract_ref': input_ref, 'output_contract_ref': output_ref,
        'configuration_contract_ref': selector['ref'], 'capability_contract_ref': capability['ref'],
        'resource_contract_ref': resource['ref']})
    return profile
