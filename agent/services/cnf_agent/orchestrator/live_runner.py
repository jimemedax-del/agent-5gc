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
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from ..runtime.model_config import DeepSeekSettings
from ..runtime.configuration import runtime_configuration
from ..runtime.experiment_window import ExperimentWindow
from .contracts import BusinessIntent, IntentInput, ModelInput, UserMessageRecord, make_ref
from .feedback import evaluate_feedback
from .k8s_runtime import FUNCTION_DEPLOYMENTS, K8sRuntimeDriver
from .live_payloads import measurement_sample_from_evidence
from .perception import ClusterPerceptor
from .planner import DeepSeekPlanner, RuleBaselinePlanner, plan_with_repair
from .scheduler import build_execution_dag
from .remote_assure_exec import TRACE_OPS

UE_MAP = {key: tuple(value) for key, value in runtime_configuration().section('live')['ue_map'].items()}
REMOTE_EXEC_SCRIPT = Path(__file__).with_name('remote_assure_exec.py')
REPO_ROOT = Path(__file__).resolve().parents[3]
FID_TO_K8S_KIND = {meta['function_id']: kind for kind, meta in FUNCTION_DEPLOYMENTS.items()}


def _run_bridge(command, cfg, remote_source, timeout, on_signal=None, **kwargs):
    """Keep the remote result on stdout. Drain live metadata separately during execution."""
    payload = f"CFG = {dict(cfg, control_trace=bool(on_signal))!r}\n" + remote_source
    options = dict(input=payload, text=True, encoding='utf-8', errors='replace', timeout=timeout, **kwargs)
    if not on_signal:
        return subprocess.run(command, capture_output=True, **options)

    errors = []
    targets = cfg.get('targets', [])
    read_fd, write_fd = os.pipe()

    def receive():
        with os.fdopen(read_fd, 'r', encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if not line.startswith('CNF-CONTROL '):
                    if len(errors) < 64:
                        errors.append(line[:2048])
                    continue
                try:
                    row = json.loads(line[12:])
                    op, phase, seq, idx, code = (row[k] for k in ('op', 'phase', 'seq', 'index', 'status'))
                    if (op not in TRACE_OPS or phase not in ('send', 'reply', 'error')
                            or type(seq) is not int or not 1 <= seq <= 4096 or type(idx) is not int
                            or not -1 <= idx < len(targets)
                            or code is not None and (type(code) is not int or not 100 <= code <= 599)):
                        continue
                    stamp = datetime.fromisoformat(row['at'].replace('Z', '+00:00'))
                    if not stamp.tzinfo:
                        continue
                    target = targets[idx] if idx >= 0 else {}
                    if op in ('health', 'recheck') and len(cfg.get('steer_targets', [])) == 1:
                        target = cfg['steer_targets'][0]
                    on_signal(dict(op=op, phase=phase, seq=seq, status=code, at=stamp.isoformat(),
                                   slot=target.get('slot') or '', service=target.get('planned_service_id') or
                                   (target.get('service_id', '') if op in ('health', 'recheck') else '')))
                except Exception:
                    # An invalid observation must not interrupt the executor or block its pipe.
                    continue

    reader = threading.Thread(target=receive, name='control-receipts', daemon=True)
    reader.start()
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=write_fd, **options)
    finally:
        os.close(write_fd)
        reader.join(timeout=2)
    result.stderr = ''.join(errors)
    return result


