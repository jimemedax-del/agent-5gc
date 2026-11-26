"""R3.S4 真机实网受控执行驱动（Windows 侧主控，远端逻辑独立拆分在 remote_assure_exec.py）。

流程：
1. 真机全量感知（ClusterPerceptor）；
2. 模型/规则规划与确定性校验（plan_with_repair），核验取得实网执行资格；
3. 构造 DAG 波次计划，获取 VM1 共享实验锁（ExperimentWindow）；
4. 通过 SSH 将 remote_assure_exec.py 喂给 VM1 执行真实下发、安装核验与自动逆序撤场；
5. 记录端到端耗时并归档实网证据。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

from ..deepseek import DeepSeekSettings
from ..experiment_window import ExperimentWindow
from .contracts import IntentInput, ModelInput, UserMessageRecord, make_ref
from .perception import ClusterPerceptor
from .planner import DeepSeekPlanner, RuleBaselinePlanner, plan_with_repair
from .scheduler import build_execution_dag

UE_MAP: dict[str, tuple[str, str]] = {
    'ue1': ('ueransim-ue', 'imsi-208930000000001'),
    'ue2': ('cnf-a-ue2', 'imsi-208930000000002'),
}
REMOTE_EXEC_SCRIPT = Path(__file__).with_name('remote_assure_exec.py')


def run_live_agent_chain(
    messages: list[str],
    *,
    provider_name: str = 'deepseek',
    config_path: Path = Path('.work/cnf-agent/deepseek.local.json'),
    auto_recover: bool = True,
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    """执行端到端真机 Agent 闭环：感知 -> 规划校验 -> 共享锁下发真机实例 -> 核验 -> 自动撤场 -> 归档证据。"""
    t_total_start = time.perf_counter()

    # 1. 真机全量感知
    t_obs = time.perf_counter()
    snapshot, catalog = ClusterPerceptor().observe()
    obs_ms = round((time.perf_counter() - t_obs) * 1000.0, 2)
    if snapshot.nodes.status != 'complete' or snapshot.instances.status != 'complete':
        raise RuntimeError(f'集群或四实例未全部就绪，拒绝实网下发：{list(snapshot.issues)}')

    # 2. 模型规划与确定性校验
    t_plan = time.perf_counter()
    msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(messages, start=1))
    intent_in = IntentInput(
        input_ref=make_ref('r3-intent-in', {'messages': messages}),
        session_id=f'live-{uuid4().hex[:8]}',
        revision=1,
        messages=msgs,
        request_message_ids=tuple(m.id for m in msgs),
    )
    model_in = ModelInput(
        input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'catalog': catalog.ref, 'obs': snapshot.ref}),
        session_id=intent_in.session_id,
        intent_input=intent_in,
        catalog=catalog,
        observation=snapshot,
    )
    provider = (
        DeepSeekPlanner(DeepSeekSettings.load(config_path if config_path.exists() else None))
        if provider_name == 'deepseek'
        else RuleBaselinePlanner()
    )
    outcome = plan_with_repair(model_in, provider)
    plan_ms = round((time.perf_counter() - t_plan) * 1000.0, 2)

    if outcome.validation.status != 'passed' or not outcome.validation.preparation_intent_keys:
        raise RuntimeError(
            f'方案未取得实网执行资格（status={outcome.validation.status}）：'
            + json.dumps([i.model_dump(mode='json') for i in outcome.validation.issues], ensure_ascii=False)
        )

    # 3. 构造 DAG 波次并提取每条业务的真实下行保障参数
    op_id = f'agent-live-{uuid4().hex[:10]}'
    waves = build_execution_dag(
        outcome.proposal, catalog, op_id, allowed_intent_keys=set(outcome.validation.preparation_intent_keys)
    )
    targets: list[dict[str, Any]] = []
    for draft in outcome.proposal.model_output.intents:
        if draft.key not in outcome.validation.preparation_intent_keys:
            continue
        slot = draft.intent.user_slot
        assert slot in UE_MAP
        dl_bws = [bw for bw in draft.intent.bandwidth_targets if bw.direction == 'downlink']
        if not dl_bws:
            continue
        deployment, supi = UE_MAP[slot]
        targets.append({
            'intent_key': draft.key,
            'service_id': f'{op_id}-{slot}',
            'planned_service_id': outcome.proposal.service_id_map[draft.key],
            'slot': slot,
            'deployment': deployment,
            'supi': supi,
            'business': draft.intent.business,
            'min_mbps': dl_bws[0].min_mbps,
            'max_mbps': dl_bws[0].max_mbps,
        })

    # 动态匹配当前就绪的 assure 实例目录（如 r3-assure-03）
    assure_inst = next(i for i in snapshot.instances.items if i.function_id == 'native-assurance')
    assure_state_dir = f'/home/lhm/.work/r3-functions/assure/instances/{assure_inst.instance_id}'

    # 4. 获取 VM1 共享实验锁并执行独立远端脚本
    remote_source = REMOTE_EXEC_SCRIPT.read_text(encoding='utf-8')
    kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}

    with ExperimentWindow() as window:
        window_evidence = getattr(window, 'evidence', None)
        remote_cfg = {
            'operation_id': op_id,
            'proposal_ref': outcome.proposal.ref,
            'validation_ref': outcome.validation.ref,
            'assure_url': 'http://127.0.0.1:8783',
            'assure_state_dir': assure_state_dir,
            'window': window_evidence,
            'targets': targets,
            'auto_recover': auto_recover,
        }
        payload_script = f'CFG = {remote_cfg!r}\n' + remote_source
        completed = subprocess.run(
            [
                'ssh', '-T', '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=25', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
                'free5gc-vm-1', 'python3', '-',
            ],
            input=payload_script,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=120.0,
            **kwargs,
        )

    if completed.returncode != 0:
        raise RuntimeError(f'VM1 实网执行脚本返回非零退出码：\nSTDOUT: {completed.stdout}\nSTDERR: {completed.stderr}')
    live_result = json.loads(completed.stdout)

    total_ms = round((time.perf_counter() - t_total_start) * 1000.0, 2)
    orchestrate_and_apply_ms = round(obs_ms + plan_ms + float(live_result.get('exec_elapsed_ms') or 0.0), 2)
    summary = {
        'version': 'r3-agent-live-execution-v1',
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'provider': provider_name,
        'messages': messages,
        'observation_ref': snapshot.ref,
        'catalog_ref': catalog.ref,
        'proposal_ref': outcome.proposal.ref,
        'validation_ref': outcome.validation.ref,
        'validation_status': outcome.validation.status,
        'preparation_intent_keys': list(outcome.validation.preparation_intent_keys),
        'dag_waves': [[{'function_id': n.step.function_id, 'node': n.step.node, 'service_id': n.service_id} for n in w] for w in waves],
        'timings_ms': {
            'observation_ms': obs_ms,
            'planning_and_validation_ms': plan_ms,
            'live_apply_and_verify_ms': live_result.get('exec_elapsed_ms'),
            'orchestrate_and_apply_ms': orchestrate_and_apply_ms,
            'total_with_cleanup_ms': total_ms,
            'within_2min_target': orchestrate_and_apply_ms <= 120_000.0,
        },
        'window_lock': window_evidence,
        'live_execution': live_result,
        'passed': bool(live_result.get('ok')),
    }

    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary
