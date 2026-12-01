"""CLI entry point for `python -m services.cnf_agent.orchestrator`.

Supports:
  - Read-only perception probe:  python -m services.cnf_agent.orchestrator --live
  - Planning smoke test:         python -m services.cnf_agent.orchestrator plan --message "..." --provider deepseek
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

from ..runtime.model_config import DeepSeekSettings
from ..runtime.configuration import runtime_configuration
from .catalog import build_r3_catalog
from .contracts import (
    CapacityItem,
    InstanceItem,
    IntentInput,
    ModelInput,
    NodeItem,
    NodePressure,
    ObservationCollection,
    ObservationSnapshot,
    UserMessageRecord,
    make_ref,
)
from .live_runner import run_live_agent_chain
from .perception import ClusterPerceptor, FixturePerceptor, main as perception_main
from .planner import DeepSeekPlanner, RuleBaselinePlanner, plan_with_repair
from .scheduler import DryRunFunctionAdapter, SshFunctionAdapter, execute_proposal, recover_operation


def _default_fixture_snapshot() -> ObservationSnapshot:
    now = datetime.now(timezone.utc)
    nodes = (
        NodeItem(name='lhm-virtual-machine', uid='uid-vm1', ready=True, pressure=NodePressure(memory=False, disk=False, pid=False), locations=('core',), observed_at=now),
        NodeItem(name='worker-upf', uid='uid-vm2', ready=True, pressure=NodePressure(memory=False, disk=False, pid=False), locations=('user_plane',), observed_at=now),
        NodeItem(name='ran-test', uid='uid-vm3', ready=True, pressure=NodePressure(memory=False, disk=False, pid=False), locations=('edge', 'ran'), observed_at=now),
    )
    instances = (
        InstanceItem(instance_id='r3-identify-03', function_id='traffic-identification', state='ready', observed_at=now),
        InstanceItem(instance_id='r3-steer-01', function_id='business-steering', state='ready', observed_at=now),
        InstanceItem(instance_id='r3-video-03', function_id='edge-video-processing', state='ready', observed_at=now),
        InstanceItem(instance_id='r3-assure-01', function_id='native-assurance', state='ready', observed_at=now),
    )
    cap = CapacityItem(
        pool_ref='r3-native-qos-dl-root',
        ref='cap-dl-root',
        owner={'type': 'native_backend', 'backend_ref': 'r3-assure-01'},
        resource='qos_bandwidth',
        unit='Mbps',
        direction='downlink',
        accounting_contract_ref='r3-oai-qos-development-v1',
        accounting_contract={'shared_root_capacity_mbps': 10.0},
        limit=10.0,
        committed=0.0,
        headroom=10.0,
        observed_at=now,
    )
    empty = ObservationCollection(status='unavailable', items=())
    return ObservationSnapshot(
        ref=make_ref('r3-obs-fixture', {'observed_at': now.isoformat()}),
        mode='fixture',
        observed_at=now,
        expires_at=now + timedelta(seconds=120),
        nodes=ObservationCollection(status='complete', items=nodes),
        instances=ObservationCollection(status='complete', items=instances),
        ue_sessions=empty,
        service_bindings=empty,
        policies=empty,
        capacity=ObservationCollection(status='complete', items=(cap,)),
    )


def _plan_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='python -m services.cnf_agent.orchestrator plan')
    parser.add_argument('--message', '-m', action='append', required=True, help='User intent message (repeatable)')
    parser.add_argument('--provider', choices=('rule', 'deepseek'), default='rule')
    parser.add_argument('--config', type=Path, default=runtime_configuration().local_path('model_config'))
    parser.add_argument('--live-obs', action='store_true', help='Use live ClusterPerceptor instead of fixture')
    parser.add_argument('--fixture', type=Path, help='Load custom mode=fixture observation JSON')
    args = parser.parse_args(argv)

    if args.live_obs:
        snapshot, catalog = ClusterPerceptor().observe()
    elif args.fixture:
        snapshot, catalog = FixturePerceptor(args.fixture).observe()
    else:
        snapshot, catalog = _default_fixture_snapshot(), build_r3_catalog()

    msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(args.message, start=1))
    intent_in = IntentInput(
        input_ref=make_ref('r3-intent-in', {'messages': args.message}),
        session_id='cli-plan',
        revision=1,
        messages=msgs,
        request_message_ids=tuple(m.id for m in msgs),
    )
    model_in = ModelInput(
        input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'catalog': catalog.ref, 'obs': snapshot.ref}),
        session_id='cli-plan',
        intent_input=intent_in,
        catalog=catalog,
        observation=snapshot,
    )

    if args.provider == 'deepseek':
        cfg = args.config if args.config.exists() else None
        provider = DeepSeekPlanner(DeepSeekSettings.load(cfg))
    else:
        provider = RuleBaselinePlanner()

    outcome = plan_with_repair(model_in, provider)
    report = {
        'provider': args.provider,
        'status': outcome.validation.status,
        'preparation_intent_keys': list(outcome.validation.preparation_intent_keys),
        'attempts': [a.model_dump(mode='json') for a in outcome.attempts],
        'service_id_map': outcome.proposal.service_id_map,
        'chains': [
            {
                'intent_key': c.intent_key,
                'steps': [{'function_id': s.function_id, 'node': s.node, 'target_location': s.target_location, 'activation': s.activation} for s in c.steps],
            }
            for c in outcome.proposal.model_output.chains
        ],
        'issues': [i.model_dump(mode='json') for i in outcome.validation.issues],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _run_main(argv: list[str]) -> int:
    """端到端编排执行入口：规划校验 -> DAG 调度执行 ->（可选）逆序受控恢复。"""
    parser = argparse.ArgumentParser(prog='python -m services.cnf_agent.orchestrator run')
    parser.add_argument('--message', '-m', action='append', required=True, help='用户业务需求原话（可重复传入多条）')
    parser.add_argument('--provider', choices=('rule', 'deepseek'), default='rule')
    parser.add_argument('--config', type=Path, default=runtime_configuration().local_path('model_config'))
    parser.add_argument('--dry-run', action='store_true', help='使用离线仿真适配器（controlled_test 边界，不触碰真集群）')
    parser.add_argument('--recover', action='store_true', help='执行完成后立即触发逆序受控恢复')
    args = parser.parse_args(argv)

    snapshot, catalog = (_default_fixture_snapshot(), build_r3_catalog()) if args.dry_run else ClusterPerceptor().observe()
    msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(args.message, start=1))
    intent_in = IntentInput(
        input_ref=make_ref('r3-intent-in', {'messages': args.message}),
        session_id='cli-run',
        revision=1,
        messages=msgs,
        request_message_ids=tuple(m.id for m in msgs),
    )
    model_in = ModelInput(
        input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'catalog': catalog.ref, 'obs': snapshot.ref}),
        session_id='cli-run',
        intent_input=intent_in,
        catalog=catalog,
        observation=snapshot,
    )

    provider = DeepSeekPlanner(DeepSeekSettings.load(args.config if args.config.exists() else None)) if args.provider == 'deepseek' else RuleBaselinePlanner()
    outcome = plan_with_repair(model_in, provider)
    if outcome.validation.status != 'passed':
        print(json.dumps({
            'stage': 'validation_blocked',
            'status': outcome.validation.status,
            'issues': [i.model_dump(mode='json') for i in outcome.validation.issues],
        }, ensure_ascii=False, indent=2))
        return 1

    adapter = DryRunFunctionAdapter() if args.dry_run else SshFunctionAdapter()
    origin_kind = 'controlled_test' if args.dry_run else 'validated_proposal'
    op_snapshot = execute_proposal(outcome.proposal, outcome.validation, catalog, adapter, origin_kind=origin_kind)
    recovery = recover_operation(op_snapshot, adapter) if args.recover else None

    print(json.dumps({
        'provider': args.provider,
        'origin_kind': origin_kind,
        'operation_id': op_snapshot.operation_id,
        'status': op_snapshot.status,
        'total_elapsed_ms': op_snapshot.total_elapsed_ms,
        'tasks': [
            {'wave': t.wave_index, 'service_id': t.service_id, 'function_id': t.function_id, 'status': t.status, 'elapsed_ms': t.elapsed_ms}
            for t in op_snapshot.tasks
        ],
        'changes_count': len(op_snapshot.changes),
        'recovery_status': recovery.status if recovery else None,
    }, ensure_ascii=False, indent=2))
    return 0


def _live_run_main(argv: list[str]) -> int:
    """真机实网闭环入口：真实感知 -> 真实模型规划校验 -> 共享锁真机下发与过流量实测 -> 视频边缘交付 -> 两级反馈 -> 自动撤场。"""
    parser = argparse.ArgumentParser(prog='python -m services.cnf_agent.orchestrator live-run')
    parser.add_argument('--message', '-m', action='append', required=True, help='用户业务需求原话（可重复）')
    parser.add_argument('--provider', choices=('rule', 'deepseek'), default='deepseek')
    parser.add_argument('--config', type=Path, default=runtime_configuration().local_path('model_config'))
    parser.add_argument('--measure-seconds', type=int, default=0, help='开启双 UE 并发真实下行 iperf3 实测时长（秒）')
    parser.add_argument('--video-sample', type=Path, help='若提供带音轨 MP4 路径，同步执行真实引导 + VM3 边缘视频处理与接收核验')
    parser.add_argument('--evidence-dir', type=Path, default=runtime_configuration().local_path('evidence_dir'))
    args = parser.parse_args(argv)

    summary = run_live_agent_chain(
        args.message,
        provider_name=args.provider,
        config_path=args.config,
        auto_recover=True,
        measure_seconds=args.measure_seconds,
        video_sample_path=args.video_sample,
        evidence_dir=args.evidence_dir,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['passed'] else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'plan':
        return _plan_main(argv[1:])
    if argv and argv[0] == 'run':
        return _run_main(argv[1:])
    if argv and argv[0] == 'live-run':
        return _live_run_main(argv[1:])
    return perception_main(argv)


if __name__ == '__main__':
    raise SystemExit(main())
