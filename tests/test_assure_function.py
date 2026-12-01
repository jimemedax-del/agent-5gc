"""Assurance semantics and mutation boundaries with a deliberately fake actuator.

These tests exercise the real adapter/journal; they do not qualify native QoS.
Actual PFCP/class/receiver checks are separate live experiments.
"""
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import patch

from services.cnf_functions.assure.assure_function import AssureEngine, AssureFunction
from services.cnf_functions.assure.assure_instance import current
from services.cnf_functions.assure.assure_profile import register
from services.cnf_functions.assure.assure_targets import (
    native_rates,
    numeric_targets,
    selected_source,
)
from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import PROFILE, RecordStore, now
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance


class FakeBackend:
    """No network calls, native scheduling or evidence generation."""
    def __init__(self, store):
        self.store = store;self.calls = [];self.counter = 0;self.fail_apply = False
        self.generation = private_record(store, 'unit-generation', {'name': 'fake-not-live'})
        self.classes = [{'class_id': '1:fffe', 'parent': None, 'rate_kbps': 10000, 'ceil_kbps': 10000},
            {'class_id': '1:1', 'parent': '1:fffe', 'rate_kbps': 1, 'ceil_kbps': 10000},
            {'class_id': '1:10', 'parent': '1:1', 'rate_kbps': 1, 'ceil_kbps': 10000}]
        self.present = set()
        with closing(store.connect()) as db:
            db.execute('CREATE TABLE native_attempts(attempt_ref TEXT PRIMARY KEY,binding_ref TEXT,service_id TEXT,uri TEXT,stage TEXT,policy_ref TEXT)');db.commit()
    def observe(self):
        committed = sum(c['rate_kbps'] for c in self.classes if c['parent'] == '1:fffe')
        return {'generation': self.generation, 'classes': deepcopy(self.classes),
            'observation': private_record(self.store, 'unit-native-observation', {'capacity_kbps': 10000,
                'headroom_kbps': 10000 - committed, 'committed_kbps': committed, 'observed_at': now()})}
    def session(self, observed, urn):
        evidence = self.store.put({'version': 'unit-session', 'urn': urn})
        return {'session_ref': evidence['ref'], 'evidence_ref': evidence['ref'], 'sm_context_urn': urn,
                'body': {'Supi': 'imsi-unit', 'PDUAddress': '192.0.2.2'}}
    def apply(self, binding_ref, binding, gbr, mbr, window, owner, callback, before_write=None):
        before_write();self.calls.append(('apply', gbr, mbr))
        if self.fail_apply:raise RuntimeError('deliberate actuator failure; no rollback claim')
        self.counter += 1
        leaf = {'class_id': '1:' + str(100 + self.counter), 'parent': '1:1', 'rate_kbps': gbr, 'ceil_kbps': mbr}
        policy = private_record(self.store, 'r3-native-installed-policy-v1', {'binding_ref': binding_ref,
            'binding': binding, 'owner_ref': owner, 'class': leaf, 'gbr_kbps': gbr, 'mbr_kbps': mbr,
            'generation_ref': self.generation['ref'], 'observed_at': now()})
        self.present.add(policy['ref']);self.classes.append(leaf);self.classes[1]['rate_kbps'] += gbr
        with closing(self.store.connect()) as db:
            db.execute('INSERT INTO native_attempts VALUES(?,?,?,?,?,?)', ('unit-' + str(self.counter), binding_ref,
                binding['service_id'], 'unit-uri', 'installed', policy['ref']));db.commit()
        return policy
    def query(self, ref):
        return private_record(self.store, 'r3-native-policy-observation-v1', {
            'state': 'installed' if ref in self.present else 'absent', 'observed_at': now()})
    def withdraw(self, ref, window, before_write=None):
        if before_write:before_write()
        self.calls.append(('withdraw', ref));policy = self.store.get(ref)['content']
        self.present.remove(ref);self.classes = [c for c in self.classes if c['class_id'] != policy['class']['class_id']]
        self.classes[1]['rate_kbps'] -= policy['gbr_kbps']
        with closing(self.store.connect()) as db:
            db.execute("UPDATE native_attempts SET stage='withdrawn' WHERE policy_ref=?", (ref,));db.commit()
        return private_record(self.store, 'unit-withdrawal', {'released_kbps': policy['gbr_kbps']})


class AssureTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory();self.addCleanup(directory.cleanup)
        self.store = RecordStore(directory.name);self.native = FakeBackend(self.store)
        evidence = self.store.put({'version': 'unit-not-live-qualification', 'scope': 'offline-only'})
        self.profile = register(self.store, [evidence['ref']], {})
        self.backend = private_record(self.store, 'r3-native-assure-backend-v1', {
            'runtime_bindings': [], 'implementation_ref': self.profile['implementation_ref'],
            'generation_ref': self.native.generation['ref'], 'observed_at': now(), 'evidence_refs': [evidence['ref']]})
        foundation = private_record(self.store, 'r3-native-assure-foundation-v1', {
            'generation_ref': self.native.generation['ref'], 'classes': deepcopy(self.native.classes)})
        self.engine = AssureEngine(self.store, self.native, self.profile, self.backend['ref'], foundation['ref'], 'http://unit/native-events')
        self.basis = self.store.put({'version': 'unit-controlled-basis', 'mode': 'observed', 'scope': 'fake-actuator-only', 'window': {'unit': True}})
        self.binding = self.engine.register_binding('unit-business', 'urn:uuid:unit', self.basis['ref'])
        self.instance = MutatingFunctionInstance(self.store, self.profile['implementation_ref'], 'assure', AssureFunction(self.engine))
        for name in ('services.cnf_functions.assure.assure_function.require_window',):
            mock = patch(name);mock.start();self.addCleanup(mock.stop)

    def request(self, task='unit-assure', mode='apply', bandwidth=None, latency=None, scope_kind='selector_aggregate',
                expected=None, state=None, selected=True, expired=False, loss=None):
        snapshot = current(self.engine, self.binding['ref'], 'unit-business')
        if bandwidth is None:bandwidth = [{'direction': 'downlink', 'min_mbps': 6, 'max_mbps': 8}]
        source = self.store.put({'version': 'r3-assure-test-targets-v1', 'basis_ref': self.basis['ref'],
            'bandwidth_targets': bandwidth, 'latency_target': latency, 'packet_loss_target': loss})
        targets = numeric_targets(source, '')
        projection = {'version': 'r3-assure-request-v1', 'task_id': task, 'operation_id': 'unit-operation',
            'service_id': 'unit-business', 'mode': mode, 'binding_ref': self.binding['ref'],
            'scope': {'kind': scope_kind, 'session_refs': [self.binding['content']['session_ref']],
                'flow_ids': None, 'selector_ref': snapshot['selector']['ref']},
            'target_source': {'kind': 'controlled_test', 'ref': source['ref'], 'intent_key': None},
            'targets': [{'path': path, 'capability_id': 'native-dl-gbr' if target['kind'] == 'min_mbps' and target['direction'] == 'downlink'
                else 'native-dl-mbr' if target['kind'] == 'max_mbps' and target['direction'] == 'downlink' else None} for path, target in targets.items()],
            'backend_ref': self.backend['ref'] if selected else None, 'backend': self.backend['content'] if selected else None,
            'profile_ref': self.profile['ref'] if selected else None,
            'profile': {k: self.profile[k] for k in PROFILE | {'mapping_contract_ref'}} if selected else None,
            'policy_base_state': state or snapshot['state']['state'],
            'expected_policy_refs': expected if expected is not None else snapshot['expected_policy_refs']}
        at = datetime.now(timezone.utc);expiry = (at + timedelta(minutes=-1 if expired else 10)).isoformat()
        observed = self.store.put({'version': 'r3-observation-v1', 'mode': 'observed', 'expires_at': (at + timedelta(minutes=20)).isoformat()})
        rules = {self.store.get(ref)['kind']: ref for ref in self.store.get(self.profile['capability_contract_ref'])['preconditions']}
        resource = self.store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': None, 'observation_ref': observed['ref'],
            'impact_service_ids': ['unit-business'], 'evidence_refs': [self.basis['ref']],
            'resources': [{'resource_ref': self.binding['content']['policy_resource_ref'], 'kind': 'native_policy',
                'base_state': snapshot['state']['state'], 'state_ref': snapshot['state']['ref'], 'owner_service_ids': ['unit-business'],
                'dependent_service_ids': [], 'allowed_actions': ['create', 'update'], 'rule_refs': rules,
                'evidence_refs': [snapshot['inventory']['ref']]}]})
        boundary = self.store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': self.basis['ref'], 'purpose': 'capability',
            'deferred_steps': [], 'allowed_requests': [projection], 'resource_scope_ref': resource['ref'],
            'impact_service_ids': ['unit-business'], 'expires_at': expiry, 'evidence_refs': [self.basis['ref']]})
        context = self.store.put({'version': 'r3-dispatch-context-v1', 'operation_id': 'unit-operation',
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': task, 'request_projection': projection,
            'accepted_intent_ref': None, 'allowed_effects': ['read', 'install_policy'], 'resource_scope_ref': resource['ref'],
            'impact_service_ids': ['unit-business'], 'expires_at': expiry})
        return self.store.put({**projection, 'execution_context_ref': context['ref']})

    def change(self, request, **values):
        return self.store.put({**{k: v for k, v in request.items() if k != 'ref'}, **values})

    def test_installation_and_effects_are_separate_and_repeat_is_identical(self):
        request = self.request();receipt = self.instance.invoke(request)
        self.assertEqual(receipt['status'], 'completed', receipt)
        self.assertEqual(receipt['change_state'], 'changed')
        self.assertTrue(all(t['support'] == 'verified_supported' for t in receipt['result']['target_results']))
        self.assertTrue(all(v['status'] == 'not_verified' and v['measurement_ref'] is None for v in receipt['result']['verification']))
        self.assertEqual(receipt, self.instance.invoke(request));self.assertEqual(self.native.calls, [('apply', 6000, 8000)])

    def test_assess_is_read_only_and_null_candidates_are_allowed(self):
        request = self.request(mode='assess', selected=False)
        receipt = self.instance.invoke(request)
        self.assertEqual((receipt['status'], receipt['change_state']), ('completed', 'none'))
        self.assertTrue(all(t['support'] == 'conditions_missing' for t in receipt['result']['target_results']))
        self.assertEqual(self.native.calls, [])

    def test_unsupported_goals_are_preserved_and_block_the_whole_apply(self):
        request = self.request(latency={'limit_ms': 20, 'measurement': 'rtt', 'statistic': 'p95', 'path_ref': None},
                               loss={'limit_percent': 0, 'direction': 'downlink', 'path_ref': None})
        receipt = self.instance.invoke(request)
        self.assertEqual((receipt['status'], receipt['change_state']), ('not_executed', 'none'))
        self.assertEqual(len(receipt['result']['target_results']), 4)
        self.assertEqual([t['support'] for t in receipt['result']['target_results']][-2:], ['unsupported', 'unsupported'])
        self.assertEqual(self.native.calls, [])

    def test_cannot_omit_targets_or_use_duplicate_paths(self):
        request = self.request(mode='assess')
        omitted = self.instance.invoke(self.change(request, task_id='omitted', targets=request['targets'][:1]))
        self.assertEqual(omitted['status'], 'not_executed')
        with self.assertRaises(ValueError):self.instance.invoke(self.change(request, targets=request['targets'] * 2))

    def test_maximum_only_keeps_minimum_null_and_accounts_native_reservation(self):
        request = self.request(bandwidth=[{'direction': 'downlink', 'min_mbps': None, 'max_mbps': 4}])
        receipt = self.instance.invoke(request);self.assertEqual(receipt['status'], 'completed', receipt)
        rates = self.store.get(receipt['result']['policies'][0]['configuration_ref'])['content']['rates']
        self.assertIsNone(rates['requested_minimum_kbps']);self.assertEqual(rates['gbr_kbps'], 4000)
        self.assertEqual(rates['allocation_origin'], 'max_only_backend_requirement')

    def test_minimum_only_uses_actual_capacity_without_inventing_a_user_maximum(self):
        receipt = self.instance.invoke(self.request(bandwidth=[{'direction': 'downlink', 'min_mbps': 3, 'max_mbps': None}]))
        self.assertEqual(receipt['status'], 'completed', receipt)
        self.assertEqual(self.native.calls, [('apply', 3000, 10000)])
        rates = self.store.get(receipt['result']['policies'][0]['configuration_ref'])['content']['rates']
        self.assertIsNone(rates['requested_maximum_kbps'])

    def test_business_scope_is_never_silently_expanded_to_a_pdu_selector(self):
        receipt = self.instance.invoke(self.request(scope_kind='business_aggregate'))
        self.assertEqual(receipt['status'], 'not_executed')
        self.assertTrue(all(t['support'] == 'unsupported' for t in receipt['result']['target_results']))
        self.assertIsNone(receipt['result']['effective_scope']);self.assertEqual(self.native.calls, [])

    def test_update_requires_current_baseline_and_removes_then_creates(self):
        first = self.instance.invoke(self.request())
        stale = self.request(task='stale', expected=['sha256:' + '0' * 64])
        self.assertEqual(self.instance.invoke(stale)['status'], 'not_executed')
        update = self.request(task='update', bandwidth=[{'direction': 'downlink', 'min_mbps': 2, 'max_mbps': 5}])
        second = self.instance.invoke(update)
        self.assertEqual(second['status'], 'completed', second)
        self.assertEqual([c[0] for c in self.native.calls], ['apply', 'withdraw', 'apply'])
        self.assertNotEqual(first['result']['policies'][0]['ref'], second['result']['policies'][0]['ref'])

    def test_failed_replacement_does_not_claim_original_restored(self):
        self.instance.invoke(self.request());update = self.request(task='broken-update')
        self.native.fail_apply = True;receipt = self.instance.invoke(update)
        self.assertEqual((receipt['status'], receipt['change_state']), ('failed', 'unknown'))
        self.assertEqual(self.engine.head(self.binding['ref']), None)
        self.assertFalse(self.native.present)
        self.assertEqual(self.instance.invoke(update), receipt)

    def test_expired_dispatch_and_native_budget_cannot_start_a_write(self):
        expired = self.instance.invoke(self.request(expired=True))
        self.assertEqual(expired['status'], 'not_executed')
        too_large = self.instance.invoke(self.request(task='budget', bandwidth=[{'direction': 'downlink', 'min_mbps': None, 'max_mbps': 10}]))
        self.assertEqual(too_large['status'], 'not_executed');self.assertEqual(self.native.calls, [])

    def test_foreign_queue_or_unknown_attempt_is_not_an_empty_inventory(self):
        request = self.request()
        self.native.classes.append({'class_id': '1:999', 'parent': '1:1', 'rate_kbps': 5, 'ceil_kbps': 10})
        receipt = self.instance.invoke(request)
        self.assertEqual(receipt['status'], 'not_executed');self.assertEqual(self.native.calls, [])

    def test_interrupted_call_is_not_replayed(self):
        request = self.request()
        with closing(self.store.connect()) as db:
            db.execute('INSERT INTO tasks VALUES(?,?,?,NULL)', (request['task_id'], request['ref'], 'running'));db.commit()
        self.assertEqual(self.instance.invoke(request)['status'], 'unknown');self.assertEqual(self.native.calls, [])

    def test_owned_withdrawal_is_idempotent_and_frees_the_registration(self):
        request = self.request();receipt = self.instance.invoke(request)
        rules = {self.store.get(ref)['kind']: ref for ref in self.store.get(self.profile['capability_contract_ref'])['preconditions']}
        withdrawal = self.store.put({'version': 'r3-native-assure-withdraw-request-v1', 'task_id': 'unit-withdraw',
            'binding_ref': self.binding['ref'], 'policy_ref': receipt['result']['policies'][0]['ref'], 'service_id': 'unit-business',
            'backend_ref': self.engine.backend_ref, 'generation_ref': self.engine.generation_ref,
            'owner_ref': request['execution_context_ref'], 'window': {'unit': True}, 'rule_refs': rules})
        result = self.engine.withdraw(withdrawal)
        self.assertEqual(result['content']['state'], 'absent');self.assertEqual(result['content']['released_kbps'], 6000)
        self.assertEqual(self.engine.withdraw(withdrawal), result)
        self.engine.release_binding(self.binding['ref'], 'unit-business', {'unit': True})
        with closing(self.store.connect()) as db:self.assertEqual(db.execute('SELECT count(*) FROM assure_bindings').fetchone()[0], 0)

    def test_same_ue_cannot_be_registered_as_two_independent_businesses(self):
        with self.assertRaises(ValueError):self.engine.register_binding('second-business', 'urn:uuid:unit', self.basis['ref'])

    def test_source_paths_and_exact_quantum_remain_distinct(self):
        intent = {'service_id': 'unit-business', 'bandwidth_targets': [{'direction': 'downlink', 'min_mbps': 1, 'max_mbps': None}],
                  'latency_target': None, 'packet_loss_target': None}
        accepted = self.store.put({'kind': 'intent_snapshot', 'session_id': 'unit-conversation', 'intent': intent})
        _, selected, prefix = selected_source(self.store, {'kind': 'business_intent', 'ref': accepted['ref'], 'intent_key': None}, 'unit-business')
        self.assertIn('/intent/bandwidth_targets/0/min_mbps', numeric_targets(selected, prefix))
        proposal = self.store.put({'version': 'r3-normalized-proposal-v1', 'requests': [{'intent_key': 'x', 'request': intent}]})
        _, selected, prefix = selected_source(self.store, {'kind': 'proposal_intent', 'ref': proposal['ref'], 'intent_key': 'x'}, 'unit-business')
        self.assertIn('/requests/0/request/bandwidth_targets/0/min_mbps', numeric_targets(selected, prefix))
        with self.assertRaises(ValueError):native_rates({'x': {'kind': 'min_mbps', 'direction': 'downlink', 'value': .0001}}, 10000)


if __name__ == '__main__':unittest.main()
