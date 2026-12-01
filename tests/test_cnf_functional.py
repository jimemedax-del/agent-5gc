"""R3 draft function decisions: binding, intent preservation and no deployment."""
import copy
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import json
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError
from services.cnf_agent.runtime.functional import (CATALOG, FunctionalWorkflow, FunctionalFixtureReader,
    messages_ref, validate_proposal, preview_proposal)
from services.cnf_agent.runtime.functional_contracts import (FunctionCatalog, FunctionalObservation,
    FunctionalProposal, FunctionalReply, FunctionalSession, FunctionalCheckInput)
from services.cnf_agent.runtime.memory import Memory
from services.cnf_agent.runtime.schemas import Message, Phase, Session, fingerprint
from services.cnf_agent.legacy.trace import summary

NOW = datetime(2026, 11, 19, 14, tzinfo=timezone.utc)


def case():
    catalog = FunctionCatalog.model_validate_json(CATALOG.read_text(encoding='utf-8'))
    messages = (Message(id='m1', text='UE1 运行视频业务；UE2 运行大文件传输。'),)
    observation = FunctionalObservation(ref='live-state', observed_at=NOW, expires_at=NOW + timedelta(seconds=120),
        mode='fixture', node_names=('lhm-virtual-machine', 'worker-upf', 'ran-test'), ready=True)
    proposal = {'messages_ref': messages_ref(messages), 'catalog_ref': fingerprint(catalog),
        'observation_ref': observation.ref, 'requests': [], 'chains': []}
    for slot, business, quote in [('ue1', 'video', 'UE1 运行视频业务'), ('ue2', 'large_transfer', 'UE2 运行大文件传输')]:
        proposal['requests'].append({'service_id': slot + '-service', 'user_slot': slot, 'business': business,
            'sources': {key: {'message_id': 'm1', 'quote': quote} for key in ('user_slot', 'business')}})
        ids = ['traffic-identification', 'business-steering'] + (['edge-video-processing'] if business == 'video' else []) + ['native-qos-assurance']
        proposal['chains'].append({'service_id': slot + '-service', 'functions': [
            {'function_id': name, 'node': 'ran-test' if name == 'edge-video-processing' else 'lhm-virtual-machine',
             'destination': ('edge' if business == 'video' else 'core') if name == 'business-steering' else None,
             'activation': 'deferred' if name == 'native-qos-assurance' else 'planned'} for name in ids]})
        proposal['chains'][-1]['functions'][1]['destination'] = 'edge' if business == 'video' else 'core'
    return catalog, messages, observation, proposal


