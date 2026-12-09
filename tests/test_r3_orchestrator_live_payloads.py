"""实网精确 v1 载荷构造、SshFunctionAdapter 全自动三类撤场及实测转换胶水测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest

from services.cnf_agent.orchestrator import (
    ClusterPerceptor,
    RuleBaselinePlanner,
    SshFunctionAdapter,
    build_assure_withdraw_payload,
    execute_proposal,
    measurement_sample_from_evidence,
    plan_with_repair,
    recover_operation,
)
from services.cnf_agent.orchestrator.contracts import (
    ChangeRecord,
    IntentInput,
    ModelInput,
    UserMessageRecord,
    make_ref,
)

NOW = datetime(2026, 11, 26, 9, 30, 0, tzinfo=timezone.utc)


def _runtime_contexts() -> dict[str, dict]:
    """构造满足四个真实实例 exact(...) 键检查的最小运行上下文。"""
    return {
        'traffic-identification': {
            'scope': {'mode': 'samples', 'flow_ids': []},
            'traffic_refs': ['pcap-sample-1'],
            'profile_ref': 'prof-id-1',
            'profile': {'implementation_ref': 'impl-id', 'lifetime_profile_ref': 'lt-1'},
        },
        'business-steering': {
            'binding_ref': 'bind-steer-ue1',
            'selector_ref': 'sel-steer-1',
            'selector': {
                'mode': 'classification_rule', 'service_id': 'svc-ue1-video-1',
                'binding_ref': 'bind-steer-ue1', 'session_refs': None,
                'flow_ids': [], 'backend_ref': 'bk-steer', 'generation_ref': 'gen-steer',
            },
            'target_endpoint_ref': 'ep-edge-video',
            'target_endpoint': {
                'instance_id': 'r3-video-03', 'location': 'edge', 'protocol': 'HTTP',
                'address': '192.168.244.130', 'port': 18781, 'runtime_bindings': [],
                'state': 'ready', 'observed_at': NOW.isoformat(), 'evidence_refs': ['ev-ep'],
            },
            'profile_ref': 'prof-steer-1',
            'profile': {'implementation_ref': 'impl-steer'},
            'route_base_state': 'absent',
            'expected_route_ref': None,
        },
        'edge-video-processing': {
            'input_media_ref': 'media-in-1',
            'output_slot_ref': 'slot-out-1',
            'instance_id': 'r3-video-03',
            'profile_ref': 'prof-video-1',
            'profile': {'implementation_ref': 'impl-video'},
            'delivery_ref': 'deliv-1',
            'delivery': {
                'mode': 'business_endpoint', 'output_endpoint_ref': 'ep-out-1',
                'consumer_service_id': 'svc-ue1-video-1', 'binding_ref': 'bind-video-1',
            },
        },
        'native-assurance': {
            'mode': 'apply',
            'binding_ref': 'bind-assure-ue1',
            'scope': {'kind': 'business_aggregate', 'session_refs': ['sess-ue1'], 'flow_ids': None, 'selector_ref': 'sel-as-1'},
            'target_source': {'kind': 'business_intent', 'ref': 'intent-ref-1', 'intent_key': None},
            'targets': [{'path': '/bandwidth_targets/0', 'capability_id': 'downlink_bandwidth_native_qos'}],
            'backend_ref': 'backend-assure-01',
            'backend': {
                'runtime_bindings': [], 'implementation_ref': 'impl-assure',
                'generation_ref': 'gen-as-01', 'observed_at': NOW.isoformat(), 'evidence_refs': ['ev-as'],
            },
            'profile_ref': 'prof-assure-1',
            'profile': {'implementation_ref': 'impl-assure'},
            'policy_base_state': 'absent',
            'expected_policy_refs': [],
            'rollback_metadata': {
                'owner_ref': 'owner-op-1',
                'window': {'start_at': NOW.isoformat(), 'end_at': (NOW + timedelta(minutes=2)).isoformat()},
                'rule_refs': {'compatibility': 'r1', 'isolation': 'r2', 'capacity': 'r3', 'reclamation': 'r4'},
            },
        },
    }


def _live_plan():
    ts = NOW.isoformat()
    dashboard = {
        'source': 'ssh', 'error': None,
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
        ('free5gc-vm-1', 'http://127.0.0.1:8775/healthz'): {'instance_id': 'r3-identify-03', 'function_id': 'traffic-identification', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e1']},
        ('free5gc-vm-1', 'http://127.0.0.1:8777/healthz'): {'instance': {'instance_id': 'r3-steer-01', 'function_id': 'business-steering', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e2']}},
        ('free5gc-vm-3', 'http://127.0.0.1:8781/healthz'): {'instance': {'instance_id': 'r3-video-03', 'function_id': 'edge-video-processing', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e3']}},
        ('free5gc-vm-1', 'http://127.0.0.1:8783/healthz'): {'instance': {'instance_id': 'r3-assure-01', 'function_id': 'native-assurance', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e4']}, 'backend_ref': 'backend-assure-01', 'generation_ref': 'gen-as-01'},
    }
    snap, cat = ClusterPerceptor(dashboard_fetcher=lambda u, t: dashboard, remote_fetcher=lambda a, u, t: remote[(a, u)], now_fn=lambda: NOW).observe()
    msgs = (UserMessageRecord(id='m1', text='为 ue1 的视频引导到边缘并保障下行 6 Mbps'),)
    intent_in = IntentInput(input_ref='in-1', session_id='s1', revision=1, messages=msgs, request_message_ids=('m1',))
    model_in = ModelInput(input_ref='mi-1', session_id='s1', intent_input=intent_in, catalog=cat, observation=snap)
    return cat, plan_with_repair(model_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))


class TestLivePayloadsAndSshRollback(unittest.TestCase):
    def test_ssh_adapter_exact_v1_payloads_upstream_pipe_and_full_rollback(self):
        """验证 SshFunctionAdapter 发出精确 v1 键集合、透传上游引用、并完成全部 3 类实网撤场。"""
        cat, outcome = _live_plan()
        captured_posts: list[tuple[str, str, dict]] = []
        captured_cleanups: list[tuple[str, str]] = []

        def fake_ssh_runner(alias: str, script: str) -> dict:
            # 区分 HTTP POST 脚本与 steer/video SQLite 撤场脚本
            if 'urllib.request' in script:
                line = next(l for l in script.splitlines() if l.startswith('cfg = json.loads('))
                cfg = json.loads(json.loads(line[len('cfg = json.loads('):-1]))
                url, body = cfg['url'], cfg['body']
                captured_posts.append((alias, url, body))

                if url.endswith(':8775/invoke'):
                    return {'ok': True, 'data': {
                        'ref': 'res-id-1', 'status': 'completed', 'change_state': 'none', 'evidence_refs': ['ev-id'],
                        'result': {'flow_records': {'flow-ue1-1': {'classifications': [{'ref': 'cls-mp4-1'}]}}},
                    }}
                if url.endswith(':8777/invoke'):
                    return {'ok': True, 'data': {
                        'ref': 'res-st-1', 'status': 'completed', 'change_state': 'changed', 'evidence_refs': ['ev-st'],
                        'result': {'route': {'ref': 'route-edge-1'}},
                    }}
                if url.endswith(':8781/invoke'):
                    return {'ok': True, 'data': {
                        'ref': 'res-vd-1', 'status': 'completed', 'change_state': 'changed', 'evidence_refs': ['ev-vd'],
                        'result': {'output_media_ref': 'media-out-1'},
                    }}
                if url.endswith(':8783/invoke'):
                    return {'ok': True, 'data': {
                        'ref': 'res-as-1', 'status': 'completed', 'change_state': 'changed', 'evidence_refs': ['ev-as'],
                        'result': {'policies': [{'ref': 'qos-pol-1'}]},
                    }}
                if url.endswith(':8783/withdraw'):
                    return {'ok': True, 'data': {'ref': 'wd-ok-1', 'status': 'completed'}}
                raise AssertionError(f'Unexpected URL: {url}')

            if 'steering_routes' in script:
                captured_cleanups.append((alias, 'steer'))
                return {'ok': True, 'routes_deleted': 1, 'bindings_deleted': 1, 'route_absent': True}
            if 'video_access' in script:
                captured_cleanups.append((alias, 'video'))
                return {'ok': True, 'access_revoked': 1, 'access_absent': True}
            raise AssertionError('Unexpected remote script')

        adapter = SshFunctionAdapter(runtime_contexts=_runtime_contexts(), ssh_runner=fake_ssh_runner)
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, adapter,
            operation_id='op-live-sim', now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'completed')
        self.assertEqual(len(snap.changes), 3)

        # 核对跨步骤数据管道：steer 收到了 identify 产出的 flow_ids/classification_refs；video 收到了 steer 产出的 route_ref
        posts_by_port = {url.split(':')[2]: body for _, url, body in captured_posts}
        self.assertEqual(posts_by_port['8775/invoke']['version'], 'r3-identify-request-v1')
        self.assertEqual(len(posts_by_port['8775/invoke']), 10)
        self.assertEqual(posts_by_port['8777/invoke']['flow_ids'], ['flow-ue1-1'])
        self.assertEqual(posts_by_port['8777/invoke']['classification_refs'], ['cls-mp4-1'])
        self.assertEqual(len(posts_by_port['8777/invoke']), 17)
        self.assertEqual(posts_by_port['8781/invoke']['route_ref'], 'route-edge-1')
        self.assertEqual(len(posts_by_port['8781/invoke']), 14)
        self.assertEqual(len(posts_by_port['8783/invoke']), 17)

        # 执行全自动逆序撤场：assure(/withdraw) + video(video_access) + steer(steering_routes) 全部 verified_restored
        report = recover_operation(snap, adapter, now_fn=lambda: NOW + timedelta(seconds=20))
        self.assertEqual(report.status, 'recovered')
        self.assertEqual(len(report.items), 3)
        self.assertTrue(any(url.endswith(':8783/withdraw') and len(body) == 11 for _, url, body in captured_posts))
        self.assertEqual(set(captured_cleanups), {('free5gc-vm-1', 'steer'), ('free5gc-vm-3', 'video')})

    def test_assure_withdraw_payload_exact_11_keys(self):
        ch = ChangeRecord(
            ref='ch-1', operation_id='op-1', task_id='t-1', function_id='native-assurance',
            service_id='svc-1', resource_ref='native-assurance:svc-1',
            rollback_metadata={
                'binding_ref': 'b1', 'policy_ref': 'p1', 'backend_ref': 'bk1',
                'generation_ref': 'g1', 'owner_ref': 'o1',
                'window': {'start_at': NOW.isoformat(), 'end_at': (NOW + timedelta(seconds=60)).isoformat()},
                'rule_refs': {'compatibility': 'r1', 'isolation': 'r2', 'capacity': 'r3', 'reclamation': 'r4'},
            },
        )
        wd = build_assure_withdraw_payload(ch, 'op-1')
        self.assertEqual(wd['version'], 'r3-native-assure-withdraw-request-v1')
        self.assertEqual(len(wd), 11)

    def test_measurement_sample_bridge_normalizes_real_evidence(self):
        ok_sample = measurement_sample_from_evidence(
            sample_id='m-1',
            service_id='svc-ue1-video-1',
            bandwidth_measurement={'ref': 'bw-1', 'process_status': 'completed', 'metrics': {'received_mbps': 6.48}},
            forwarding_result={'status': 'verified', 'measurement_ref': 'fw-1'},
            media_delivery_measurement={'ref': 'md-1', 'conclusion': 'met'},
            observed_at=NOW,
        )
        self.assertEqual(ok_sample.process_status, 'completed')
        self.assertEqual(ok_sample.dl_mbps, 6.48)
        self.assertTrue(ok_sample.forwarding_ok)
        self.assertTrue(ok_sample.media_delivered)

        fail_sample = measurement_sample_from_evidence(
            sample_id='m-2',
            service_id='svc-ue1-video-1',
            bandwidth_measurement={'ref': 'bw-2', 'process_status': 'failed', 'error': {'message': '抓包超时'}},
            observed_at=NOW,
        )
        self.assertEqual(fail_sample.process_status, 'failed')
        self.assertIn('抓包超时', fail_sample.error_message)

    def test_live_runner_circuit_breaks_video_when_assurance_fails(self):
        from contextlib import nullcontext
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from services.cnf_agent.orchestrator import live_runner

        cur = datetime.now(timezone.utc)
        ts = cur.isoformat()
        dashboard = {
            'source': 'ssh', 'error': None,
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
            ('free5gc-vm-1', 'http://127.0.0.1:8775/healthz'): {'instance_id': 'r3-identify-03', 'function_id': 'traffic-identification', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e1']},
            ('free5gc-vm-1', 'http://127.0.0.1:8777/healthz'): {'instance': {'instance_id': 'r3-steer-01', 'function_id': 'business-steering', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e2']}},
            ('free5gc-vm-3', 'http://127.0.0.1:8781/healthz'): {'instance': {'instance_id': 'r3-video-03', 'function_id': 'edge-video-processing', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e3']}},
            ('free5gc-vm-1', 'http://127.0.0.1:8783/healthz'): {'instance': {'instance_id': 'r3-assure-03', 'function_id': 'native-assurance', 'state': 'ready', 'observed_at': ts, 'evidence_refs': ['e4']}, 'backend_ref': 'backend-assure-01', 'generation_ref': 'gen-as-01'},
        }
        real_snap, real_cat = ClusterPerceptor(
            dashboard_fetcher=lambda u, t: dashboard,
            remote_fetcher=lambda a, u, t: remote[(a, u)],
            now_fn=lambda: cur,
        ).observe()

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    'ok': False,
                    'exec_elapsed_ms': 25010.0,
                    'baseline_restored': True,
                    'steps': [],
                    'measurements': [],
                    'cleanup': [],
                    'errors': ['timed out'],
                }),
                stderr='',
            )

        with (
            patch.object(live_runner.ClusterPerceptor, 'observe', return_value=(real_snap, real_cat)),
            patch.object(live_runner, 'ExperimentWindow', return_value=nullcontext(SimpleNamespace(evidence={'held': True}))),
            patch.object(live_runner.subprocess, 'run', side_effect=fake_run),
        ):
            summary = live_runner.run_live_agent_chain(
                ['为 UE1 开通边缘视频处理业务，下行保障 5 Mbps'],
                provider_name='rule',
                video_sample_path=Path('dummy.mp4'),
            )

        self.assertFalse(summary['passed'])
        self.assertEqual(len(calls), 1)
        self.assertTrue(summary['video_e2e']['skipped'])
        self.assertFalse(summary['video_e2e']['passed'])


if __name__ == '__main__':
    unittest.main()
