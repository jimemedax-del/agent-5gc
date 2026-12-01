"""R3 steering contract adapter for authenticated, content-gated new HTTP requests."""
from services.cnf_functions.common.function_instance import check_profile, exact, now, strings, validate_request
from services.cnf_functions.common.function_mutations import FunctionOutcome, authorize_test_change


class SteerFunction:
    def __init__(self, engine, backend_ref):
        self.engine, self.backend_ref = engine, backend_ref

    @staticmethod
    def validate(request):
        validate_request(request, 'steer', {'binding_ref', 'flow_ids', 'classification_refs',
            'selector_ref', 'selector', 'target_endpoint_ref', 'target_endpoint', 'profile_ref',
            'profile', 'route_base_state', 'expected_route_ref'})
        strings(request['flow_ids'])
        strings(request['classification_refs'])
        exact(request['selector'], {'mode', 'service_id', 'binding_ref', 'session_refs',
                                    'flow_ids', 'backend_ref', 'generation_ref'})
        exact(request['target_endpoint'], {'instance_id', 'location', 'protocol', 'address',
            'port', 'runtime_bindings', 'state', 'observed_at', 'evidence_refs'})
        if request['route_base_state'] not in ('present', 'absent', 'unknown'):
            raise ValueError('Invalid route baseline state')

    def execute(self, request, store, implementation_ref, attempt):
        profile = check_profile(store, request, 'steer')
        if profile['implementation_ref'] != implementation_ref:
            raise ValueError('Steering instance implements another profile version')
        config = store.get(profile['configuration_ref'], 'r3-http-steer-configuration-v1')['content']
        exact(config, {'mode', 'identity_domain', 'detected_types', 'max_body_bytes', 'effective_for'})
        if config['mode'] != 'classification_rule' or config['identity_domain'] != 'authenticated_http_business' or config['max_body_bytes'] != self.engine.max_body_bytes or config['effective_for'] != 'subsequently_accepted_http_requests':
            raise ValueError('Unknown or incompatible HTTP steering configuration')
        selector = request['selector']
        if selector['mode'] != 'classification_rule' or request['flow_ids'] or selector['flow_ids'] or request['classification_refs']:
            raise ValueError('This profile gates future requests; it does not reroute already established flow identities')
        if selector['service_id'] != request['service_id'] or selector['binding_ref'] != request['binding_ref']:
            raise ValueError('Selector business/binding differs from this request')
        if selector['backend_ref'] != self.backend_ref or selector['generation_ref'] != self.engine.generation_ref:
            raise ValueError('Selector points to another steering backend generation')
        if selector['session_refs'] is not None:
            strings(selector['session_refs'])
            if selector['session_refs']:
                raise ValueError('This application-ingress profile does not assert a PDU-session matcher')
        selected = store.get(request['selector_ref'], 'r3-http-steering-selector-v1')
        if selected['content'] != selector:
            raise ValueError('Selector projection differs from its controlled definition')
        binding = store.get(request['binding_ref'], 'r3-http-business-binding-v1')
        if binding['service_id'] != request['service_id'] or binding['state'] != 'active':
            raise ValueError('Business binding is not the current active owner')
        resource_ref = binding['route_resource_ref']
        context, resource = authorize_test_change(store, request, 'install_route', resource_ref)
        exact(resource['rule_refs'], {'compatibility', 'isolation', 'capacity', 'reclamation'})
        required_rules = store.get(profile['capability_contract_ref'])['preconditions']
        expected_parameters = {
            'compatibility': {'selector_mode': 'classification_rule', 'protocol': 'HTTP',
                              'effective_for': 'subsequently_accepted_http_requests'},
            'isolation': {'identity_domain': 'authenticated_http_business', 'cross_business_update': False},
            'capacity': {'allocation': 'existing_authenticated_ingress_binding', 'creates_compute_instance': False}}
        checked = set()
        for ref in required_rules:
            rule = store.get(ref, 'r3-controlled-rule-v1')
            kind = rule['kind']
            if kind not in expected_parameters or rule['implementation_ref'] != implementation_ref or rule['input_contract_ref'] != profile['input_contract_ref'] or rule['parameters'] != expected_parameters[kind] or resource['rule_refs'][kind] != ref:
                raise ValueError('Resource rule does not match this controlled implementation')
            checked.add(kind)
        if checked != set(expected_parameters):
            raise ValueError('Required compatibility/isolation/existing-binding rules are incomplete')
        if resource['base_state'] != request['route_base_state']:
            raise ValueError('Request baseline differs from its permitted resource scope')
        target_record = store.get(request['target_endpoint_ref'], 'r3-http-target-endpoint-v1')
        target = request['target_endpoint']
        if target_record['content']['endpoint'] != target:
            raise ValueError('Target endpoint projection differs from its registered definition')
        if target['state'] != 'ready' or target['protocol'] != 'HTTP' or target['address'] is None or target['port'] is None:
            raise ValueError('Target is not a known ready HTTP endpoint')
        endpoint = {'endpoint_ref': request['target_endpoint_ref'], 'address': target['address'],
            'port': target['port'], **target_record['content']['http']}
        if not target['runtime_bindings'] or target['runtime_bindings'][0].get('type') != 'host_worker' or target['runtime_bindings'][0].get('worker_ref') != endpoint['generation_ref']:
            raise ValueError('Target runtime does not match its actual HTTP process generation')
        current = self.engine.current(request['binding_ref'])
        before = current['ref'] if current else None
        expected = None
        if request['route_base_state'] == 'present':
            if request['expected_route_ref'] is None:
                raise ValueError('Present routing requires an exact previous policy reference')
            prior = store.get(request['expected_route_ref'])
            if prior.get('kind') != 'route' or prior['backend_ref'] != self.backend_ref or prior['service_ids'] != [request['service_id']]:
                raise ValueError('Previous policy belongs to another backend or business')
            prior_config = store.get(prior['configuration_ref'], 'r3-http-route-configuration-v1')
            expected = prior_config['content']['runtime_route_ref']
        elif request['route_base_state'] != 'absent' or request['expected_route_ref'] is not None:
            raise ValueError('Unknown or inconsistent routing baseline cannot be overwritten')
        if before != expected:
            raise ValueError('Runtime route changed since the expected policy was observed')
        self.engine.target(endpoint)
        # Recheck the dispatch after I/O; a readiness call cannot extend its deadline.
        authorize_test_change(store, request, 'install_route', resource_ref)
        attempt.begin(resource_ref, resource['state_ref'])
        try:
            actual = self.engine.install(request['binding_ref'], endpoint, config['detected_types'],
                base_state=request['route_base_state'], expected_ref=expected, owner_ref=context['ref'],
                before_write=lambda: authorize_test_change(store, request, 'install_route', resource_ref))
        except ValueError as error:
            # The engine's validation/CAS/guard errors all precede its atomic
            # route-pointer write. Retain the attempted task without replaying it.
            rejected = store.put({'version': 'r3-http-route-write-rejection-v1',
                'request_ref': request['ref'], 'reason': str(error), 'runtime_pointer_written': False,
                'recorded_at': now()})
            return FunctionOutcome(None, [rejected['ref']], status='failed', change_state='none',
                                   error={'code': type(error).__name__, 'message': str(error)})
        observed = self.engine.current(request['binding_ref'])
        if observed is None or observed['ref'] != actual['ref']:
            raise RuntimeError('Route installation could not be confirmed against the current runtime pointer')
        compiled = store.put({'version': 'r3-http-route-configuration-v1',
            'schema': {'type': 'object', 'properties': {'runtime_route_ref': {'const': actual['ref']}},
                       'required': ['runtime_route_ref'], 'additionalProperties': False},
            'content': {'runtime_route_ref': actual['ref']}, 'evidence_refs': [actual['ref']]})
        verified = store.put({'version': 'r3-http-route-installation-evidence-v1',
            'request_ref': request['ref'], 'backend_ref': self.backend_ref,
            'generation_ref': self.engine.generation_ref, 'runtime_route_ref': actual['ref'],
            'configuration_ref': compiled['ref'], 'observed_at': now(),
            'effective_for': actual['effective_for']})
        policy = store.put({'policy_id': 'http-route-' + request['binding_ref'].split(':')[-1][:24],
            'kind': 'route', 'backend_ref': self.backend_ref, 'service_ids': [request['service_id']],
            'session_refs': selector['session_refs'], 'flow_ids': [],
            'instance_ids': [target['instance_id']] if target['instance_id'] is not None else [],
            'configuration_ref': compiled['ref'], 'state': 'installed', 'operation_ref': None,
            'observed_at': verified['observed_at'], 'evidence_refs': [verified['ref'], actual['ref']]})
        return FunctionOutcome({'route': policy, 'target_endpoint_ref': request['target_endpoint_ref'],
            'forwarding': {'status': 'not_verified', 'flow_ids': [], 'endpoint_ref': request['target_endpoint_ref'],
                           'measurement_ref': None, 'evidence_refs': [verified['ref']]}},
            [verified['ref'], actual['readiness_ref']], status='completed', change_state='changed')