class FunctionDraftTests(unittest.TestCase):
    def evaluate(self, value, messages=None, observation=None, now=NOW):
        catalog, original, observed, _ = case()
        return validate_proposal(FunctionalProposal.model_validate_json(json.dumps(value)),
                                 messages or original, catalog, observation or observed, now)

    def test_two_businesses_have_different_function_instances(self):
        _, _, _, value = case()
        result = self.evaluate(value)
        self.assertEqual(result.status, 'valid_draft')
        self.assertFalse(result.executable)
        self.assertFalse(result.native_guarantee_verified)
        self.assertTrue(any('traffic-identification' in item for item in result.pending))
        self.assertTrue(any('夹具' in item for item in result.pending))

    def test_wrong_order_omission_and_video_on_transfer_rejected(self):
        for change in ('swap', 'omit', 'add_video'):
            _, _, _, value = case()
            if change == 'swap':
                value['chains'][0]['functions'].reverse()
            elif change == 'omit':
                del value['chains'][0]['functions'][2]
            else:
                value['chains'][1]['functions'].insert(2, copy.deepcopy(value['chains'][0]['functions'][2]))
            self.assertEqual(self.evaluate(value).status, 'rejected')

    def test_foreign_function_node_or_native_activation_rejected(self):
        for field, changed in [('function_id', 'arbitrary-shell'), ('node', 'worker-upf'), ('activation', 'planned')]:
            _, _, _, value = case()
            value['chains'][0]['functions'][-1][field] = changed
            self.assertEqual(self.evaluate(value).status, 'rejected')

    def test_all_three_bindings_and_expiration_are_enforced(self):
        for field in ('messages_ref', 'catalog_ref', 'observation_ref'):
            _, _, _, value = case(); value[field] = 'stale'
            self.assertEqual(self.evaluate(value).status, 'rejected')
        _, _, _, value = case()
        for now in (NOW - timedelta(seconds=1), NOW + timedelta(seconds=120)):
            self.assertEqual(self.evaluate(value, now=now).status, 'rejected')

    def test_cross_user_or_invented_citations_are_rejected(self):
        for quote in ('UE2 运行大文件传输', 'UE1 未说过的低时延视频'):
            _, _, _, value = case(); value['requests'][0]['sources']['business']['quote'] = quote
            self.assertEqual(self.evaluate(value).status, 'rejected')

    def test_missing_user_and_unsupported_goal_are_not_executable(self):
        _, _, _, value = case()
        value['requests'][0]['user_slot'] = None
        del value['requests'][0]['sources']['user_slot']
        self.assertEqual(self.evaluate(value).status, 'clarify')
        _, _, _, value = case()
        value['unsupported_goals'] = [{'message_id': 'm1', 'quote': 'UE1 运行视频业务'}]
        self.assertEqual(self.evaluate(value).status, 'clarify')

    def test_duplicate_or_additional_service_is_rejected(self):
        _, _, _, value = case(); value['chains'][1]['service_id'] = value['chains'][0]['service_id']
        self.assertEqual(self.evaluate(value).status, 'rejected')
        _, _, _, value = case(); value['chains'][1]['service_id'] = 'unrequested'
        self.assertEqual(self.evaluate(value).status, 'rejected')

    def test_unknown_sla_has_no_default_and_numeric_role_is_preserved(self):
        catalog, _, observation, value = case()
        text = 'UE1 视频至少 0.01 Gbps；UE2 大文件传输。'
        messages = (Message(id='m1', text=text),)
        value['messages_ref'] = messages_ref(messages)
        for request, quote in zip(value['requests'], ['UE1 视频至少 0.01 Gbps', 'UE2 大文件传输']):
            request['sources'] = {key: {'message_id': 'm1', 'quote': quote} for key in ('user_slot', 'business')}
        request = value['requests'][0]
        request['min_bandwidth_mbps'] = 10.0
        request['sources']['min_bandwidth_mbps'] = {'message_id': 'm1', 'quote': 'UE1 视频至少 0.01 Gbps'}
        parsed = FunctionalProposal.model_validate_json(json.dumps(value))
        self.assertIsNone(parsed.requests[0].max_latency_ms)
        self.assertEqual(validate_proposal(parsed, messages, catalog, observation, NOW).status, 'valid_draft')
        request['min_bandwidth_mbps'] = 20.0
        self.assertEqual(self.evaluate(value, messages=messages).status, 'rejected')

    def test_extra_yaml_and_sourced_defaults_fail_contract(self):
        _, _, _, value = case(); value['yaml'] = 'kind: Deployment'
        with self.assertRaises(ValidationError): FunctionalProposal.model_validate_json(json.dumps(value))

    def test_model_cannot_silently_drop_explicit_metric(self):
        _, _, _, value = case()
        messages = (Message(id='m1', text='UE1 视频最低带宽 10 Mbps，时延不超过 20 ms；UE2 大文件传输。'),)
        value['messages_ref'] = messages_ref(messages)
        for request, quote in zip(value['requests'], ['UE1 视频', 'UE2 大文件传输']):
            request['sources'] = {key: {'message_id': 'm1', 'quote': quote} for key in ('user_slot', 'business')}
        result = self.evaluate(value, messages=messages)
        self.assertEqual(result.status, 'clarify')
        self.assertTrue(any('min_bandwidth_mbps' in item for item in result.issues))
        self.assertTrue(any('max_latency_ms' in item for item in result.issues))
        _, _, _, value = case(); value['requests'][0]['max_latency_ms'] = 10.0
        with self.assertRaises(ValidationError): FunctionalProposal.model_validate_json(json.dumps(value))

    def test_actual_memory_workflow_and_summary_do_not_invoke_executor(self):
        catalog, messages, observation, value = case()
        provider, tools = Mock(), Mock()
        tools.inspect_network.return_value = observation
        provider.propose_functions.return_value = FunctionalReply(proposal=FunctionalProposal.model_validate_json(json.dumps(value)), tokens=100)
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder) / 'test.sqlite') as memory:
            workflow = FunctionalWorkflow(memory, provider, tools, catalog, now=lambda: NOW)
            session = workflow.create()
            session = workflow.advance(session.id, messages[0].text)
            self.assertIsInstance(memory.load(session.id), FunctionalSession)
            self.assertEqual(session.phase, Phase.READ_ONLY_COMPLETE)
            self.assertEqual(session.usage.experiments, 0)
            self.assertEqual(session.usage.tokens, 100)
            self.assertIn('可执行=False', summary(session))
            self.assertEqual(len(memory.load(session.id).deployment_preview.services), 2)
            tools.execute_experiment.assert_not_called()

    def test_omitted_user_is_not_accepted_as_a_complete_proposal(self):
        _, _, _, value = case()
        value['requests'].pop(); value['chains'].pop()
        result = self.evaluate(value)
        self.assertEqual(result.status, 'clarify')
        self.assertTrue(any('ue2' in issue for issue in result.issues))

    def test_negated_business_quote_is_not_an_affirmative_request(self):
        _, _, _, value = case()
        messages = (Message(id='m1', text='UE1 不运行视频业务；UE2 运行大文件传输。'),)
        value['messages_ref'] = messages_ref(messages)
        for source in value['requests'][0]['sources'].values():
            source['quote'] = 'UE1 不运行视频业务'
        self.assertEqual(self.evaluate(value, messages=messages).status, 'clarify')

    def test_video_steering_requires_edge_not_merely_the_adapter_node(self):
        _, _, _, value = case()
        value['chains'][0]['functions'][1]['destination'] = 'core'
        self.assertEqual(self.evaluate(value).status, 'rejected')
        value['chains'][0]['functions'][1]['destination'] = None
        self.assertEqual(self.evaluate(value).status, 'clarify')

    def test_explicit_destination_cannot_be_omitted_or_changed(self):
        _, _, _, value = case()
        messages = (Message(id='m1', text='UE1 运行视频业务；UE2 运行大文件传输并引导到边缘。'),)
        value['messages_ref'] = messages_ref(messages)
        self.assertEqual(self.evaluate(value, messages=messages).status, 'clarify')
        value['requests'][1]['destination'] = 'edge'
        value['requests'][1]['sources']['destination'] = {'message_id': 'm1', 'quote': 'UE2 运行大文件传输并引导到边缘'}
        self.assertEqual(self.evaluate(value, messages=messages).status, 'rejected')
        value['chains'][1]['functions'][1]['destination'] = 'edge'
        self.assertEqual(self.evaluate(value, messages=messages).status, 'valid_draft')

    def test_latency_and_loss_numbers_need_their_own_upper_bound_role(self):
        for field, quote, amount in [('max_latency_ms', '时延至少 20 ms', 20.0),
                                     ('max_loss_percent', '丢包至少 1%', 1.0)]:
            _, _, _, value = case()
            text = 'UE1 运行视频业务，' + quote + '；UE2 运行大文件传输。'
            messages = (Message(id='m1', text=text),)
            value['messages_ref'] = messages_ref(messages)
            value['requests'][0][field] = amount
            value['requests'][0]['sources'][field] = {'message_id': 'm1', 'quote': 'UE1 运行视频业务，' + quote}
            self.assertEqual(self.evaluate(value, messages=messages).status, 'clarify')

    def test_all_supported_explicit_metrics_and_units_are_preserved(self):
        _, _, _, value = case()
        quote = 'UE1 运行视频业务，最低带宽 0.01 Gbps，最高带宽 2 MB/s，时延不超过 0.02 秒，丢包率不超过 0.5%'
        messages = (Message(id='m1', text=quote + '；UE2 运行大文件传输。'),)
        value['messages_ref'] = messages_ref(messages)
        for field, amount in {'min_bandwidth_mbps': 10.0, 'max_bandwidth_mbps': 16.0,
                              'max_latency_ms': 20.0, 'max_loss_percent': .5}.items():
            value['requests'][0][field] = amount
            value['requests'][0]['sources'][field] = {'message_id': 'm1', 'quote': quote}
        self.assertEqual(self.evaluate(value, messages=messages).status, 'valid_draft')

    def test_preview_preserves_model_selection_and_targets_without_manifests(self):
        catalog, messages, observation, value = case()
        proposal = FunctionalProposal.model_validate_json(json.dumps(value))
        result, preview = preview_proposal(proposal, messages, catalog, observation, NOW)
        self.assertEqual(result.status, 'valid_draft')
        self.assertEqual([len(s.instances) for s in preview.services], [4, 3])
        for service, chain in zip(preview.services, proposal.chains):
            self.assertEqual([(i.function_id, i.node) for i in service.instances],
                             [(f.function_id, f.node) for f in chain.functions])
            self.assertEqual(service.request, next(r for r in proposal.requests if r.service_id == chain.service_id))
        self.assertTrue(preview.services[0].instances[2].depends_on)
        self.assertFalse(any(i.kind == 'video_process' for i in preview.services[1].instances))
        self.assertFalse(preview.executable)
        self.assertNotIn('image', preview.model_dump_json())
        value['chains'][0]['functions'].reverse()
        result, preview = preview_proposal(FunctionalProposal.model_validate_json(json.dumps(value)), messages, catalog, observation, NOW)
        self.assertEqual(result.status, 'rejected')
        self.assertIsNone(preview)

    def test_catalog_dependency_cycle_is_invalid(self):
        catalog, _, _, _ = case()
        value = catalog.model_dump(mode='json')
        value['functions'][0]['requires'] = ['steer']
        with self.assertRaises(ValidationError):
            FunctionCatalog.model_validate_json(json.dumps(value))

    def test_fixture_reader_refuses_live_label_and_does_not_refresh_time(self):
        _, _, observation, _ = case()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'observation.json'
            path.write_text(observation.model_dump_json(), encoding='utf-8')
            self.assertEqual(FunctionalFixtureReader(path).inspect_network().observed_at, NOW)
            path.write_text(observation.model_copy(update={'mode': 'observed'}).model_dump_json(), encoding='utf-8')
            with self.assertRaises(ValueError):
                FunctionalFixtureReader(path)

    def test_duplicate_nodes_or_non_increasing_time_is_invalid(self):
        _, _, observation, _ = case()
        for changes in [{'node_names': ['ran-test', 'ran-test']}, {'expires_at': NOW.isoformat()}]:
            value = observation.model_dump(mode='json'); value.update(changes)
            with self.assertRaises(ValidationError):
                FunctionalObservation.model_validate_json(json.dumps(value))

    def test_offline_cli_requires_no_provider_memory_or_cluster_and_refuses_overwrite(self):
        from services.cnf_agent.legacy.cli import main
        catalog, messages, observation, value = case()
        with tempfile.TemporaryDirectory() as folder:
            source, output = Path(folder) / 'input.json', Path(folder) / 'report.json'
            data = {'messages': [m.model_dump(mode='json') for m in messages],
                    'observation': observation.model_dump(mode='json'), 'proposal': value}
            source.write_text(json.dumps(data), encoding='utf-8')
            arguments = ['functional-check', '--input', str(source), '--output', str(output), '--at', NOW.isoformat()]
            with patch('services.cnf_agent.legacy.cli.Memory') as memory, patch('services.cnf_agent.runtime.functional.FunctionalReader.inspect_network') as reader, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(arguments), 0)
                saved = output.read_bytes()
                self.assertEqual(main(arguments), 2)
                self.assertEqual(output.read_bytes(), saved)
                self.assertFalse(json.loads(saved)['deployment_preview']['executable'])
                data['observation']['mode'] = 'observed'
                source.write_text(json.dumps(data), encoding='utf-8')
                self.assertEqual(main(arguments), 2)
                memory.assert_not_called(); reader.assert_not_called()

    def test_new_turn_does_not_retain_old_preview_after_provider_failure(self):
        catalog, messages, observation, value = case()
        provider, tools = Mock(), Mock()
        tools.inspect_network.return_value = observation
        provider.propose_functions.return_value = FunctionalReply(proposal=FunctionalProposal.model_validate_json(json.dumps(value)), tokens=100)
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder) / 'test.sqlite') as memory:
            workflow = FunctionalWorkflow(memory, provider, tools, catalog, now=lambda: NOW)
            session = workflow.advance(workflow.create().id, messages[0].text)
            self.assertIsNotNone(session.deployment_preview)
            provider.propose_functions.side_effect = TimeoutError()
            session = workflow.advance(session.id, 'UE1 改为大文件传输。')
            self.assertEqual(session.phase, Phase.FAILED)
            self.assertIsNone(memory.load(session.id).deployment_preview)

    def test_portable_video_transfer_and_paired_development_inputs(self):
        catalog, _, _, _ = case()
        expected = {'video': [4], 'transfer': [3], 'paired': [4, 3]}
        for name, lengths in expected.items():
            path = Path(__file__).parent / 'fixtures' / ('cnf-functional-' + name + '.json')
            value = FunctionalCheckInput.model_validate_json(path.read_text(encoding='utf-8'))
            result, preview = preview_proposal(value.proposal, value.messages, catalog, value.observation, NOW)
            self.assertEqual(result.status, 'valid_draft')
            self.assertEqual([len(s.instances) for s in preview.services], lengths)
            self.assertEqual(preview.observation_mode, 'fixture')
            self.assertTrue(preview.blockers)

    def test_functional_cli_refuses_cross_workflow_session_without_changing_it(self):
        from services.cnf_agent.legacy.cli import main
        with tempfile.TemporaryDirectory() as folder:
            db, config = Path(folder) / 'session.sqlite', Path(folder) / 'private.json'
            config.write_text(json.dumps({'api_key': 'test-only-private-key'}), encoding='utf-8')
            with Memory(db) as memory:
                original = memory.create(Session(id='old-replay-session'))
            with patch('services.cnf_agent.runtime.deepseek.DeepSeekProvider') as provider, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(['--db', str(db), 'functional', '--config', str(config),
                    '--session', original.id, '--message', 'UE1 视频']), 2)
            with Memory(db) as memory:
                self.assertEqual(memory.load(original.id), original)
            provider.return_value.propose_functions.assert_not_called()
            provider.return_value.close.assert_called_once()

    def test_invalid_output_budget_is_rejected_without_model_call_or_key_exposure(self):
        from services.cnf_agent.legacy.cli import main
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'private.json'
            config.write_text(json.dumps({'api_key': 'test-only-private-key'}), encoding='utf-8')
            with patch('services.cnf_agent.runtime.deepseek.DeepSeekProvider') as provider, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(main(['--db', str(Path(folder) / 'test.sqlite'), 'functional',
                    '--config', str(config), '--message', 'UE1 视频', '--max-output-tokens', '9000']), 2)
            provider.assert_not_called()
            self.assertNotIn('test-only-private-key', errors.getvalue())


if __name__ == '__main__':
    unittest.main()
