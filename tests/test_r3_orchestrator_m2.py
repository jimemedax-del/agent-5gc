"""Offline unit tests for R3 Agent orchestrator M2 (planning, validation, bounded local repair)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from services.cnf_agent.runtime.model_config import DeepSeekSettings
from services.cnf_agent.orchestrator import (
    CapacityItem,
    ClusterPerceptor,
    DeepSeekPlanner,
    IntentInput,
    ModelInput,
    ModelOutput,
    RuleBaselinePlanner,
    build_r3_catalog,
    normalize_proposal,
    plan_with_repair,
    validate_proposal,
)
from services.cnf_agent.orchestrator.contracts import UserMessageRecord, make_ref


NOW = datetime(2026, 11, 26, 5, 0, 0, tzinfo=timezone.utc)


def _live_snapshot(mode: str = 'observed'):
    ts = NOW.isoformat()
    dashboard = {
        'source': 'ssh',
        'error': None,
        'data': {
            'observedAt': ts,
            'nodes': [
                {'name': 'lhm-virtual-machine', 'uid': 'uid-vm1', 'ready': True, 'pressure': False},
                {'name': 'worker-upf', 'uid': 'uid-vm2', 'ready': True, 'pressure': False},
                {'name': 'ran-test', 'uid': 'uid-vm3', 'ready': True, 'pressure': False},
            ],
            'pods': [{'name': 'p1', 'ready': True}],
        },
    }
    remote = {
        ('free5gc-vm-1', 'http://127.0.0.1:8775/healthz'): {
            'instance_id': 'r3-identify-03', 'function_id': 'traffic-identification',
            'state': 'ready', 'observed_at': ts, 'evidence_refs': ['ev-id'],
        },
        ('free5gc-vm-1', 'http://127.0.0.1:8777/healthz'): {
            'instance': {'instance_id': 'r3-steer-01', 'function_id': 'business-steering',
                         'state': 'ready', 'observed_at': ts, 'evidence_refs': ['ev-st']},
        },
        ('free5gc-vm-3', 'http://127.0.0.1:8781/healthz'): {
            'instance': {'instance_id': 'r3-video-03', 'function_id': 'edge-video-processing',
                         'state': 'ready', 'observed_at': ts, 'evidence_refs': ['ev-vd']},
        },
        ('free5gc-vm-1', 'http://127.0.0.1:8783/healthz'): {
            'instance': {'instance_id': 'r3-assure-01', 'function_id': 'native-assurance',
                         'state': 'ready', 'observed_at': ts, 'evidence_refs': ['ev-as']},
            'backend_ref': 'backend-assure-01', 'generation_ref': 'gen-as-01',
        },
    }
    snap, cat = ClusterPerceptor(
        dashboard_fetcher=lambda u, t: dashboard,
        remote_fetcher=lambda a, u, t: remote[(a, u)],
        now_fn=lambda: NOW,
    ).observe()
    if mode != 'observed':
        snap = snap.model_copy(update={'mode': mode})
    return snap, cat


def _make_input(texts: list[str], mode: str = 'observed') -> ModelInput:
    snap, cat = _live_snapshot(mode=mode)
    msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(texts, start=1))
    intent_in = IntentInput(
        input_ref=make_ref('r3-intent-in', {'texts': texts}),
        session_id='sess-1',
        revision=1,
        messages=msgs,
        request_message_ids=tuple(m.id for m in msgs),
    )
    return ModelInput(
        input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'cat': cat.ref, 'obs': snap.ref}),
        session_id='sess-1',
        intent_input=intent_in,
        catalog=cat,
        observation=snap,
    )


class TestOrchestratorM2(unittest.TestCase):
    def test_video_chain_passed_and_fixture_has_no_exec_qualification(self):
        live_in = _make_input(['请为 ue1 的视频业务引导到边缘并保障下行至少 6 Mbps'], mode='observed')
        outcome = plan_with_repair(live_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(outcome.validation.status, 'passed')
        self.assertEqual(outcome.validation.preparation_intent_keys, ('intent-1',))
        chain_funcs = [s.function_id for s in outcome.proposal.model_output.chains[0].steps]
        self.assertEqual(
            chain_funcs,
            ['traffic-identification', 'business-steering', 'edge-video-processing', 'native-assurance'],
        )

        # Fixture observation can pass offline planning, but must never grant live execution qualification.
        fix_in = _make_input(['请为 ue1 的视频业务引导到边缘并保障下行至少 6 Mbps'], mode='fixture')
        fix_outcome = plan_with_repair(fix_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(fix_outcome.validation.status, 'passed')
        self.assertEqual(fix_outcome.validation.preparation_intent_keys, ())

    def test_large_transfer_chain_omits_video_process(self):
        model_in = _make_input(['为 ue2 的大传输业务设置下行上限 4 Mbps'])
        outcome = plan_with_repair(model_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(outcome.validation.status, 'passed')
        chain_funcs = [s.function_id for s in outcome.proposal.model_output.chains[0].steps]
        self.assertEqual(chain_funcs, ['traffic-identification', 'business-steering', 'native-assurance'])

    def test_missing_user_or_business_triggers_clarify(self):
        model_in = _make_input(['请帮我加速一下下行带宽 5 Mbps'])
        outcome = plan_with_repair(model_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(outcome.validation.status, 'clarify')
        self.assertTrue(any(i.kind == 'clarify' and i.question for i in outcome.validation.issues))

    def test_fabricated_source_quote_is_rejected(self):
        model_in = _make_input(['请为 ue1 的视频业务保障下行 6 Mbps'])
        raw = RuleBaselinePlanner().propose(model_in)
        bad_intent = raw.intents[0].intent.model_copy(
            update={'sources': {'/user_slot': (raw.intents[0].intent.sources['/user_slot'][0].model_copy(update={'quote': '编造原话'}),)}}
        )
        bad_out = raw.model_copy(update={'intents': (raw.intents[0].model_copy(update={'intent': bad_intent}),)})
        prop = normalize_proposal(model_in, bad_out)
        val = validate_proposal(model_in, prop, now=NOW + timedelta(seconds=5))
        self.assertEqual(val.status, 'rejected')
        self.assertTrue(any('not verbatim' in i.message for i in val.issues))

    def test_uplink_unsupported_and_latency_deferred(self):
        up_in = _make_input(['为 ue1 的大传输保障上行 4 Mbps'])
        up_out = plan_with_repair(up_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(up_out.validation.status, 'rejected')
        self.assertTrue(any(i.kind == 'unsupported' for i in up_out.validation.issues))

        lat_in = _make_input(['为 ue1 的视频保障下行 4 Mbps 且时延不超过 10 ms'])
        lat_out = plan_with_repair(lat_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(lat_out.validation.status, 'deferred')
        self.assertTrue(any('latency' in i.message for i in lat_out.validation.issues))

    def test_shared_10mbps_budget_and_single_service_per_ue_limits(self):
        over_budget = _make_input([
            '为 ue1 的视频保障下行 6 Mbps',
            '为 ue2 的大传输设置下行上限 6 Mbps',
        ])
        out1 = plan_with_repair(over_budget, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(out1.validation.status, 'rejected')
        self.assertTrue(any('exceeds available shared budget' in i.message for i in out1.validation.issues))

        same_ue = _make_input([
            '为 ue1 的视频保障下行 3 Mbps',
            '为 ue1 的大传输保障下行 3 Mbps',
        ])
        out2 = plan_with_repair(same_ue, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
        self.assertEqual(out2.validation.status, 'rejected')
        self.assertTrue(any('max 1 per PDU session' in i.message for i in out2.validation.issues))

    def test_bounded_local_repair_fixes_wrong_node_placement(self):
        """2.2.3: round 1 places video_process on wrong node; validator pinpoints conflict; round 2 repairs it."""
        model_in = _make_input(['为 ue1 的视频引导到边缘并保障下行 5 Mbps'])
        base = RuleBaselinePlanner()

        class FaultyThenRepairedProvider:
            def __init__(self):
                self.calls = 0

            def propose(self, mi, repair_feedback=()):
                self.calls += 1
                good = base.propose(mi)
                if self.calls == 1:
                    steps = list(good.chains[0].steps)
                    steps[2] = steps[2].model_copy(update={'node': 'lhm-virtual-machine'})  # wrong node for video
                    return good.model_copy(update={'chains': (good.chains[0].model_copy(update={'steps': tuple(steps)}),)})
                assert any('Node lhm-virtual-machine is not allowed' in i.message for i in repair_feedback)
                return good

        provider = FaultyThenRepairedProvider()
        outcome = plan_with_repair(model_in, provider, max_repairs=2, now=NOW + timedelta(seconds=5))
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(outcome.attempts), 2)
        self.assertEqual(outcome.attempts[0].status, 'rejected')
        self.assertEqual(outcome.attempts[1].status, 'passed')
        self.assertEqual(outcome.validation.status, 'passed')

    def test_deepseek_planner_parses_strict_json_via_mock_client(self):
        model_in = _make_input(['为 ue1 的视频保障下行 4 Mbps'])
        expected = RuleBaselinePlanner().propose(model_in)
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=expected.model_dump_json()))]
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: fake_resp))
        )
        settings = DeepSeekSettings(api_key='sk-test-placeholder')
        planner = DeepSeekPlanner(settings, client=fake_client)
        result = planner.propose(model_in)
        self.assertIsInstance(result, ModelOutput)
        self.assertEqual(result.model_input_ref, model_in.input_ref)


if __name__ == '__main__':
    unittest.main()
