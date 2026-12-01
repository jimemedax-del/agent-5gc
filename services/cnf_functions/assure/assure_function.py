"""Native assurance interface and owned-policy journal, without planning logic.

The public modes are assess/apply. Withdrawal is an operator recovery operation,
separate from the public function contract. All writes hold the existing shared
experiment window and serialize against this instance's exact policy heads.
"""
import threading
from contextlib import closing

from services.cnf_functions.assure.assure_targets import native_rates, numeric_targets, selected_source, whole_kbps
from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import check_profile, exact, now, strings, validate_request
from services.cnf_functions.common.function_mutations import FunctionOutcome, authorize_test_change
from services.cnf_functions.assure.native_qos_backend import require_window

FIELDS = {'mode', 'binding_ref', 'scope', 'target_source', 'targets', 'backend_ref',
          'backend', 'profile_ref', 'profile', 'policy_base_state', 'expected_policy_refs'}


class AssureEngine:
    def __init__(self, store, backend, profile, backend_ref, foundation_ref, callback):
        self.store, self.backend, self.profile = store, backend, profile
        self.backend_ref, self.foundation_ref, self.callback = backend_ref, foundation_ref, callback
        self.lock = threading.RLock()
        self.projection = store.get(backend_ref, 'r3-native-assure-backend-v1')['content']
        self.generation_ref = self.projection['generation_ref']
        with closing(store.connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS assure_bindings(
                    binding_ref TEXT PRIMARY KEY, service_id TEXT UNIQUE, session_ref TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS assure_heads(
                    binding_ref TEXT PRIMARY KEY, public_ref TEXT UNIQUE, private_ref TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS assure_withdrawals(
                    task_id TEXT PRIMARY KEY, request_ref TEXT, result_ref TEXT);
            ''');db.commit()

    def observe(self):
        observed = self.backend.observe()
        if observed['generation']['ref'] != self.generation_ref:
            raise ValueError('Native backend generation changed; reconcile the original instance')
        return observed

    def inventory(self, observed):
        """Prove negative state from the qualified baseline plus every owned head.

        Any foreign/stale queue or unresolved write blocks installation. A query
        failure is never treated as an empty policy inventory.
        """
        baseline = self.store.get(self.foundation_ref, 'r3-native-assure-foundation-v1')['content']
        if baseline['generation_ref'] != self.generation_ref:
            raise ValueError('Qualified native foundation belongs to another generation')
        classes = {c['class_id']: dict(c) for c in baseline['classes']}
        with closing(self.store.connect()) as db:
            heads = db.execute('SELECT binding_ref,public_ref,private_ref FROM assure_heads').fetchall()
            attempts = db.execute("SELECT policy_ref FROM native_attempts WHERE stage NOT IN ('withdrawn','rejected')").fetchall()
        if {row[0] for row in attempts} != {row[2] for row in heads} or any(row[0] is None for row in attempts):
            raise ValueError('An unresolved native attempt requires reconciliation before any new write')
        for _, _, ref in heads:
            policy = self.store.get(ref, 'r3-native-installed-policy-v1')['content']
            leaf = policy['class']
            if leaf['class_id'] in classes or leaf['parent'] not in classes:
                raise ValueError('Owned queue overlaps the qualified foundation')
            classes[leaf['class_id']] = leaf
            classes[leaf['parent']]['rate_kbps'] += policy['gbr_kbps']
            if self.backend.query(ref)['content']['state'] != 'installed':
                raise ValueError('An owned PCF/queue policy is no longer completely installed')
        canonical = lambda rows: sorted(rows, key=lambda c: c['class_id'])
        if canonical(list(classes.values())) != canonical(observed['classes']):
            raise ValueError('Native queue inventory contains an unmanaged, stale or changed allocation')
        return private_record(self.store, 'r3-native-assure-inventory-v1', {
            'generation_ref': self.generation_ref, 'foundation_ref': self.foundation_ref,
            'heads': [list(row) for row in heads], 'observation_ref': observed['observation']['ref'],
            'complete_for_registered_native_queue_domain': True, 'observed_at': now()},
            [self.foundation_ref, observed['observation']['ref'], *[r[1] for r in heads]])

    def binding(self, ref, service_id, observed):
        binding = self.store.get(ref, 'r3-native-assure-binding-v1')['content']
        exact(binding, {'service_id', 'session_ref', 'sm_context_urn', 'supi', 'ue_ipv4',
                        'policy_resource_ref', 'owner_evidence_ref'})
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT service_id,session_ref FROM assure_bindings WHERE binding_ref=?', (ref,)).fetchone()
        if row != (service_id, binding['session_ref']) or binding['service_id'] != service_id:
            raise ValueError('Binding is not this instance\'s exclusive registered business/session')
        actual = self.backend.session(observed, binding['sm_context_urn'])
        if actual['session_ref'] != binding['session_ref'] or actual['body']['Supi'] != binding['supi'] or actual['body']['PDUAddress'] != binding['ue_ipv4']:
            raise ValueError('Business binding no longer matches the exact active PDU lifetime')
        return binding, actual

    def register_binding(self, service_id, urn, basis_ref):
        with self.lock:
            basis = self.store.get(basis_ref)
            if basis.get('mode') != 'observed' or basis.get('dispatchable') is False:
                raise ValueError('A controlled observed business ownership basis is required')
            if not isinstance(service_id, str) or not service_id:
                raise ValueError('Business identity is required')
            observed = self.observe();inventory = self.inventory(observed)
            session = self.backend.session(observed, urn)
            with closing(self.store.connect()) as db:
                prior = db.execute('SELECT binding_ref,service_id,session_ref FROM assure_bindings WHERE service_id=? OR session_ref=?',
                                   (service_id, session['session_ref'])).fetchall()
            if prior:
                if len(prior) == 1 and prior[0][1:] == (service_id, session['session_ref']):
                    return self.store.get(prior[0][0])
                raise ValueError('Native selector/session is exclusively registered to another business')
            resource = private_record(self.store, 'r3-native-policy-resource-v1', {
                'service_id': service_id, 'session_ref': session['session_ref'],
                'generation_ref': self.generation_ref, 'source_ipv4': '192.168.244.128'})
            binding = private_record(self.store, 'r3-native-assure-binding-v1', {
                'service_id': service_id, 'session_ref': session['session_ref'], 'sm_context_urn': urn,
                'supi': session['body']['Supi'], 'ue_ipv4': session['body']['PDUAddress'],
                'policy_resource_ref': resource['ref'], 'owner_evidence_ref': basis_ref},
                [basis_ref, resource['ref'], session['evidence_ref'], inventory['ref']])
            with closing(self.store.connect()) as db:
                db.execute('INSERT INTO assure_bindings VALUES(?,?,?)',
                           (binding['ref'], service_id, session['session_ref']));db.commit()
            return binding

    def release_binding(self, binding_ref, service_id, window):
        with self.lock:
            require_window(window)
            observed = self.observe();inventory = self.inventory(observed)
            self.binding(binding_ref, service_id, observed)
            if self.head(binding_ref):raise ValueError('Withdraw the owned policy before releasing its business binding')
            with closing(self.store.connect()) as db:
                db.execute('DELETE FROM assure_bindings WHERE binding_ref=? AND service_id=?', (binding_ref, service_id));db.commit()
            return private_record(self.store, 'r3-native-assure-binding-release-v1', {
                'binding_ref': binding_ref, 'service_id': service_id, 'state': 'released', 'observed_at': now()}, [inventory['ref']])

    def head(self, binding_ref):
        with closing(self.store.connect()) as db:
            return db.execute('SELECT public_ref,private_ref FROM assure_heads WHERE binding_ref=?', (binding_ref,)).fetchone()

    def public_policy(self, private, request, mapping):
        configuration = private_record(self.store, 'r3-native-assure-policy-configuration-v1', {
            'native_policy_ref': private['ref'], 'mapping_contract_ref': self.profile['mapping_contract_ref'],
            'rates': mapping, 'scope': request['scope'], 'target_source': request['target_source'],
            'target_paths': [t['path'] for t in request['targets']]}, [private['ref'], request['target_source']['ref']])
        policy = self.store.put({'policy_id': 'native-' + private['ref'].split(':')[-1][:24],
            'kind': 'native_qos', 'backend_ref': self.backend_ref, 'service_ids': [request['service_id']],
            'session_refs': request['scope']['session_refs'], 'flow_ids': None, 'instance_ids': None,
            'configuration_ref': configuration['ref'], 'state': 'installed', 'operation_ref': None,
            'observed_at': private['content']['observed_at'], 'evidence_refs': [private['ref']]})
        return policy

    def policies(self, binding_ref):
        head = self.head(binding_ref)
        if not head:return []
        original = self.store.get(head[0]);observed = self.backend.query(head[1])
        return [self.store.put({**{k: v for k, v in original.items() if k != 'ref'},
            'state': observed['content']['state'], 'observed_at': observed['content']['observed_at'],
            'evidence_refs': [original['ref'], observed['ref']]})]

    def withdraw(self, request):
        exact(request, {'version', 'ref', 'task_id', 'binding_ref', 'policy_ref', 'service_id',
                        'backend_ref', 'generation_ref', 'owner_ref', 'window', 'rule_refs'})
        if request['version'] != 'r3-native-assure-withdraw-request-v1':
            raise ValueError('Unknown operator withdrawal request version')
        self.store.put(request)
        with self.lock:
            with closing(self.store.connect()) as db:
                prior = db.execute('SELECT request_ref,result_ref FROM assure_withdrawals WHERE task_id=?', (request['task_id'],)).fetchone()
            if prior:
                if prior[0] != request['ref']:raise ValueError('Withdrawal task is bound to another request')
                return self.store.get(prior[1]) if prior[1] else {'status': 'unknown', 'task_id': request['task_id'], 'replay_allowed': False}
            require_window(request['window'])
            if request['backend_ref'] != self.backend_ref or request['generation_ref'] != self.generation_ref:
                raise ValueError('Withdrawal targets another native backend generation')
            observed = self.observe();self.inventory(observed)
            self.binding(request['binding_ref'], request['service_id'], observed)
            head = self.head(request['binding_ref'])
            if not head or head[0] != request['policy_ref']:
                raise ValueError('Withdrawal baseline is not the exact owned policy head')
            policy = self.store.get(head[1])['content']
            if policy['owner_ref'] != request['owner_ref']:
                raise ValueError('Withdrawal must name the original policy dispatch owner')
            self.check_rules(request['rule_refs'])
            with closing(self.store.connect()) as db:
                db.execute('INSERT INTO assure_withdrawals VALUES(?,?,NULL)', (request['task_id'], request['ref']));db.commit()
            # A lost/failed withdrawal is reconciled; it is never repeated by task replay.
            proof = self.backend.withdraw(head[1], request['window'],
                before_write=lambda: require_window(request['window']))
            with closing(self.store.connect()) as db:
                db.execute('DELETE FROM assure_heads WHERE binding_ref=? AND public_ref=?', (request['binding_ref'], head[0]));db.commit()
            after = self.observe();inventory = self.inventory(after)
            result = private_record(self.store, 'r3-native-assure-withdraw-result-v1', {
                'request_ref': request['ref'], 'task_id': request['task_id'], 'policy_ref': head[0],
                'state': 'absent', 'released_kbps': proof['content']['released_kbps'],
                'observed_at': now()}, [proof['ref'], inventory['ref']])
            with closing(self.store.connect()) as db:
                db.execute('UPDATE assure_withdrawals SET result_ref=? WHERE task_id=?', (result['ref'], request['task_id']));db.commit()
            return result

    def check_rules(self, refs):
        exact(refs, {'compatibility', 'isolation', 'capacity', 'reclamation'})
        expected = self.store.get(self.profile['capability_contract_ref'])['preconditions']
        if set(refs.values()) != set(expected):raise ValueError('Required native rules are incomplete or changed')
        for kind, ref in refs.items():
            rule = self.store.get(ref, 'r3-controlled-rule-v1')
            if rule['kind'] != kind or rule['implementation_ref'] != self.profile['implementation_ref'] or rule['input_contract_ref'] != self.profile['input_contract_ref']:
                raise ValueError('Native rule belongs to another implementation/contract')


class AssureFunction:
    def __init__(self, engine):self.engine = engine

    @staticmethod
    def validate(request):
        validate_request(request, 'assure', FIELDS)
        if request['mode'] not in ('assess', 'apply'):raise ValueError('Unknown assurance mode')
        exact(request['scope'], {'kind', 'session_refs', 'flow_ids', 'selector_ref'})
        if request['scope']['kind'] not in ('business_aggregate', 'session_aggregate', 'selector_aggregate', 'flow'):
            raise ValueError('Unknown assurance scope')
        for field in ('session_refs', 'flow_ids'):
            if request['scope'][field] is not None:strings(request['scope'][field])
        if request['scope']['kind'] == 'flow' and request['scope']['flow_ids'] is not None and len(request['scope']['flow_ids']) != 1:
            raise ValueError('A known flow scope requires exactly one flow')
        exact(request['target_source'], {'kind', 'ref', 'intent_key'})
        if not isinstance(request['targets'], list):raise TypeError('Targets must be an array')
        paths = []
        for target in request['targets']:
            exact(target, {'path', 'capability_id'});paths.append(target['path'])
            if target['capability_id'] is not None and (not isinstance(target['capability_id'], str) or not target['capability_id']):
                raise ValueError('Invalid capability identity')
        strings(paths)
        for key in ('backend', 'profile'):
            if (request[key] is None) != (request[key + '_ref'] is None):
                raise ValueError('Reference and projection must be null or non-null together')
        if request['backend'] is not None:
            exact(request['backend'], {'runtime_bindings', 'implementation_ref', 'generation_ref', 'observed_at', 'evidence_refs'})
        state = request['policy_base_state'];refs = request['expected_policy_refs']
        if state == 'present':strings(refs, nonempty=True)
        elif state == 'absent':
            if refs != []:raise ValueError('Absent policy baseline requires []')
        elif state == 'unknown':
            if refs is not None:raise ValueError('Unknown policy baseline requires null')
        else:raise ValueError('Unknown policy baseline state')

    def execute(self, request, store, implementation_ref, attempt):
        with self.engine.lock:
            return self._execute(request, store, implementation_ref, attempt)

    def _execute(self, request, store, implementation_ref, attempt):
        engine = self.engine
        source, intent, prefix = selected_source(store, request['target_source'], request['service_id'])
        targets = numeric_targets(intent, prefix)
        if set(targets) != {t['path'] for t in request['targets']}:
            raise ValueError('The request must cover every explicit numeric source target exactly')
        profile = None
        if request['profile'] is not None:
            profile = check_profile(store, request, 'assure', {'mapping_contract_ref'})
            if profile['ref'] != engine.profile['ref'] or profile['implementation_ref'] != implementation_ref:
                raise ValueError('Selected assurance profile is not implemented by this instance')
        if request['backend'] is not None and (request['backend_ref'] != engine.backend_ref or request['backend'] != engine.projection):
            raise ValueError('Selected backend projection differs from the registered current generation')
        evidence = [source['ref']]
        missing, observed, binding, inventory, mapping = [], None, None, None, None
        try:
            observed = engine.observe();evidence.append(observed['observation']['ref'])
            inventory = engine.inventory(observed);evidence.append(inventory['ref'])
            if request['binding_ref'] is None:missing.append('No registered business/PDU binding')
            else:
                binding, session = engine.binding(request['binding_ref'], request['service_id'], observed)
                evidence.append(session['evidence_ref'])
            if request['scope']['kind'] != 'selector_aggregate':
                missing.append('This mapping does not prove equivalence to the requested aggregate or flow scope')
            elif binding:
                expected_selector = {'mode': 'source_to_session_downlink', 'session_ref': binding['session_ref'],
                    'sm_context_urn': binding['sm_context_urn'], 'source_ipv4': '192.168.244.128',
                    'protocol': 'ip', 'direction': 'downlink', 'backend_generation_ref': engine.generation_ref}
                if request['scope']['session_refs'] != [binding['session_ref']] or request['scope']['flow_ids'] is not None or request['scope']['selector_ref'] is None:
                    missing.append('Exact selector/session scope is incomplete')
                elif store.get(request['scope']['selector_ref'], 'r3-native-assure-selector-v1')['content'] != expected_selector:
                    missing.append('Selector does not match the current native mapping')
        except (ValueError, OSError, RuntimeError, KeyError) as error:
            missing.append(str(error))
        if profile is None:missing.append('No assurance profile selected')
        if request['backend'] is None:missing.append('No native backend selected')
        if targets and all(t['kind'] in ('min_mbps', 'max_mbps') and t['direction'] == 'downlink' for t in targets.values()) and observed:
            try:mapping = native_rates(targets, observed['observation']['content']['capacity_kbps'])
            except ValueError as error:missing.append(str(error))
        head = engine.head(request['binding_ref']) if binding else None
        if mapping and observed:
            releasable = store.get(head[1])['content']['gbr_kbps'] if head else 0
            if mapping['gbr_kbps'] > observed['observation']['content']['headroom_kbps'] + releasable:
                missing.append('Actual native reservation budget is insufficient, including maximum-only allocation cost')
        target_results = []
        for selected in request['targets']:
            target = targets[selected['path']];support, reason, capability_ref = 'unsupported', 'Outside this registered native assurance capability', None
            if target['kind'] in ('min_mbps', 'max_mbps') and target['direction'] == 'downlink':
                capability = 'native-dl-gbr' if target['kind'] == 'min_mbps' else 'native-dl-mbr'
                try:whole_kbps(target['value'])
                except ValueError:reason = 'Exact whole-kbps mapping is unavailable; no rounding is applied'
                else:
                    if selected['capability_id'] is None:
                        support, reason = 'unverified', 'No capability selected for this target'
                    elif selected['capability_id'] != capability:
                        reason = 'Selected capability does not implement this target'
                    elif request['scope']['kind'] != 'selector_aggregate':
                        reason = 'The registered source/PDU selector does not establish requested business/session/flow equivalence'
                    else:
                        support = 'conditions_missing' if missing else 'verified_supported'
                        reason = '; '.join(missing) if missing else 'Qualified native downlink mapping; effects require a separate measurement'
                        capability_ref = engine.profile['capability_contract_ref']
            elif target['kind'] in ('min_mbps', 'max_mbps') and target['direction'] is None:
                support, reason = 'conditions_missing', 'Bandwidth direction is not specified'
            target_results.append({'path': selected['path'], 'support': support, 'reason': reason,
                'capability_ref': capability_ref, 'evidence_refs': list(dict.fromkeys(evidence))})
        policies = engine.policies(request['binding_ref']) if binding and not missing else []
        result = {'target_results': target_results, 'policies': policies,
            'effective_scope': store.get(store.get(head[0])['configuration_ref'])['content']['scope'] if head and policies else None,
            'verification': [{'path': t['path'], 'status': 'not_verified', 'measurement_ref': None,
                              'evidence_refs': list(dict.fromkeys(evidence))} for t in request['targets']]}
        if request['mode'] == 'assess':return FunctionOutcome(result, list(dict.fromkeys(evidence)))
        if request['target_source']['kind'] == 'proposal_intent':raise ValueError('Proposal targets are assess-only')
        if not targets or missing or any(t['support'] != 'verified_supported' for t in target_results) or mapping is None:
            return FunctionOutcome(result, list(dict.fromkeys(evidence)), status='not_executed',
                error={'code': 'requirements_not_executable', 'message': 'No complete qualified target/scope/condition set; no native write started'})
        resource_ref = binding['policy_resource_ref']
        context, resource = authorize_test_change(store, request, 'install_policy', resource_ref)
        engine.check_rules(resource['rule_refs'])
        boundary = store.get(context['origin']['ref'])
        if request['target_source']['kind'] == 'controlled_test' and source['basis_ref'] != boundary['basis_ref']:
            raise ValueError('Experimental targets and dispatch must refer to the same prior basis')
        if request['target_source']['kind'] == 'business_intent' and context['accepted_intent_ref'] != source['ref']:
            raise ValueError('Accepted target snapshot differs from the exact dispatch intent')
        if resource['base_state'] != request['policy_base_state']:
            raise ValueError('Request and resource baseline states differ')
        state = store.get(resource['state_ref'])
        exact(state, {'ref', 'state', 'configuration_ref', 'runtime_identity_ref', 'observed_at', 'evidence_refs'})
        if state['state'] != resource['base_state'] or state['runtime_identity_ref'] != engine.generation_ref or inventory['ref'] not in state['evidence_refs']:
            # The dispatch inventory can precede this read; compare its actual
            # immutable contents below rather than refreshing old evidence.
            previous = [store.get(ref) for ref in state['evidence_refs']]
            prior_inventory = [r for r in previous if r.get('version') == 'r3-native-assure-inventory-v1']
            if state['state'] != resource['base_state'] or state['runtime_identity_ref'] != engine.generation_ref or len(prior_inventory) != 1 or prior_inventory[0]['content']['heads'] != inventory['content']['heads'] or prior_inventory[0]['content']['generation_ref'] != engine.generation_ref:
                raise ValueError('Resource baseline lacks current exact native inventory evidence')
        if head:
            if request['policy_base_state'] != 'present' or request['expected_policy_refs'] != [head[0]] or state['configuration_ref'] != store.get(head[0])['configuration_ref']:
                raise ValueError('Policy update does not name the exact current owned policy')
        elif request['policy_base_state'] != 'absent' or request['expected_policy_refs'] != [] or state['configuration_ref'] is not None:
            raise ValueError('Policy creation requires a verified empty exact baseline')
        window = store.get(boundary['basis_ref']).get('window')
        if window is None:raise ValueError('Controlled binding basis does not identify the actual held experiment window')
        require_window(window)
        def guard():
            require_window(window);authorize_test_change(store, request, 'install_policy', resource_ref)
            engine.binding(request['binding_ref'], request['service_id'], engine.observe())
        guard()
        attempt.begin(resource_ref, resource['state_ref'])
        if head:
            proof = engine.backend.withdraw(head[1], window, before_write=guard)
            attempt.evidence_refs.append(proof['ref'])
            with closing(store.connect()) as db:
                db.execute('DELETE FROM assure_heads WHERE binding_ref=? AND public_ref=?', (request['binding_ref'], head[0]));db.commit()
        private = engine.backend.apply(request['binding_ref'], binding, mapping['gbr_kbps'], mapping['mbr_kbps'],
            window, context['ref'], engine.callback, before_write=guard)
        policy = engine.public_policy(private, request, mapping)
        with closing(store.connect()) as db:
            db.execute('INSERT INTO assure_heads VALUES(?,?,?)', (request['binding_ref'], policy['ref'], private['ref']));db.commit()
        confirmed = engine.backend.query(private['ref'])
        if confirmed['content']['state'] != 'installed':raise RuntimeError('Actual native policy installation is incomplete')
        inventory = engine.inventory(engine.observe())
        result['policies'] = [policy];result['effective_scope'] = request['scope']
        return FunctionOutcome(result, [*dict.fromkeys(evidence), private['ref'], confirmed['ref'], inventory['ref']], change_state='changed')