def run_live_agent_chain(
    messages: list[str],
    *,
    provider_name: str = 'deepseek',
    config_path: Path | None = None,
    auto_recover: bool = True,
    measure_seconds: int = 0,
    video_sample_path: Path | None = None,
    evidence_dir: Path | None = None,
    k8s_driver: K8sRuntimeDriver | None = None,
    manage_k8s_containers: bool = False,
    on_progress: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """执行端到端真机 Agent 编环，并按 T_start -> T_end 六阶段严格剥离控制面编排耗时与业务流验证耗时。"""
    runtime = runtime_configuration()
    config_path = config_path or runtime.local_path('model_config')
    t_total_start = time.perf_counter()

    def _emit(event: str, payload: dict[str, Any]) -> None:
        if on_progress is not None:
            on_progress(event, payload)

    # ① 编排决策（环境感知 + 首轮方案生成） & ② 下发前校验（首轮确定性校验，重规划独立单列）
    _emit('perceiving', {})
    t_obs = time.perf_counter()
    snapshot, catalog = ClusterPerceptor().observe()
    obs_ms = round((time.perf_counter() - t_obs) * 1000.0, 2)
    _emit('perceived', {'snapshot': snapshot, 'catalog': catalog, 'obs_ms': obs_ms})
    if snapshot.nodes.status != 'complete' or snapshot.instances.status != 'complete':
        raise RuntimeError(f'集群或四实例未全部就绪，拒绝实网下发：{list(snapshot.issues)}')

    _emit('planning', {'obs_ms': obs_ms})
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
    plan_wall_ms = round((time.perf_counter() - t_plan) * 1000.0, 2)

    initial_planning_ms = outcome.initial_planning_ms
    orchestration_decision_ms = round(obs_ms + initial_planning_ms, 2)
    pre_dispatch_validation_ms = outcome.pre_dispatch_validation_ms
    replan_ms = outcome.replan_ms if outcome.replan_triggered else 0.0

    _emit('planned', {
        'outcome': outcome,
        'plan_ms': plan_wall_ms,
        'obs_ms': obs_ms,
        'initial_planning_ms': initial_planning_ms,
        'orchestration_decision_ms': orchestration_decision_ms,
        'pre_dispatch_validation_ms': pre_dispatch_validation_ms,
        'replan_triggered': outcome.replan_triggered,
        'replan_rounds': outcome.replan_rounds,
        'replan_ms': replan_ms,
    })

    if outcome.validation.status != 'passed' or not outcome.validation.preparation_intent_keys:
        raise RuntimeError(
            f'方案未取得实网执行资格（status={outcome.validation.status}）：'
            + json.dumps([i.model_dump(mode='json') for i in outcome.validation.issues], ensure_ascii=False)
        )

    # ③ 下发（DAG 展开、配置载荷转译、向 K8s API 提交 Deployment 调度/扩容请求）
    t_dispatch = time.perf_counter()
    op_id = f'agent-live-{uuid4().hex[:10]}'
    waves = build_execution_dag(
        outcome.proposal, catalog, op_id, allowed_intent_keys=set(outcome.validation.preparation_intent_keys)
    )
    targets: list[dict[str, Any]] = []
    steer_targets: list[dict[str, Any]] = []
    intents_by_key = {d.key: d for d in outcome.proposal.model_output.intents}
    for draft in outcome.proposal.model_output.intents:
        if draft.key not in outcome.validation.preparation_intent_keys:
            continue
        slot = draft.intent.user_slot
        assert slot in UE_MAP
        dl_bws = [bw for bw in draft.intent.bandwidth_targets if bw.direction == 'downlink']
        if dl_bws:
            deployment, supi, port = UE_MAP[slot]
            targets.append({
                'intent_key': draft.key,
                'service_id': f'{op_id}-{slot}',
                'planned_service_id': outcome.proposal.service_id_map[draft.key],
                'slot': slot,
                'deployment': deployment,
                'supi': supi,
                'port': port,
                'business': draft.intent.business,
                'min_mbps': dl_bws[0].min_mbps,
                'max_mbps': dl_bws[0].max_mbps,
            })

    desired_k8s_placements: dict[str, str] = {}
    for w in waves:
        for n in w:
            k8s_kind = FID_TO_K8S_KIND.get(n.step.function_id)
            if k8s_kind and n.step.node:
                desired_k8s_placements[k8s_kind] = n.step.node
            if n.step.function_id == 'business-steering':
                d_obj = intents_by_key.get(n.intent_key)
                steer_targets.append({
                    'service_id': n.service_id,
                    'slot': d_obj.intent.user_slot if d_obj else None,
                    'target_location': n.step.target_location or 'core',
                })

    active_driver = k8s_driver
    if active_driver is None and manage_k8s_containers:
        active_driver = K8sRuntimeDriver()

    dispatched_k8s: dict[str, dict[str, Any]] = {}
    if active_driver is not None and desired_k8s_placements:
        dispatched_k8s = active_driver.submit_function_placements(desired_k8s_placements)

    dispatch_ms = round((time.perf_counter() - t_dispatch) * 1000.0, 2)
    any_cold = any(m.get('action') in ('scaled_up', 'migrated') for m in dispatched_k8s.values())
    startup_mode = 'cold_start' if any_cold else 'reuse'
    _emit('dispatched', {
        'waves': waves,
        'op_id': op_id,
        'dispatch_ms': dispatch_ms,
        'dispatched_k8s': dispatched_k8s,
        'startup_mode': startup_mode,
    })

    # ④ 拉镜像或复用（冷启动等待 0 -> 1 Pod Ready；热复用快速核对 1/1 Ready 实例）
    _emit('awaiting_containers', {'startup_mode': startup_mode, 'dispatched_k8s': dispatched_k8s})
    t_img = time.perf_counter()
    k8s_lifecycle_results: list[dict[str, Any]] = []
    if active_driver is not None and dispatched_k8s:
        ready_actions = active_driver.await_function_placements(dispatched_k8s)
        k8s_lifecycle_results = [r.to_dict() for r in ready_actions]
    image_or_reuse_ms = round((time.perf_counter() - t_img) * 1000.0, 2)
    _emit('containers_ready', {
        'startup_mode': startup_mode,
        'image_or_reuse_ms': image_or_reuse_ms,
        'k8s_actions': k8s_lifecycle_results,
    })

    # ⑤ 策略调整 + ⑥ 配置生效（以及停表 T_end 之后的可选测速 / 可选自动撤场）
    _emit('executing', {'waves': waves, 'op_id': op_id})
    assure_inst = next(i for i in snapshot.instances.items if i.function_id == 'native-assurance')
    assure_state_dir = str(PurePosixPath(runtime.section('live')['assure_root']) / 'instances' / assure_inst.instance_id)

    remote_source = REMOTE_EXEC_SCRIPT.read_text(encoding='utf-8')
    kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}

    with ExperimentWindow(host=runtime.section('cluster')['ssh_host']) as window:
        window_evidence = getattr(window, 'evidence', None)
        remote_cfg = {
            'exec_mode': 'apply',
            'assure_root': runtime.section('live')['assure_root'],
            'remote_kubeconfig': runtime.section('cluster')['remote_kubeconfig'],
            'cluster_namespace': runtime.section('cluster')['namespace'],
            'traffic_host': runtime.section('live')['traffic_host'],
            'operation_id': op_id,
            'proposal_ref': outcome.proposal.ref,
            'validation_ref': outcome.validation.ref,
            'assure_url': runtime.section('functions')['native-assurance']['control_url'],
            'steer_url': runtime.section('functions')['business-steering']['control_url'],
            'assure_state_dir': assure_state_dir,
            'window': window_evidence,
            'targets': targets,
            'steer_targets': steer_targets,
            'measure_seconds': measure_seconds,
            'auto_recover': auto_recover,
        }
        completed = _run_bridge(
            [
                'ssh', '-T', '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=25', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
                runtime.section('cluster')['ssh_host'], 'python3', '-',
            ],
            remote_cfg, remote_source,
            on_signal=(lambda row: _emit('control_signal', row)) if on_progress else None,
            timeout=max(240.0, measure_seconds + 180.0),
            **kwargs,
        )

    if completed.returncode != 0:
        raise RuntimeError(f'VM1 实网执行脚本返回非零退出码：\nSTDOUT: {completed.stdout}\nSTDERR: {completed.stderr}')
    live_result = json.loads(completed.stdout)

    policy_adjust_ms = float(
        live_result['policy_adjust_ms']
        if 'policy_adjust_ms' in live_result
        else (live_result.get('exec_elapsed_ms') or 0.0)
    )
    config_effective_ms = float(live_result.get('config_effective_ms') or 0.0)
    orchestration_total_ms = round(
        orchestration_decision_ms
        + pre_dispatch_validation_ms
        + replan_ms
        + dispatch_ms
        + image_or_reuse_ms
        + policy_adjust_ms
        + config_effective_ms,
        2,
    )

    _emit('measuring', {
        'live_result': live_result,
        'policy_adjust_ms': policy_adjust_ms,
        'config_effective_ms': config_effective_ms,
        'orchestration_total_ms': orchestration_total_ms,
        'startup_mode': startup_mode,
    })

    # ---- 停表（T_end）之后：可选的边缘视频业务载荷传输与转码核验（严格不计入编排耗时） ----
    video_e2e: dict[str, Any] | None = None
    video_e2e_ms = 0.0
    has_video_step = any(n.step.function_id == 'edge-video-processing' for w in waves for n in w)
    if video_sample_path is not None and has_video_step:
        if not live_result.get('ok'):
            video_e2e = {
                'passed': False,
                'skipped': True,
                'reason': '前置原生保障策略下发或核验未通过，已熔断跳过边缘视频发流验证。',
            }
        else:
            t_vid = time.perf_counter()
            video_run_id = uuid4().hex
            video_out_dir = (evidence_dir / f'video-e2e-{video_run_id[:8]}') if evidence_dir else runtime.local_path('evidence_dir') / f'video-e2e-{video_run_id[:8]}'
            video_cmd = [
                sys.executable,
                '-m', 'services.cnf_agent.orchestrator.video_verification',
                '--runtime-config', str(runtime.path),
                '--video', str(video_sample_path),
                '--out', str(video_out_dir),
                '--run-id', video_run_id,
                '--window-seconds', str(runtime.section('video')['window_seconds']),
            ]
            v_proc = subprocess.run(video_cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=max(240.0, runtime.section('video')['window_seconds'] + 60.0), **kwargs)
            video_e2e_ms = round((time.perf_counter() - t_vid) * 1000.0, 2)
            v_summary_path = video_out_dir / 'summary.json'
            if v_proc.returncode == 0 and v_summary_path.is_file():
                video_e2e = json.loads(v_summary_path.read_text(encoding='utf-8'))
            else:
                video_e2e = {'passed': False, 'returncode': v_proc.returncode, 'stderr': v_proc.stderr[-800:]}

    # 将过流量测量与视频交付证据送入两级状态反馈模块（feedback.py）
    feedback_decisions: list[dict[str, Any]] = []
    intents_by_sid = {
        outcome.proposal.service_id_map[d.key]: d.intent.model_copy(update={'service_id': outcome.proposal.service_id_map[d.key]})
        for d in outcome.proposal.model_output.intents
        if d.key in outcome.proposal.service_id_map
    }
    for m in live_result.get('measurements') or []:
        psid = m.get('planned_service_id')
        intent_obj: BusinessIntent | None = intents_by_sid.get(psid)
        if intent_obj is None:
            continue
        media_ev = None
        if intent_obj.business == 'video' and video_e2e is not None:
            delivered_ok = bool(video_e2e.get('passed') and video_e2e.get('delivery_measurement_ref'))
            media_ev = {'ref': video_e2e.get('delivery_measurement_ref'), 'conclusion': 'met' if delivered_ok else 'not_met'}
        sample = measurement_sample_from_evidence(
            sample_id=f'{op_id}-{m["slot"]}-live',
            service_id=psid,
            bandwidth_measurement=m,
            forwarding_result={'status': 'verified'} if (intent_obj.business == 'video' and video_e2e and video_e2e.get('passed')) else None,
            media_delivery_measurement=media_ev,
        )
        decision = evaluate_feedback(psid, intent_obj, [sample], sustain_window=1)
        feedback_decisions.append(decision.model_dump(mode='json'))

    total_ms = round((time.perf_counter() - t_total_start) * 1000.0, 2)
    video_ok = True if video_e2e is None else bool(video_e2e.get('passed'))
    iperf_ms = float(live_result.get('iperf_ms') or 0.0)
    cleanup_ms = float(live_result.get('cleanup_ms') or 0.0)

    orchestration_timing = {
        'startup_mode': startup_mode,
        'start_trigger': 'quantified_intent_received',
        'stop_trigger': 'cluster_config_verified_effective',
        'stages_ms': {
            'orchestration_decision_ms': orchestration_decision_ms,
            'pre_dispatch_validation_ms': pre_dispatch_validation_ms,
            'dispatch_ms': dispatch_ms,
            'image_or_reuse_ms': image_or_reuse_ms,
            'policy_adjust_ms': policy_adjust_ms,
            'config_effective_ms': config_effective_ms,
        },
        'decision_sub_ms': {
            'perception_ms': obs_ms,
            'initial_planning_ms': initial_planning_ms,
        },
        'replan': {
            'triggered': outcome.replan_triggered,
            'rounds': outcome.replan_rounds,
            'replan_ms': replan_ms,
        },
        'orchestration_total_ms': orchestration_total_ms,
        'within_2min_target': orchestration_total_ms <= 120_000.0,
        'excluded_post_verification_ms': {
            'iperf_ms': iperf_ms,
            'video_e2e_ms': video_e2e_ms,
            'cleanup_ms': cleanup_ms,
        },
    }

    summary = {
        'version': 'r3-agent-live-execution-v1',
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'provider': provider_name,
        'startup_mode': startup_mode,
        'retained': bool(live_result.get('retained', not auto_recover)),
        'messages': messages,
        'observation_ref': snapshot.ref,
        'catalog_ref': catalog.ref,
        'proposal_ref': outcome.proposal.ref,
        'validation_ref': outcome.validation.ref,
        'validation_status': outcome.validation.status,
        'preparation_intent_keys': list(outcome.validation.preparation_intent_keys),
        'dag_waves': [[{'function_id': n.step.function_id, 'node': n.step.node, 'service_id': n.service_id} for n in w] for w in waves],
        'k8s_lifecycle': k8s_lifecycle_results,
        'orchestration_timing': orchestration_timing,
        'timings_ms': {
            'orchestration_decision_ms': orchestration_decision_ms,
            'pre_dispatch_validation_ms': pre_dispatch_validation_ms,
            'replan_ms': replan_ms,
            'dispatch_ms': dispatch_ms,
            'image_or_reuse_ms': image_or_reuse_ms,
            'policy_adjust_ms': policy_adjust_ms,
            'config_effective_ms': config_effective_ms,
            'orchestration_total_ms': orchestration_total_ms,
            'observation_ms': obs_ms,
            'planning_and_validation_ms': plan_wall_ms,
            'live_apply_and_verify_ms': round(policy_adjust_ms + config_effective_ms, 2),
            'orchestrate_and_apply_ms': orchestration_total_ms,
            'total_with_cleanup_ms': total_ms,
            'within_2min_target': orchestration_total_ms <= 120_000.0,
        },
        'window_lock': window_evidence,
        'live_execution': live_result,
        'video_e2e': video_e2e,
        'feedback_decisions': feedback_decisions,
        'passed': bool(live_result.get('ok')) and video_ok,
    }

    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary


