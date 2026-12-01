"""Controlled bounded video-processing function; no selection or placement logic."""
from contextlib import closing
import re
import threading

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import check_profile, exact, now, validate_request
from services.cnf_functions.common.function_measurements import video_output
from services.cnf_functions.common.function_mutations import FunctionOutcome, authorize_test_change
from services.cnf_functions.common.function_resources import worker_limits
from services.cnf_functions.video.media_tools import sha256


class VideoFunction:
    def __init__(self, store, instance_id, profile, tools, settings, runtime, node_bindings):
        self.store, self.instance_id, self.profile, self.tools = store, instance_id, profile, tools
        self.settings, self.runtime, self.node_bindings = settings, runtime, node_bindings
        self.busy = threading.Lock()
        (store.root / 'outputs').mkdir(exist_ok=True)
        with closing(store.connect()) as db:
            db.execute('CREATE TABLE IF NOT EXISTS video_outputs(slot_ref TEXT PRIMARY KEY,task_id TEXT NOT NULL,media_ref TEXT)')
            db.commit()

    @staticmethod
    def validate(request):
        validate_request(request, 'video_process', {'input_media_ref', 'output_slot_ref', 'instance_id', 'route_ref',
            'profile_ref', 'profile', 'delivery_ref', 'delivery'})
        exact(request['delivery'], {'mode', 'output_endpoint_ref', 'consumer_service_id', 'binding_ref'})
        if request['delivery']['mode'] not in ('artifact', 'business_endpoint'):
            raise ValueError('Unknown video delivery mode')

    def execute(self, request, store, implementation_ref, attempt):
        if not self.busy.acquire(blocking=False):
            raise ValueError('The provisioned worker job slot is in use')
        try:
            return self._execute(request, store, implementation_ref, attempt)
        finally:
            self.busy.release()

    def _execute(self, request, store, implementation_ref, attempt):
        profile = check_profile(store, request, 'video_process', {'resource_contract_ref'})
        if profile != self.profile or profile['implementation_ref'] != implementation_ref or profile['resource_contract_ref'] is None:
            raise ValueError('Request does not select this provisioned worker profile')
        slot = store.get(request['output_slot_ref'], 'r3-video-output-slot-v1')['content']
        exact(slot, {'slot_id', 'service_id', 'instance_id', 'owner_evidence_ref'})
        if slot['service_id'] != request['service_id'] or slot['instance_id'] != self.instance_id or not re.fullmatch('[a-f0-9]{32}', slot['slot_id']):
            raise ValueError('Output slot belongs to another business/instance or has an invalid identity')
        store.get(slot['owner_evidence_ref'])
        path = store.root / 'outputs' / (slot['slot_id'] + '.mp4')
        with closing(store.connect()) as db:
            claimed = db.execute('SELECT task_id FROM video_outputs WHERE slot_ref=?', (request['output_slot_ref'],)).fetchone()
        if path.exists() or claimed:
            raise ValueError('Output slot already has a materialization or an unresolved attempt')
        _, resource = authorize_test_change(store, request, 'create_output', request['output_slot_ref'])
        if resource['base_state'] != 'absent':
            raise ValueError('This video profile only creates explicitly absent output slots')
        expected_rules = {store.get(ref)['kind']: ref for ref in store.get(profile['capability_contract_ref'])['preconditions']}
        if resource['rule_refs'] != expected_rules:
            raise ValueError('Video resource rules differ from the selected implementation')
        guards = worker_limits(store, self.runtime['worker_ref'], self.settings['worker_limits'])
        media = store.get(request['input_media_ref'], 'r3-video-media-v1')['content']
        if media['service_id'] != request['service_id']:
            raise ValueError('Input media belongs to another business')
        payload = store.read_blob(media['blob_ref'], self.settings['max_media_bytes'])
        if len(payload) != media['bytes']:
            raise ValueError('Input media size differs from its registered object')
        source = store.root / 'blobs' / store.get(media['blob_ref'])['sha256']
        if sha256(source) != media['sha256']:
            raise ValueError('Input media hash differs from its registered object')
        delivery = request['delivery']
        plan = store.get(request['delivery_ref'], 'r3-video-delivery-plan-v1')['content']
        if plan != {'service_id': request['service_id'], 'output_slot_ref': request['output_slot_ref'], 'delivery': delivery}:
            raise ValueError('Delivery projection differs from its actual slot plan')
        if delivery['mode'] == 'artifact':
            if any(delivery[k] is not None for k in ('output_endpoint_ref', 'consumer_service_id', 'binding_ref')) or request['instance_id'] is not None or request['route_ref'] is not None:
                raise ValueError('Independent artifact processing does not assert a business route or delivery endpoint')
        else:
            self._business_input(request, store, media)
        configuration = store.get(profile['configuration_ref'], 'r3-video-configuration-v1')['content']
        started = now()
        input_info = self.tools.info(source)
        input_record = private_record(store, 'r3-video-media-info-v1', input_info, [request['input_media_ref']])

        def before_output():
            authorize_test_change(store, request, 'create_output', request['output_slot_ref'])
            worker_limits(store, self.runtime['worker_ref'], self.settings['worker_limits'])
            if path.exists():
                raise ValueError('Output slot appeared during media validation')
            attempt.begin(request['output_slot_ref'], resource['state_ref'])
            with closing(store.connect()) as db:
                db.execute('INSERT INTO video_outputs VALUES(?,?,NULL)', (request['output_slot_ref'], request['task_id']))
                db.commit()

        try:
            analysis = self.tools.process(source, path, configuration, before_output=before_output)
            raw = path.read_bytes()
            if len(raw) > self.settings['max_media_bytes']:
                raise ValueError('Actual output exceeds the registered media size bound')
        except Exception as error:
            if not attempt.started:
                raise
            exists = path.is_file()
            output_media = self._media(request, path, partial=True) if exists else None
            state = private_record(store, 'r3-video-output-failure-v1', {'slot_ref': request['output_slot_ref'],
                'path': str(path), 'output_exists': exists, 'error': {'code': type(error).__name__, 'message': str(error)},
                'observed_at': now()}, [request['output_slot_ref']])
            result = self._result(request, output_media, 'partial' if exists else 'absent', input_record, None,
                {'status': 'unknown' if exists else 'not_verified', 'measurement_ref': None, 'evidence_refs': [state['ref']]})
            return FunctionOutcome(result, [state['ref'], guards['ref']], status='failed',
                change_state='changed' if exists else 'none', error={'code': type(error).__name__, 'message': str(error)})
        output_media = self._media(request, path, partial=False)
        output_info = private_record(store, 'r3-video-media-info-v1', analysis['output_info'], [output_media['ref']])
        evidence = private_record(store, 'r3-video-processing-evidence-v1', {'request_ref': request['ref'],
            'profile_ref': profile['ref'], 'runtime_bindings': [self.runtime], 'node_bindings': self.node_bindings,
            'analysis': analysis, 'worker_limits_ref': guards['ref'], 'started_at': started, 'ended_at': now()},
            [request['input_media_ref'], output_media['ref'], guards['ref']])
        measurement = video_output(store, request, profile, output_media['ref'], evidence,
                                   {'start_at': started, 'end_at': evidence['content']['ended_at']})
        if measurement['conclusion'] != 'met':
            raise RuntimeError('Video output requirements did not pass their actual measurement')
        with closing(store.connect()) as db:
            changed = db.execute('UPDATE video_outputs SET media_ref=? WHERE slot_ref=? AND task_id=? AND media_ref IS NULL',
                (output_media['ref'], request['output_slot_ref'], request['task_id'])).rowcount
            db.commit()
        if changed != 1:
            raise RuntimeError('Output slot publication could not be confirmed')
        result = self._result(request, output_media, 'complete', input_record, output_info,
            {'status': 'verified', 'measurement_ref': measurement['ref'], 'evidence_refs': [evidence['ref']]})
        return FunctionOutcome(result, [evidence['ref'], measurement['ref']], status='completed', change_state='changed')

    def _business_input(self, request, store, media):
        delivery = request['delivery']
        if request['instance_id'] != self.instance_id or request['route_ref'] is None or delivery['consumer_service_id'] != request['service_id']:
            raise ValueError('Business processing needs its actual instance, ingress route and consumer')
        association = store.get(media['association_ref'], 'r3-video-input-association-v1')['content']
        if association['service_id'] != request['service_id'] or association['binding_ref'] != delivery['binding_ref'] or association['route_ref'] != request['route_ref'] or association['instance_id'] != self.instance_id:
            raise ValueError('Input media does not belong to this business path')
        ingress = store.get(association['ingress_ref'], 'r3-video-ingress-v1')['content']
        gateway = store.get(association['gateway_event_ref'], 'r3-http-forwarding-event-v1')
        if ingress['worker_ref'] != self.runtime['worker_ref'] or ingress['blob_ref'] != media['blob_ref'] or ingress['sha256'] != media['sha256'] or gateway['event_id'] != ingress['event_id'] or gateway['service_id'] != request['service_id'] or gateway['binding_ref'] != delivery['binding_ref'] or gateway['request_sha256'] != media['sha256'] or not gateway['downstream_response_received']:
            raise ValueError('Actual gateway/edge ingress evidence does not match this media object')
        policy = store.get(request['route_ref'])
        config = store.get(policy['configuration_ref'], 'r3-http-route-configuration-v1')['content']
        if policy['kind'] != 'route' or policy['state'] != 'installed' or policy['service_ids'] != [request['service_id']] or config['runtime_route_ref'] != gateway['route_ref']:
            raise ValueError('Actual ingress does not match the declared business route policy')
        runtime_route = store.get(gateway['route_ref'], 'r3-http-business-route-v1')
        if runtime_route['endpoint']['generation_ref'] != self.runtime['worker_ref']:
            raise ValueError('Ingress route targets another processing worker generation')
        endpoint = store.get(delivery['output_endpoint_ref'], 'r3-video-output-endpoint-v1')['content']
        if endpoint['slot_ref'] != request['output_slot_ref'] or endpoint['service_id'] != request['service_id'] or endpoint['generation_ref'] != self.runtime['worker_ref']:
            raise ValueError('Delivery endpoint belongs to another output slot/business/worker')
        slot_id = store.get(request['output_slot_ref'])['content']['slot_id']
        if endpoint['instance_id'] != self.instance_id or endpoint['protocol'] != 'HTTP' or endpoint['address'] != self.settings['data_address'] or endpoint['port'] != self.settings['data_port'] or endpoint['path'] != '/outputs/' + slot_id:
            raise ValueError('Output endpoint differs from this worker and its actual output path')
        with closing(store.connect()) as db:
            access = db.execute('SELECT service_id,endpoint_ref,binding_ref,generation_ref FROM video_access WHERE slot_id=?', (slot_id,)).fetchone()
        if access != (request['service_id'], delivery['output_endpoint_ref'], delivery['binding_ref'], self.runtime['worker_ref']):
            raise ValueError('Output delivery has no current authenticated business access binding')

    def _media(self, request, path, partial):
        if path.stat().st_size > 64 * 1024 * 1024:
            raise RuntimeError('Partial output exceeds the journal evidence bound')
        raw = path.read_bytes()
        return private_record(self.store, 'r3-video-media-v1', {'blob_ref': self.store.blob(raw),
            'service_id': request['service_id'], 'bytes': len(raw), 'sha256': sha256(path),
            'origin': 'processed_output', 'input_media_ref': request['input_media_ref'],
            'output_slot_ref': request['output_slot_ref'], 'partial': partial}, [request['input_media_ref']])

    def _result(self, request, media, state, before, after, verification):
        artifact = request['delivery']['mode'] == 'artifact'
        return {'profile_ref': request['profile_ref'], 'input_media_ref': request['input_media_ref'],
            'output_media_ref': media['ref'] if media else None, 'output_state': state,
            'input_info_ref': before['ref'] if before else None, 'output_info_ref': after['ref'] if after else None,
            'input_info': before['content'] if before else None, 'output_info': after['content'] if after else None,
            'runtime_bindings': [self.runtime], 'node_bindings': self.node_bindings, 'verification': verification,
            'delivery': {'status': 'not_required' if artifact else 'not_verified', 'output_media_ref': media['ref'] if media else None,
                'endpoint_ref': request['delivery']['output_endpoint_ref'], 'measurement_ref': None,
                'evidence_refs': [request['delivery_ref']]}}
