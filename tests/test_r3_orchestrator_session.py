"""R3 完整 Agent 会话记忆与多轮／两级反馈闭环测试（模型/规则 + 工具 + SQLite 记忆 + 主循环）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from services.cnf_agent.orchestrator import (
    AgentSession,
    BudgetExceededError,
    ClusterPerceptor,
    ConcurrencyError,
    DryRunFunctionAdapter,
    MeasurementSample,
    RuleBaselinePlanner,
    SessionStore,
)

NOW = datetime(2026, 11, 26, 9, 0, 0, tzinfo=timezone.utc)


def _mock_perceptor():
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
    return ClusterPerceptor(
        dashboard_fetcher=lambda u, t: dashboard,
        remote_fetcher=lambda a, u, t: remote[(a, u)],
        now_fn=lambda: NOW,
    )


class TestOrchestratorAgentSession(unittest.TestCase):
    def test_multi_turn_clarify_then_execute_and_persist_across_restart(self):
        """验证多轮澄清续接 -> 自动执行 -> 模拟进程重启从 SQLite 恢复记忆 -> 逆序撤场。"""
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'sessions.db'
            store = SessionStore(db_path)
            adapter = DryRunFunctionAdapter()

            agent = AgentSession(
                store=store, perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(),
                adapter=adapter, session_id='sess-demo', now_fn=lambda: NOW + timedelta(seconds=5),
            )

            # 第 1 轮：信息不足，应返回 clarify 且不执行
            t1 = agent.submit_message('帮我保障下行 6 Mbps', auto_execute=True)
            self.assertEqual(t1.planning.validation.status, 'clarify')
            self.assertIsNone(t1.operation)

            # 第 2 轮：用户补充 UE 与业务类型，自动结合上下文通过校验并完成 DAG 执行
            t2 = agent.submit_message('是 ue1 的视频，送到边缘', auto_execute=True)
            self.assertEqual(t2.planning.validation.status, 'passed')
            self.assertIsNotNone(t2.operation)
            self.assertEqual(t2.operation.status, 'completed')

            # 模拟新进程重新打开同一个 SQLite 会话并一键逆序撤场
            reloaded = AgentSession(
                store=SessionStore(db_path), perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(),
                adapter=adapter, session_id='sess-demo', now_fn=lambda: NOW + timedelta(seconds=15),
            )
            self.assertIsNotNone(reloaded.state.active_operation)
            rec = reloaded.recover_active()
            self.assertEqual(rec.status, 'recovered')
            self.assertIsNone(reloaded.state.active_operation)

            # 审计事件日志完整记录全过程
            events = [e['kind'] for e in store.list_events('sess-demo')]
            self.assertEqual(events, ['planned', 'planned', 'executed', 'recovered'])

    def test_two_tier_feedback_loop_escalates_to_replan_automatically(self):
        """验证持续退化：前 2 次局部重配计数递增，第 3 次耗尽后自动回退触发重新编排。"""
        store = SessionStore(':memory:')
        agent = AgentSession(
            store=store, perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(),
            adapter=DryRunFunctionAdapter(), session_id='sess-fb', now_fn=lambda: NOW + timedelta(seconds=5),
        )
        turn = agent.submit_message('为 ue1 的视频引导到边缘并保障下行 6 Mbps', auto_execute=True)
        sid = turn.planning.proposal.service_id_map['intent-1']

        degraded = [
            MeasurementSample(sample_id=f's{i}', service_id=sid, observed_at=NOW + timedelta(seconds=10 + i), dl_mbps=4.2, forwarding_ok=True, media_delivered=True)
            for i in range(3)
        ]

        # 第 1、2 次持续退化 -> 触发局部重配并持久化计数
        r1 = agent.process_feedback(sid, degraded, max_local_reconfigs=2, available_dl_headroom_mbps=3.0)
        self.assertEqual(r1.feedback.action, 'local_reconfigure')
        self.assertIsNone(r1.planning)
        self.assertEqual(agent.state.local_reconfig_counts[sid], 1)

        r2 = agent.process_feedback(sid, degraded, max_local_reconfigs=2, available_dl_headroom_mbps=3.0)
        self.assertEqual(r2.feedback.action, 'local_reconfigure')
        self.assertEqual(agent.state.local_reconfig_counts[sid], 2)

        # 第 3 次局部次数耗尽 -> 自动升级 trigger_replan 并产出新一轮编排方案
        r3 = agent.process_feedback(sid, degraded, max_local_reconfigs=2, available_dl_headroom_mbps=3.0)
        self.assertEqual(r3.feedback.action, 'trigger_replan')
        self.assertIsNotNone(r3.planning)
        self.assertEqual(r3.planning.validation.status, 'passed')

    def test_local_reconfigure_apply_executes_delete_then_create(self):
        """验证 apply_local=True 时真正执行一级局部重配（原生保障先撤旧后建新）。"""
        adapter = DryRunFunctionAdapter()
        agent = AgentSession(
            store=SessionStore(':memory:'), perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(),
            adapter=adapter, session_id='sess-local', now_fn=lambda: NOW + timedelta(seconds=5),
        )
        turn = agent.submit_message('为 ue1 的视频引导到边缘并保障下行 6 Mbps', auto_execute=True)
        sid = turn.planning.proposal.service_id_map['intent-1']
        degraded = [
            MeasurementSample(sample_id=f'd{i}', service_id=sid, observed_at=NOW + timedelta(seconds=10 + i), dl_mbps=4.0, forwarding_ok=True, media_delivered=True)
            for i in range(3)
        ]

        res = agent.process_feedback(sid, degraded, available_dl_headroom_mbps=3.0, apply_local=True)
        self.assertEqual(res.feedback.action, 'local_reconfigure')
        self.assertIsNotNone(res.operation)
        self.assertEqual(res.operation.status, 'completed')
        # 确认先撤销了旧的 native-assurance 策略再重下发
        self.assertIn('native-assurance', adapter.rolled_back_order)

    def test_optimistic_lock_idempotency_and_budget_guardrails(self):
        """验证 P2 护栏：乐观锁防并发覆盖、operation_id 幂等防重放、max_steps 预算熔断。"""
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / 'guard.db'
            store1 = SessionStore(db)
            store2 = SessionStore(db)

            a1 = AgentSession(store=store1, perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(), adapter=DryRunFunctionAdapter(), session_id='sess-race', now_fn=lambda: NOW + timedelta(seconds=5))
            a1.submit_message('为 ue1 的视频引导到边缘并保障下行 5 Mbps', auto_execute=False)

            # a2 加载同一 revision=1 后，a1 先推进到 revision=2，a2 再写必须触发乐观锁冲突
            a2 = AgentSession(store=store2, perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(), adapter=DryRunFunctionAdapter(), session_id='sess-race', now_fn=lambda: NOW + timedelta(seconds=6))
            a1.execute_current(operation_id='op-fixed-1')
            with self.assertRaises(ConcurrencyError):
                a2.submit_message('并发修改', auto_execute=False)

            # 重复认领同一个 operation_id 必须被幂等表拦截
            with self.assertRaises(ConcurrencyError):
                a1.execute_current(operation_id='op-fixed-1')

            # 步数超预算必须熔断
            tight = AgentSession(store=SessionStore(':memory:'), perceptor=_mock_perceptor(), provider=RuleBaselinePlanner(), adapter=DryRunFunctionAdapter(), session_id='sess-budget', max_steps=1, now_fn=lambda: NOW + timedelta(seconds=5))
            tight.submit_message('为 ue1 的视频保障下行 5 Mbps', auto_execute=False)
            with self.assertRaises(BudgetExceededError):
                tight.execute_current()


if __name__ == '__main__':
    unittest.main()