def reset_live_environment(
    *,
    k8s_driver: K8sRuntimeDriver | None = None,
    scale_down_containers: bool = True,
    on_signal: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """有序撤场归零：逆序撤回全部驻留 UPF 策略与绑定，并将动态功能容器缩容回 0 副本休眠基线。"""
    runtime = runtime_configuration()
    t0 = time.perf_counter()
    snapshot, _ = ClusterPerceptor().observe()
    assure_inst = next((i for i in snapshot.instances.items if i.function_id == 'native-assurance'), None)
    if assure_inst is None:
        raise RuntimeError('未能定位运行中的原生保障实例，无法执行在线撤场。')
    assure_state_dir = str(PurePosixPath(runtime.section('live')['assure_root']) / 'instances' / assure_inst.instance_id)

    remote_source = REMOTE_EXEC_SCRIPT.read_text(encoding='utf-8')
    kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    op_id = f'agent-reset-{uuid4().hex[:8]}'

    with ExperimentWindow(host=runtime.section('cluster')['ssh_host']) as window:
        remote_cfg = {
            'exec_mode': 'reset',
            'assure_root': runtime.section('live')['assure_root'],
            'remote_kubeconfig': runtime.section('cluster')['remote_kubeconfig'],
            'cluster_namespace': runtime.section('cluster')['namespace'],
            'traffic_host': runtime.section('live')['traffic_host'],
            'operation_id': op_id,
            'assure_url': runtime.section('functions')['native-assurance']['control_url'],
            'assure_state_dir': assure_state_dir,
            'window': getattr(window, 'evidence', None),
            'targets': [],
        }
        completed = _run_bridge(
            [
                'ssh', '-T', '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=25', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
                runtime.section('cluster')['ssh_host'], 'python3', '-',
            ],
            remote_cfg, remote_source, on_signal=on_signal,
            timeout=180.0,
            **kwargs,
        )

    if completed.returncode != 0:
        raise RuntimeError(f'远端撤场脚本执行失败：\nSTDOUT: {completed.stdout}\nSTDERR: {completed.stderr}')
    assure_reset = json.loads(completed.stdout)

    k8s_actions: list[dict[str, Any]] = []
    if scale_down_containers:
        driver = k8s_driver or K8sRuntimeDriver()
        scaled = driver.scale_all_functions(0)
        k8s_actions = [r.to_dict() for r in scaled]

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        'ok': bool(assure_reset.get('ok')),
        'operation_id': op_id,
        'elapsed_ms': elapsed_ms,
        'assure_reset': assure_reset,
        'k8s_scaled_down': k8s_actions,
        'baseline_restored': bool(assure_reset.get('baseline_restored')),
    }
