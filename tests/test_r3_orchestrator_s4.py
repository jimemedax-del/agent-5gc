"""R3.S4 离线单元测试：DAG 依赖图分层调度、执行门禁、故障级联暂停与逆序受控恢复。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from contextlib import redirect_stdout
import unittest

from services.cnf_agent.orchestrator import (
    ClusterPerceptor,
    DryRunFunctionAdapter,
    IntentInput,
    ModelInput,
    RuleBaselinePlanner,
    build_execution_dag,
    execute_proposal,
    plan_with_repair,
    recover_operation,
)
from services.cnf_agent.orchestrator.__main__ import main as cli_main
from services.cnf_agent.orchestrator.contracts import UserMessageRecord, make_ref

NOW = datetime(2026, 11, 26, 8, 0, 0, tzinfo=timezone.utc)


def _make_validated_input(texts: list[str], *, mode: str = 'observed'):
    """构造带完整三节点与四实例状态的测试输入与规划结果。"""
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

    msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(texts, start=1))
    intent_in = IntentInput(
        input_ref=make_ref('r3-intent-in', {'texts': texts}),
        session_id='sess-s4',
        revision=1,
        messages=msgs,
        request_message_ids=tuple(m.id for m in msgs),
    )
    model_in = ModelInput(
        input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'cat': cat.ref, 'obs': snap.ref}),
        session_id='sess-s4',
        intent_input=intent_in,
        catalog=cat,
        observation=snap,
    )
    outcome = plan_with_repair(model_in, RuleBaselinePlanner(), now=NOW + timedelta(seconds=5))
    return cat, outcome


class TestOrchestratorS4Scheduler(unittest.TestCase):
    def test_dual_chain_dag_waves_and_parallel_execution(self):
        """验证双链（UE1 视频 + UE2 大传输）按 3 个波次拓扑分层调度，且全程耗时正常埋点。"""
        cat, outcome = _make_validated_input([
            '为 ue1 的视频引导到边缘并保障下行 5 Mbps',
            '为 ue2 的大传输设置下行上限 4 Mbps',
        ])
        waves = build_execution_dag(outcome.proposal, cat, 'op-dual')
        # 波次 0：两链 identify；波次 1：两链 steer；波次 2：视频链 video_process + 两链 assure
        self.assertEqual([len(w) for w in waves], [2, 2, 3])

        adapter = DryRunFunctionAdapter()
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, adapter,
            operation_id='op-dual', now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'completed')
        self.assertEqual(len(snap.tasks), 7)
        # 除 2 个只读 identify 外，其余 5 步均产生明确 ChangeRecord
        self.assertEqual(len(snap.changes), 5)
        self.assertGreaterEqual(snap.total_elapsed_ms, 0.0)
        # 验证跨波次上游引用透传：video_process 应收到上游 identify 的 flow_ids 与 steer 的 route_ref
        video_task = next(t for t in snap.tasks if t.function_id == 'edge-video-processing')
        seen = adapter.seen_upstream[video_task.task_id]
        self.assertIn('flow_ids', seen)
        self.assertIn('route_ref', seen)
        # 验证 ChangeRecord 保留撤场元数据
        self.assertTrue(all(bool(c.rollback_metadata) for c in snap.changes))

    def test_window_lock_context_manager_is_entered_and_exited(self):
        """验证实网共享实验锁钩子在执行期间被正确获取与释放。"""
        events: list[str] = []

        class _FakeLock:
            def __enter__(self):
                events.append('enter')
            def __exit__(self, *args):
                events.append('exit')

        cat, outcome = _make_validated_input(['为 ue2 的大传输设置下行上限 4 Mbps'])
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, DryRunFunctionAdapter(),
            window_lock=_FakeLock(), now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'completed')
        self.assertEqual(events, ['enter', 'exit'])

    def test_unqualified_or_expired_validation_is_blocked(self):
        """离线 fixture 方案（无执行资格）及过期校验结果均不得触发任何实例调用。"""
        cat, fix_outcome = _make_validated_input(['为 ue1 的视频保障下行 5 Mbps'], mode='fixture')
        adapter = DryRunFunctionAdapter()
        snap = execute_proposal(
            fix_outcome.proposal, fix_outcome.validation, cat, adapter,
            origin_kind='validated_proposal', now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'not_executed')
        self.assertEqual(adapter.invoked_order, [])

        # 过期校验同样被拦截
        cat2, live_outcome = _make_validated_input(['为 ue1 的视频保障下行 5 Mbps'], mode='observed')
        snap_exp = execute_proposal(
            live_outcome.proposal, live_outcome.validation, cat2, adapter,
            origin_kind='validated_proposal', now_fn=lambda: NOW + timedelta(seconds=500),
        )
        self.assertEqual(snap_exp.status, 'not_executed')
        self.assertEqual(adapter.invoked_order, [])

    def test_midway_failure_pauses_dependent_steps_and_preserves_changes(self):
        """steer 失败时，依赖它的 video_process 与 assure 必须暂停（not_executed）。"""
        cat, outcome = _make_validated_input(['为 ue1 的视频引导到边缘并保障下行 5 Mbps'])
        adapter = DryRunFunctionAdapter(fail_functions={'business-steering'})
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, adapter,
            now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'failed')
        by_fid = {t.function_id: t.status for t in snap.tasks}
        self.assertEqual(by_fid['traffic-identification'], 'completed')
        self.assertEqual(by_fid['business-steering'], 'failed')
        self.assertEqual(by_fid['edge-video-processing'], 'not_executed')
        self.assertEqual(by_fid['native-assurance'], 'not_executed')

    def test_unknown_step_halts_dependents_and_reports_unknown(self):
        """前置步骤超时返回 unknown 时，整体操作状态为 unknown 且不继续执行后续依赖步。"""
        cat, outcome = _make_validated_input(['为 ue2 的大传输设置下行上限 4 Mbps'])
        adapter = DryRunFunctionAdapter(unknown_functions={'business-steering'})
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, adapter,
            now_fn=lambda: NOW + timedelta(seconds=10),
        )
        self.assertEqual(snap.status, 'unknown')
        by_fid = {t.function_id: t.status for t in snap.tasks}
        self.assertEqual(by_fid['native-assurance'], 'not_executed')

    def test_reverse_recovery_and_conflict_handling(self):
        """验证逆序受控恢复（后装先撤）以及遇到外部状态冲突时暂停覆盖并报告 conflict。"""
        cat, outcome = _make_validated_input(['为 ue1 的视频引导到边缘并保障下行 5 Mbps'])
        adapter = DryRunFunctionAdapter()
        snap = execute_proposal(
            outcome.proposal, outcome.validation, cat, adapter,
            now_fn=lambda: NOW + timedelta(seconds=10),
        )
        report = recover_operation(snap, adapter, now_fn=lambda: NOW + timedelta(seconds=12))
        self.assertEqual(report.status, 'recovered')
        self.assertEqual(len(report.items), 3)
        # business-steering 是波次 1 安装，必须在波次 2 的 video/assure 之后才撤销
        self.assertEqual(adapter.rolled_back_order[-1], 'business-steering')

        # 注入恢复冲突
        conflict_adapter = DryRunFunctionAdapter(conflict_rollbacks={'business-steering'})
        conflict_report = recover_operation(snap, conflict_adapter, now_fn=lambda: NOW + timedelta(seconds=15))
        self.assertEqual(conflict_report.status, 'conflict')

    def test_cli_run_dry_run_end_to_end(self):
        """验证 `python -m services.cnf_agent.orchestrator run --dry-run --recover` 端到端闭环。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main([
                'run',
                '-m', '为 ue1 的视频引导到边缘并保障下行 5 Mbps',
                '-m', '为 ue2 的大传输设置下行上限 4 Mbps',
                '--provider', 'rule',
                '--dry-run',
                '--recover',
            ])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload['status'], 'completed')
        self.assertEqual(payload['recovery_status'], 'recovered')
        self.assertEqual(len(payload['tasks']), 7)


if __name__ == '__main__':
    unittest.main()
