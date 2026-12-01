"""Steering dispatch/receipt tests; endpoint I/O is isolated from these unit cases."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import PROFILE, RecordStore
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.steer.http_steering import SteeringEngine
from services.cnf_functions.steer.steer_function import SteerFunction
from services.cnf_functions.steer.steer_profile import register


class SteerFunctionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = RecordStore(self.temp.name)
        self.profiles = register(self.store, 1024 * 1024)
        self.profile = self.profiles['file_transfer']
        self.owner = self.store.put({'version': 'unit-test-controller', 'scope': 'unit_no_cluster'})
        self.generation = self.store.put({'version': 'unit-test-generation', 'name': 'gateway'})['ref']
        self.backend = private_record(self.store, 'r3-http-steering-backend-v1', {'generation_ref': self.generation})
        self.engine = SteeringEngine(self.store, self.generation, ['127.0.0.1/32'], [19001], max_body_bytes=1024 * 1024)
        resource = self.store.put({'version': 'unit-owned-route-resource', 'owner': 'business-a'})
        self.resource = resource['ref']
        self.binding = self.store.put({'version': 'r3-http-business-binding-v1', 'service_id': 'business-a',
            'state': 'active', 'owner_evidence_ref': self.owner['ref'], 'route_resource_ref': self.resource})['ref']
        self.engine.register_binding('business-a', self.binding, secrets.token_hex(32))
        self.readiness = self.store.put({'version': 'unit-mocked-readiness', 'scope': 'not_live_evidence'})['ref']
        self.patcher = patch.object(self.engine, 'target', return_value=self.readiness)
        self.probe = self.patcher.start();self.addCleanup(self.patcher.stop)
        self.runtime = {'type': 'host_worker', 'host_ref': self.owner['ref'],
                        'worker_ref': self.generation, 'release_ref': self.profile['implementation_ref']}
        self.target = {'instance_id': None, 'location': 'unit-target', 'protocol': 'HTTP', 'address': '127.0.0.1',
            'port': 19001, 'runtime_bindings': [self.runtime], 'state': 'ready',
            'observed_at': datetime.now(timezone.utc).isoformat(), 'evidence_refs': [self.readiness]}
        self.target_record = private_record(self.store, 'r3-http-target-endpoint-v1',
            {'endpoint': self.target, 'http': {'path': '/payload', 'generation_ref': self.generation}})
        self.instance = MutatingFunctionInstance(self.store, self.profile['implementation_ref'], 'steer',
            SteerFunction(self.engine, self.backend['ref']))

    def request(self, *, task='unit-steer', baseline='absent', expected=None, expired=False, fixture=False):
        selected = {'mode': 'classification_rule', 'service_id': 'business-a', 'binding_ref': self.binding,
            'session_refs': None, 'flow_ids': [], 'backend_ref': self.backend['ref'], 'generation_ref': self.generation}
        selector = private_record(self.store, 'r3-http-steering-selector-v1', selected)
        projection = {'version': 'r3-steer-request-v1', 'task_id': task, 'operation_id': 'unit-operation',
            'service_id': 'business-a', 'binding_ref': self.binding, 'flow_ids': [], 'classification_refs': [],
            'selector_ref': selector['ref'], 'selector': selected, 'target_endpoint_ref': self.target_record['ref'],
            'target_endpoint': self.target, 'profile_ref': self.profile['ref'],
            'profile': {k: self.profile[k] for k in PROFILE}, 'route_base_state': baseline, 'expected_route_ref': expected}
        at = datetime.now(timezone.utc)
        expiry = (at + timedelta(minutes=-1 if expired else 10)).isoformat()
        observed = self.store.put({'version': 'r3-observation-v1', 'mode': 'observed',
            'observed_at': at.isoformat(), 'expires_at': (at + timedelta(minutes=20)).isoformat(),
            **{k: {'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [], 'issues': ['unit_fixture']}
               for k in ['nodes', 'instances', 'ue_sessions', 'service_bindings', 'policies', 'capacity']},
            'issues': ['Unit dispatch verification, not cluster qualification']})
        rules = {kind: None for kind in ['compatibility', 'isolation', 'capacity', 'reclamation']}
        for ref in self.store.get(self.profile['capability_contract_ref'])['preconditions']:
            rules[self.store.get(ref)['kind']] = ref
        scope = self.store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': None,
            'observation_ref': observed['ref'], 'impact_service_ids': ['business-a'], 'evidence_refs': [self.owner['ref']],
            'resources': [{'resource_ref': self.resource, 'kind': 'route', 'base_state': baseline, 'state_ref': None,
                'owner_service_ids': ['business-a'], 'dependent_service_ids': [],
                'allowed_actions': ['create', 'update'], 'rule_refs': rules, 'evidence_refs': [self.owner['ref']]}]})
        basis = self.store.put({'version': 'unit-controlled-basis', 'mode': 'fixture' if fixture else 'observed',
                                'scope': 'unit_fixture_no_cluster'})
        boundary = self.store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'],
            'purpose': 'capability', 'deferred_steps': [], 'allowed_requests': [projection],
            'resource_scope_ref': scope['ref'], 'impact_service_ids': ['business-a'], 'expires_at': expiry,
            'evidence_refs': [self.owner['ref']]})
        context = self.store.put({'version': 'r3-dispatch-context-v1', 'operation_id': 'unit-operation',
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': task,
            'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', 'install_route'],
            'resource_scope_ref': scope['ref'], 'impact_service_ids': ['business-a'], 'expires_at': expiry})
        return self.store.put({**projection, 'execution_context_ref': context['ref']})

    def test_standard_receipt_separates_installed_route_from_unmeasured_forwarding(self):
        request = self.request()
        value = self.instance.invoke(request)
        self.assertEqual(value['status'], 'completed', value)
        self.assertEqual(value['change_state'], 'changed')
        self.assertEqual(value['result']['route']['state'], 'installed')
        self.assertEqual(value['result']['forwarding']['status'], 'not_verified')
        self.assertIsNone(value['result']['forwarding']['measurement_ref'])
        self.assertEqual(self.instance.invoke(request), value)
        self.assertEqual(self.engine.current(self.binding)['owner_ref'], request['execution_context_ref'])

    def test_update_requires_exact_previous_policy_and_duplicate_does_not_repeat(self):
        first = self.instance.invoke(self.request())
        second = self.instance.invoke(self.request(task='update', baseline='present', expected=first['result']['route']['ref']))
        self.assertEqual(second['status'], 'completed', second)
        third = self.instance.invoke(self.request(task='stale-update', baseline='present', expected=first['result']['route']['ref']))
        self.assertEqual(third['status'], 'not_executed')
        current_config = self.store.get(second['result']['route']['configuration_ref'])['content']['runtime_route_ref']
        self.assertEqual(self.engine.current(self.binding)['ref'], current_config)

    def test_missing_context_cannot_install_a_route(self):
        request = self.request()
        request = self.store.put({**{k: v for k, v in request.items() if k != 'ref'}, 'execution_context_ref': None})
        value = self.instance.invoke(request)
        self.assertEqual((value['status'], value['change_state']), ('not_executed', 'none'))
        self.assertIsNone(self.engine.current(self.binding))

    def test_fixture_or_expired_dispatch_never_reaches_readiness_or_write(self):
        for flag in ['fixture', 'expired']:
            value = self.instance.invoke(self.request(task=flag, **{flag: True}))
            self.assertEqual((value['status'], value['change_state']), ('not_executed', 'none'))
            self.assertIsNone(self.engine.current(self.binding))
        self.probe.assert_not_called()

    def test_context_that_expires_during_readiness_is_rechecked_at_write(self):
        request = self.request()
        context = self.store.get(request['execution_context_ref'])
        clock = [datetime.now(timezone.utc).isoformat()]
        count = [0]
        def readiness(_):
            count[0] += 1
            if count[0] == 2:
                clock[0] = (datetime.fromisoformat(context['expires_at']) + timedelta(seconds=1)).isoformat()
            return self.readiness
        self.probe.side_effect = readiness
        with patch('services.cnf_functions.common.function_mutations.now', side_effect=lambda: clock[0]):
            value = self.instance.invoke(request)
        self.assertEqual((value['status'], value['change_state']), ('failed', 'none'), value)
        self.assertIsNone(self.engine.current(self.binding))

    def test_interrupted_mutation_claim_is_not_replayed(self):
        request = self.request()
        with closing(self.store.connect()) as db:
            db.execute('INSERT INTO tasks VALUES(?,?,?,NULL)', (request['task_id'], request['ref'], 'running'))
            db.commit()
        value = self.instance.invoke(request)
        self.assertEqual(value['status'], 'unknown')
        self.assertIsNone(self.engine.current(self.binding))
        self.probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
